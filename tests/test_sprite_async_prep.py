# -*- coding: utf-8 -*-
"""帧准备搬出 GUI 线程：paint 只画，重活在有界 worker 里、按到期顺序呈现。

## 背景（R3 真机归因，`evidence/45/r3-desktop-report.md` §6.8.1/§6.9）

8 宠真机稳态的每秒归因：`paintEvent` 120–128 ms/s、单次峰值 **3.4–7.3 ms**，其中主体是
`PetSprite._rebuild_pixmap`（镜像 → 预乘转换 → 一次平滑重采样 → `QPixmap.fromImage`）
85–93 ms/s——而且它是在 **`paint()` 内部**同步跑的。

## 契约（每条一个或多个用例）

1. **paint 不做重活**：新帧到达后 `paint()` 不触发任何重采样（0 次）；重活在
   worker 线程里做（线程 id 必须不是 GUI 线程）。
2. **不跳帧、不降帧**：每个到期帧都会被准备并应用到画面（旧帧在新帧准备好之前继续
   显示——这正是既有"同帧闸门"的观感语义）。
3. **乱序结果不覆盖新帧**：seq 小（更旧）的结果即使更晚到达也必须丢弃。
4. **取消/关闭/换角色/改 DPR 的迟到结果必须丢弃**：generation 变了就丢。
5. **同帧并发去重**：同一身份（素材帧 + 镜像 + 物理尺寸 + DPR）的并发请求只算一次，
   结果分发给所有等待者。
6. **背压有界**：连续快速换帧时每只宠在途请求有上限，最新帧优先。
7. **worker 异常**：抛错只记日志、保留旧帧，绝不冒泡到 GUI；下一帧照常准备。
8. **缓存预算不扩张**：帧准备层不影响解码缓存的 48 MiB / 3 MiB 联动额度。

纪律：断言走"直接投递结果 / 轮询事件循环到条件成立"，不靠固定 sleep 猜时序；
真实线程用例只断言"线程 id 不是 GUI 线程"这一稳定事实。
"""
from __future__ import annotations

import os
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QObject, QPointF, Qt, Signal
from PySide6.QtGui import QImage, QPainter, QPixmap
from PySide6.QtWidgets import QApplication

from pet import catalog
from pet import pet_sprite as sprite_mod
from pet.pet_sprite import PetSprite

app = QApplication.instance() or QApplication([])

#: 仓库根：子进程用例要把 cwd 定在这里，才能 import 到被测的 pet 包
_REPO_ROOT = Path(__file__).resolve().parents[1]

PM = QImage.Format.Format_ARGB32_Premultiplied
SRC_W, SRC_H = catalog.CANVAS_W, catalog.CANVAS_H


@pytest.fixture(autouse=True)
def _clean_prep():
    sprite_mod.reset_frame_prep_for_tests()
    yield
    sprite_mod.reset_frame_prep_for_tests()


class FakeClip(QObject):
    frameChanged = Signal(int)

    def __init__(self, image, name="idle1"):
        super().__init__()
        self.image = image
        self.frame = 0
        self._name = name

    def currentFrameNumber(self):
        return self.frame

    def currentImage(self):
        return self.image

    def currentPixmap(self):
        return QPixmap()

    def displayedFrameNumber(self):
        return self.frame

    def frame_material_key(self, frame):
        return (f"/fake/{self._name}", int(frame))

    def start(self):
        """ClipProtocol 核心成员：替身按"接受"返回。"""
        return True

    def stop(self):
        """ClipProtocol 核心成员：替身不需要真正的收口。"""

    def jumpToFrame(self, _index):
        """ClipProtocol 核心成员：替身不做真实跳帧，接受即成功。"""
        return True

    def set_playback_speed(self, speed):
        """ClipProtocol 核心成员：记下倍率，替身不改变帧交付节拍。"""
        self.playback_speed = float(speed)


class FakeLibrary:
    def __init__(self, clip):
        self._clip = clip
        self.no_mirror: set[str] = set()
        self.character_id = "fake_char"

    def movie(self, name, **_kw):
        return self._clip


def _image(seed: int = 0) -> QImage:
    img = QImage(SRC_W, SRC_H, QImage.Format.Format_ARGB32)
    img.fill(Qt.GlobalColor.transparent)
    painter = QPainter(img)
    painter.fillRect(20 + seed * 3, 40, 200, 160, Qt.GlobalColor.darkCyan)
    painter.end()
    return img


