# -*- coding: utf-8 -*-
"""sprite 侧 clip 存活闸：可见且在播、却长时间没有新帧上屏 → 自愈（不重启应用）。

实机缺陷（2026-11-23 用户报告「桌宠偶尔不播动画变静态」）。排查先要分清两种
形态——**有帧但不推进**（clip 在交付、上屏这一跳断了）与**无有效帧/加载失败**
（clip 自己停了、素材在下面被换掉/关停）。两者在用户眼里是同一件事（画面停在
一张图上），而 clip 侧两道看门狗各只管一段：``frameseq`` 的预取看门狗只管
解码到货，``PetSprite._check_prep_watchdog`` 只管帧准备任务；**"clip 自述在播
但消费节拍已停 / clip 在下面被关停"这类没有覆盖**，且不会自己好——sprite 只等
``frameChanged``，行为链要等**本圈时长**（实测 idle ≈10s）才换绑。

故闸门只认一件事：**上屏帧身份有没有变化**（不是 clip 的播放位置）。本文件钉住：

- 停滞被识别（两级阶梯：先重播当前 clip，再重新绑定同一动画）；
- 恢复后帧号**真的随时间推进**（不是截图，是可测的帧号/成品图身份）；
- 不误伤：隐藏中的 sprite、单帧素材、正常播放一律零动作。
"""
from __future__ import annotations

import json
import os
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from pathlib import Path

import pytest
from PySide6.QtCore import QPointF, QRect, Qt
from PySide6.QtGui import QImage
from PySide6.QtWidgets import QApplication

from pet import frameseq_clip
from pet.frameseq_clip import FrameSeqClip
from pet.pet_sprite import PetSprite

app = QApplication.instance() or QApplication([])

#: 本文件创建的 clip（用例结束后统一 close）：FrameSeqClip 构造即把 worker 钉进
#: 进程级强引用表，不 close 就留着一条带在途交付的播放器；后面的用例再泵事件时
#: 会撞上它们的排队交付（跨文件的 native 崩溃形态，既有测试纪律同款）。
_CREATED_CLIPS: list = []


@pytest.fixture(autouse=True)
def _reap_created_clips():
    yield
    while _CREATED_CLIPS:
        clip = _CREATED_CLIPS.pop()
        try:
            clip.close()
        except Exception:  # noqa: BLE001 - 收口失败不许把用例结果改红
            pass
    try:
        frameseq_clip.reap_retired_objects()
    except Exception:  # noqa: BLE001
        pass


# ---------------------------------------------------------------- 素材/替身
def _make_frames(dir_path: Path, count: int = 8, size: tuple[int, int] = (32, 24)) -> None:
    """Qt 现场生成 count 帧可区分的 webp + meta.json（帧号可见 = 帧号进像素）。"""
    dir_path.mkdir(parents=True, exist_ok=True)
    w, h = size
    for i in range(count):
        img = QImage(w, h, QImage.Format.Format_ARGB32)
        img.fill(Qt.GlobalColor.transparent)
        for y in range(4):
            for x in range(4):
                img.setPixelColor(x, y, Qt.GlobalColor.red)
        img.setPixel(0, 0, 0xFF000000 | (i * 17) & 0xFFFFFF)  # 每帧第一像素不同
        assert img.save(str(dir_path / f"f_{i + 1:04d}.webp"), "webp", 100)
    (dir_path / "meta.json").write_text(
        json.dumps({"fps": 24.0, "frames": count}), encoding="utf-8")


class LiveLibrary:
    """最小库：共享同一个 FrameSeqClip（与产品库缓存同语义——换绑拿回同一对象）。

    ``closed_gets_fresh=True`` 时模拟产品 ``movie(allow_swap=True)`` 在旧 clip 已
    退役后的行为：拿不到可播对象就重建一个（重新绑定才有救）。
    """

    def __init__(self, frames_dir: Path, *, closed_gets_fresh: bool = True):
        self._dir = frames_dir
        self._clip = None
        self.closed_gets_fresh = closed_gets_fresh
        self.character_id = "live_probe"
        self.no_mirror = set()
        self.created = 0

    def movie(self, name, **_kw):
        if self._clip is None or (
                self.closed_gets_fresh and getattr(self._clip, "_closed", False)):
            self._clip = FrameSeqClip(self._dir)
            _CREATED_CLIPS.append(self._clip)
            self.created += 1
        return self._clip

    def duration(self, name):
        return self.movie(name).duration()

    def frameCount(self):
        return self.movie("idle").frameCount()


def _pump(seconds: float) -> None:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        QApplication.processEvents()
        time.sleep(0.002)


def _wait_for(cond, timeout_s: float = 3.0) -> bool:
    start = time.monotonic()
    while time.monotonic() - start < timeout_s:
        QApplication.processEvents()
        if cond():
            return True
        time.sleep(0.002)
    return cond()


def _sprite(tmp_path: Path, *, frames: int = 8, lib=None) -> tuple[PetSprite, LiveLibrary]:
    _make_frames(tmp_path / "idle", count=frames)
    lib = lib or LiveLibrary(tmp_path / "idle")
    sprite = PetSprite(lib, pos=QPointF(40, 40), scale=1.0)
    sprite.set_bounds(QRect(0, 0, 640, 480))
    assert sprite.bind_clip("idle") is True
    return sprite, lib


def _drive(sprite: PetSprite, simulated_seconds: float, *, step: float = 0.05) -> None:
    """按 tick 口径推进（dt 累加，不赌墙钟）：停滞后自愈的判据都走这条。"""
    remaining = simulated_seconds
    while remaining > 1e-9:
        sprite.advance(min(step, remaining))
        remaining -= step