def _sprite(*, scale=0.5, dpr=1.0, facing="right", seed=0):
    clip = FakeClip(_image(seed))
    sprite = PetSprite(FakeLibrary(clip), pos=QPointF(0, 0), scale=scale)
    sprite.facing = facing
    sprite.set_dpr(dpr)
    assert sprite.bind_clip("idle1") is True
    sprite._frame_sig = None
    return sprite, clip


def _paint_once(sprite) -> None:
    canvas = QImage(64, 64, PM)
    painter = QPainter(canvas)
    try:
        sprite.paint(painter)
    finally:
        painter.end()


def _wait_for(predicate, *, timeout=2.0, label="condition"):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        app.processEvents()
        if predicate():
            return True
        time.sleep(0.005)
    raise AssertionError(f"等待超时：{label}")


def _prepared_for(sprite) -> QImage:
    """测试侧独立准备一帧（不经过 worker），用于投递"迟到结果"。"""
    job = sprite._prep_job_for_current_frame()
    return sprite_mod._prepare_frame_image(job)


# ---------------------------------------------------------------- 1. paint 不干重活
def test_paint_does_not_prepare_frames(monkeypatch):
    """新帧到达后 paint 不触发重采样（改前：每次 paint 都会重建）。"""
    sprite, clip = _sprite()
    calls = {"n": 0}
    real = sprite_mod.resample_frame

    import threading
    gui_tid = threading.get_ident()

    def counting(img, w, h):
        if threading.get_ident() == gui_tid:
            calls["n"] += 1
        return real(img, w, h)

    monkeypatch.setattr(sprite_mod, "resample_frame", counting)

    clip.frame = 1
    clip.image = _image(1)
    sprite._frame_sig = None
    _paint_once(sprite)                     # 冷启动那一拍允许同步准备一次
    first = calls["n"]

    clip.frame = 2
    clip.image = _image(2)
    sprite._on_frame_changed(2)
    _wait_for(lambda: sprite._shown_frame_n == 2, label="第 2 帧应用")
    _paint_once(sprite)                     # 新帧到达：paint 里不许再准备
    assert calls["n"] == first, (
        f"paint 里做了 {calls['n'] - first} 次重采样（应当 0 次）")


def test_frame_prepared_on_worker_thread(monkeypatch):
    """重采样必须发生在非 GUI 线程，并按到期帧应用到画面（不跳帧）。"""
    threads: list[int] = []
    real = sprite_mod.resample_frame

    def recorded(img, w, h):
        threads.append(threading.get_ident())
        return real(img, w, h)

    monkeypatch.setattr(sprite_mod, "resample_frame", recorded)

    sprite, clip = _sprite()
    _paint_once(sprite)                     # 冷启动：首帧
    threads.clear()

    clip.frame = 3
    clip.image = _image(3)
    sprite._on_frame_changed(3)             # 真实路径：帧到达即投递

    _wait_for(lambda: sprite._shown_frame_n == 3, label="第 3 帧应用")
    assert threads, "worker 必须真的重采样过"
    gui = threading.get_ident()
    assert all(t != gui for t in threads), f"重采样跑在 GUI 线程：{threads} vs {gui}"
    assert sprite._pixmap is not None


# ---------------------------------------------------------------- 2/3. 顺序与陈旧结果
def test_out_of_order_result_does_not_overwrite_newer():
    """seq 更小的结果晚到也必须丢弃（旧任务不许覆盖新帧）。"""
    sprite, clip = _sprite()
    _paint_once(sprite)                     # 建好首帧

    clip.frame = 10
    clip.image = _image(10)
    job_old = sprite._prep_job_for_current_frame()
    clip.frame = 11
    clip.image = _image(11)
    job_new = sprite._prep_job_for_current_frame()
    assert job_old and job_new and job_old["seq"] < job_new["seq"]

    sprite._on_prepared({**job_new, "image": _prepared_for(sprite)})
    applied = sprite._shown_frame_n
    sprite._on_prepared({**job_old, "image": _prepared_for(sprite)})
    assert sprite._shown_frame_n == applied, "更旧的结果覆盖了新帧"


def test_stale_generation_dropped_after_close():
    """close() 之后到达的结果不许改画面。"""
    sprite, clip = _sprite()
    _paint_once(sprite)
    clip.frame = 20
    clip.image = _image(20)
    job = sprite._prep_job_for_current_frame()
    image = _prepared_for(sprite)

    sprite.close()
    after_close = sprite._pixmap      # close() 本就清成品（既有语义）
    sprite._on_prepared({**job, "image": image})

    assert sprite._pixmap is after_close, "退役后的迟到结果改了画面"


def test_stale_generation_dropped_after_rebind():
    """换角色/换 clip 之后，旧 clip 的迟到结果必须丢弃。"""
    sprite, clip = _sprite()
    _paint_once(sprite)
    clip.frame = 30
    clip.image = _image(30)
    job = sprite._prep_job_for_current_frame()
    image = _prepared_for(sprite)

    other = FakeClip(_image(31), name="run")
    sprite.bind_clip("run")
    sprite._frame_sig = None
    _paint_once(sprite)
    shown = sprite._shown_frame_n

    sprite._on_prepared({**job, "image": image})
    assert sprite._shown_frame_n == shown, "旧 clip 的结果覆盖了新画面"


def test_dpr_change_invalidates_inflight_job():
    """改 DPR 之后，旧尺寸的结果不许上屏。"""
    sprite, clip = _sprite(dpr=1.0)
    _paint_once(sprite)
    clip.frame = 40
    clip.image = _image(40)
    job = sprite._prep_job_for_current_frame()
    image = _prepared_for(sprite)
    old_size = (sprite._pixmap.width(), sprite._pixmap.height())

    sprite.set_dpr(2.0)                     # 立即同步重建（首帧可用），并换代
    after = (sprite._pixmap.width(), sprite._pixmap.height())
    assert after != old_size, "前提：DPR 变了物理尺寸也必须变"

    sprite._on_prepared({**job, "image": image})
    assert (sprite._pixmap.width(), sprite._pixmap.height()) == after, (
        "旧 DPR 的迟到结果覆盖了新尺寸画面")


# ---------------------------------------------------------------- 4. 同帧去重
def test_same_identity_concurrent_requests_prepared_once():
    """同一身份的并发请求只投一次真活、结果分发给两个等待者。"""
    a, _clip_a = _sprite(seed=7)
    b, _clip_b = _sprite(seed=7)
    _paint_once(a)
    _paint_once(b)

    job_a = a._prep_job_for_current_frame()
    job_b = b._prep_job_for_current_frame()
    key_a = a._prep_identity(job_a)
    assert key_a == b._prep_identity(job_b), "同素材同帧同镜像同尺寸的身份必须相同"

    scheduler = sprite_mod._prep_scheduler()
    scheduler.submit(a, job_a)
    scheduler.submit(b, job_b)
    with scheduler._lock:
        waiters = scheduler._inflight.get(key_a, [])
    assert len(waiters) == 2, f"同身份应合并成一个在途 + 两个等待者，实际 {len(waiters)}"


# ---------------------------------------------------------------- 5. 背压
def test_inflight_requests_are_bounded():
    """连续快速换帧：在途请求有上限，最新帧优先。"""
    sprite, clip = _sprite()
    _paint_once(sprite)
    limit = sprite_mod.PREP_INFLIGHT_LIMIT
    for i in range(limit + 10):
        clip.frame = 100 + i
        clip.image = _image(i)
        sprite._ensure_frame_async()
    assert len(sprite._prep_inflight) <= limit, (
        f"在途请求应当 ≤{limit}，实际 {len(sprite._prep_inflight)}")
    assert sprite._prep_inflight, "最新帧必须留下一个在途请求"


# ---------------------------------------------------------------- 6. 异常
def test_worker_exception_keeps_old_frame():
    """worker 抛错：保留旧帧、不外抛，下一帧仍能正常准备。"""
    sprite, clip = _sprite()
    _paint_once(sprite)
    before = sprite._pixmap

    clip.frame = 200
    clip.image = _image(200)
    job = sprite._prep_job_for_current_frame()

    sprite._on_prepared({**job, "error": "boom"})
    assert sprite._pixmap is before, "异常结果不许改画面"

    clip.frame = 201
    clip.image = _image(201)
    _paint_once(sprite)
    _wait_for(lambda: sprite._shown_frame_n == 201, label="异常后仍能准备下一帧")