def _display_key(sprite: PetSprite):
    pm = sprite._pixmap
    return None if pm is None else pm.cacheKey()


def _recoveries(sprite: PetSprite) -> int:
    return int(getattr(sprite, "clip_stall_recoveries", 0))


# ---------------------------------------------------------------- 基线：真的在播
def test_frame_progress_is_measured_by_frame_numbers_not_screenshots(tmp_path):
    """基线：帧号与上屏成品都随时间推进（后面所有"恢复"都用同一把尺子量）。"""
    sprite, lib = _sprite(tmp_path)
    assert _wait_for(lambda: lib._clip.currentFrameNumber() > 0)
    first_frame = lib._clip.currentFrameNumber()
    first_key = _display_key(sprite)

    assert _wait_for(lambda: lib._clip.currentFrameNumber() > first_frame + 1)
    assert _display_key(sprite) != first_key, "帧号推进但成品图没换 = 上屏这一跳断了"


# ---------------------------------------------------------------- 形态 A：clip 自述在播、节拍已停
def test_clip_that_claims_to_play_but_never_advances_is_recovered(tmp_path):
    """「有帧但不推进」：clip 侧 running=True/暂停=False，但消费节拍已停。

    真实来源：定时器半销毁 / 节拍被外部停掉 / 换后端后旧对象仍在位上。修前 sprite
    只等 frameChanged，行为链要等整圈时长（idle ≈10s），实机表现为"忽然变静态图"。
    """
    sprite, lib = _sprite(tmp_path)
    clip = lib._clip
    assert _wait_for(lambda: clip.currentFrameNumber() > 2)
    clip._timer.stop()          # 自述仍在播（_running/_paused 不变），但没有节拍了
    assert clip._running is True and clip._paused is False
    frozen_at = clip.currentFrameNumber()

    _drive(sprite, 2.5)         # 仿真时间跨过闸门阈值（CLIP_STALL_RECOVER_S=2.0）
    assert _recoveries(sprite) >= 1, "停滞未被识别"
    assert lib.created == 1, "第一级只重播当前 clip，不许换代重建"

    assert _wait_for(lambda: clip.currentFrameNumber() != frozen_at), \
        "自愈后帧号仍未推进（恢复无效）"


# ---------------------------------------------------------------- 形态 B：clip 在下面被关停
def test_clip_closed_underneath_the_sprite_is_rebound(tmp_path):
    """「无有效帧」：素材/后端换代把在播 clip 退役了（close 后永不再交付）。

    重播救不回来（start() 之后 ``_advance`` 仍因已收口早退），必须升级到重新绑定。
    """
    sprite, lib = _sprite(tmp_path)
    old = lib._clip
    assert _wait_for(lambda: old.currentFrameNumber() > 2)
    old.close()
    assert old.currentImage() is None

    _drive(sprite, 2.5)                 # 第一级：重播（对已收口对象无效）
    _drive(sprite, 2.5)                 # 第二级：重新绑定
    assert _recoveries(sprite) >= 2, "两级阶梯没有走到重新绑定"

    assert _wait_for(lambda: sprite._clip is not old), "没有换到新 clip 对象"
    assert _wait_for(lambda: sprite._clip.currentFrameNumber() > 0), \
        "重新绑定后帧号仍未推进"
    assert lib.created >= 2


# ---------------------------------------------------------------- 不误伤
def test_hidden_sprite_is_never_recovered(tmp_path):
    """隐藏中的 sprite 不是停滞（整窗隐藏/锁屏挂起都会停节拍）：一律零动作。"""
    sprite, lib = _sprite(tmp_path)
    clip = lib._clip
    assert _wait_for(lambda: clip.currentFrameNumber() > 1)
    sprite.set_visible(False)
    sprite.pause_clip()
    clip._timer.stop()

    _drive(sprite, 10.0)
    assert _recoveries(sprite) == 0
    assert lib.created == 1


def test_single_frame_clip_is_left_alone(tmp_path):
    """单帧素材没有"推进"可言：闸门不许把它当停滞反复重播。"""
    sprite, lib = _sprite(tmp_path, frames=1)
    _pump(0.10)
    _drive(sprite, 10.0)
    assert _recoveries(sprite) == 0


def test_normal_playback_never_triggers_recovery(tmp_path):
    """正常播放（tick + 帧到达都在跑）零动作：不换代、不重播、计数为 0。"""
    sprite, lib = _sprite(tmp_path)
    clip = lib._clip
    for _ in range(40):
        sprite.advance(0.05)
        QApplication.processEvents()
        time.sleep(0.002)
    assert _recoveries(sprite) == 0
    assert sprite._clip is clip and lib.created == 1


def test_the_recovery_ladder_is_bounded_per_stall_episode(tmp_path):
    """同一停滞事件里两级用过就停手（不重启应用、也不无界重试）。

    修前形态：``bind_clip`` 会清零停滞读数（换绑 = 新事件起点），若第二级不放回
    计数，"重播 → 重绑 → 重播 → 重绑"会每 2 秒循环一次，把"自愈"变成常态churn。
    """
    sprite, lib = _sprite(tmp_path)
    assert _wait_for(lambda: sprite._clip.currentFrameNumber() > 1)
    sprite._clip.close()                     # 两级都救不回来的形态：库也拿不到新对象
    lib.closed_gets_fresh = False

    _drive(sprite, 2.5)                      # ① 重播
    _drive(sprite, 2.5)                      # ② 重绑
    first = _recoveries(sprite)
    assert first == 2, f"阶梯应恰好走过两级，实测 {first}"

    _drive(sprite, 10.0)                     # ③ 之后只记日志，不再动手
    assert _recoveries(sprite) == 2, "同一停滞事件里不许无界重试"