# ---------------------------------------------------------------- 7. 缓存预算不变
def test_decode_cache_budget_still_coupled():
    """帧准备层不得借机扩张解码缓存预算（B13 媒体增量）。"""
    from pet import frame_cache

    assert frame_cache.BUDGET_OPEN_BYTES <= 48 * 1024 * 1024
    assert frame_cache.BUDGET_DORMANT_BYTES <= 3 * 1024 * 1024


# ---------------------------------------------------------------- 8. 退出收口（0xC0000409）
#: 子进程脚本：只做「建 worker（bind+emit 一次）→ 主流程结束 → 退出」，不做任何收口。
#: 进程**退出码**才是被测对象，所以它必须是独立进程，不能在本进程里断言。
_EXIT_CHILD = textwrap.dedent(
    """
    import os, sys
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
    sys.path.insert(0, os.getcwd())
    from PySide6.QtCore import QObject, QPointF, Signal
    from PySide6.QtGui import QImage
    from PySide6.QtWidgets import QApplication
    from pet import pet_sprite as sprite_mod

    app = QApplication.instance() or QApplication([])

    class Clip(QObject):
        frameChanged = Signal(int)
        finished = Signal()

        def __init__(self):
            super().__init__()
            self.frame = 0
            self.image = QImage(64, 36, QImage.Format.Format_ARGB32)
            self.image.fill(0xFF336699)

        def currentFrameNumber(self):
            return self.frame

        def currentImage(self):
            return self.image

        def frameCount(self):
            return 2

        def duration(self):
            return 1.0

        def start(self):
            return True

        def stop(self):
            return None

        def jumpToFrame(self, _index):
            return True

        def set_playback_speed(self, _speed):
            return None

    class Library:
        def __init__(self, clip):
            self._clip = clip
            self.no_mirror = set()

        def movie(self, _name, **_kw):
            return self._clip

    clip = Clip()
    sprite = sprite_mod.PetSprite(Library(clip), pos=QPointF(0.0, 0.0), scale=0.5)
    sprite.bind_clip("walk")
    clip.frame = 1
    clip.frameChanged.emit(1)
    print("CHILD_DONE worker=", sprite_mod._PREP_SCHEDULER is not None)
    """
)


def test_worker_thread_does_not_outlive_process():
    """起过 worker 线程的进程必须**干净退出**（0xC0000409 回归钉）。

    崩点不在用例里，而在解释器收尾：进程还活着一条 QThread 时，Qt/PySide 拆除会
    Windows fail-fast（0xC0000409 = 3221226505）。**必须看 subprocess 的
    returncode**：Git Bash 把 0xC0000409 重编码成 127，用 ``$?`` 判读会把它当成
    "pytest 返回 127"而漏掉（见 evidence/45/d4-crash-0xc0000409.md）。
    """
    env = dict(os.environ, QT_QPA_PLATFORM="offscreen")
    proc = subprocess.run(
        [sys.executable, "-c", _EXIT_CHILD],
        cwd=str(_REPO_ROOT), env=env, capture_output=True, text=True, timeout=180,
    )
    code = proc.returncode
    assert code == 0, (
        f"子进程退出码 {code}（{code & 0xFFFFFFFF:#010x}）：0xC0000409 = 退出时还有活着的 "
        f"QThread（worker 未收口）\nstdout={proc.stdout[-400:]}\nstderr={proc.stderr[-800:]}")
    assert "CHILD_DONE worker= True" in proc.stdout, (
        f"子进程没走异步准备路径，这条用例就失去意义：{proc.stdout[-400:]}")


def test_shutdown_stops_worker_and_reregisters_lazily():
    """``_shutdown_frame_prep`` 幂等收口：停线程、清单例，之后还能再懒建。"""
    sched = sprite_mod._prep_scheduler()
    assert sched._thread.isRunning(), "worker 线程应当已在跑"
    assert sprite_mod._prep_atexit_registered[0] is True, "atexit 兜底必须已注册"
    assert sprite_mod._prep_hooked_app[0] is not None
    assert sprite_mod._prep_hooked_app[0]() is app, "aboutToQuit 必须接到当前 app"

    sprite_mod._shutdown_frame_prep()
    assert sprite_mod._PREP_SCHEDULER is None, "收口后单例必须让位"
    assert not sched._thread.isRunning(), "收口后 worker 线程必须已停"

    sprite_mod._shutdown_frame_prep()          # 幂等：第二次无副作用
    again = sprite_mod._prep_scheduler()
    assert again is not sched and again._thread.isRunning(), "收口后必须能再懒建"
