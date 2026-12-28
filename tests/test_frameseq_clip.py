# -*- coding: utf-8 -*-
"""FrameSeqClip + MovieLibrary 帧序列接线 offscreen 单测。

覆盖（帧序列化 B 档）：
- FrameSeqClip 播放语义：start 首帧异步交付、逐帧推进、末帧 finished、
  未到货等待不跳帧、jumpToFrame、空目录 errorOccurred + start False、
  alpha 通道存活；
- MovieLibrary.movie() 的 frameseq 优先接线：有 frameseq 目录 →
  FrameSeqClip；无 → 现 webm 路径（WebMClip）。

纪律（AGENTS.md 时序测试）：播放定时器不依赖真实走时，同步直调
start/_advance/jumpToFrame；异步预取交付用 processEvents 事件泵 +
宽预算等待（不赌固定 sleep）。帧素材用 Qt 现场生成的 webp。
"""
from __future__ import annotations

import gc
import json
import os
import threading
import time
import weakref

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from pathlib import Path

import pytest
from PySide6.QtCore import Qt
from PySide6.QtGui import QImage, QPixmap
from PySide6.QtWidgets import QApplication

from pet import frameseq_clip as frameseq_clip_mod
from pet import frameseq_provision
from pet.frameseq_clip import FrameSeqClip
from pet.library import MovieLibrary

app = QApplication.instance() or QApplication([])


def _pump_until(cond, timeout_s=10.0):
    """事件泵：等到 cond 为真（异步预取交付经 queued 信号，需要事件循环）。"""
    t0 = time.monotonic()
    while not cond():
        QApplication.processEvents()
        if time.monotonic() - t0 > timeout_s:
            raise AssertionError("事件泵超时：异步交付未到达")
        time.sleep(0.005)


def _make_frames(dir_path: Path, count: int = 4, size: tuple[int, int] = (32, 24)) -> None:
    """Qt 现场生成 count 帧带 alpha 图案的 webp + meta.json。"""
    dir_path.mkdir(parents=True, exist_ok=True)
    w, h = size
    for i in range(count):
        img = QImage(w, h, QImage.Format.Format_ARGB32)
        img.fill(Qt.GlobalColor.transparent)
        # 左上 4x4 不透明块（颜色随帧号变），其余透明——验证 alpha 与帧区分
        for y in range(4):
            for x in range(4):
                img.setPixel(x, y, (0xFF << 24) | ((i * 60) << 16) | 0x3366)
        assert img.save(str(dir_path / f"f_{i + 1:04d}.webp"), "webp", 100)
    (dir_path / "meta.json").write_text(
        json.dumps({"fps": 24.0, "source": "x.webm", "frames": count,
                    # 采纳闸门要求 encoder 与该目录档位一致（这里的夹具是热集 clip）
                    "encoder": frameseq_provision.ENCODER_DESC}),
        encoding="utf-8")


def test_start_delivers_first_frame_async(tmp_path):
    d = tmp_path / "clip"
    _make_frames(d)
    clip = FrameSeqClip(d)
    hits = []
    clip.frameChanged.connect(hits.append)
    try:
        assert clip.start() is True
        _pump_until(lambda: 0 in hits)       # 首帧异步交付（~2.5ms，无冷启动）
        assert clip.currentImage() is not None
    finally:
        clip.close()


def test_start_keeps_warm_frame_until_first_frame_arrives(tmp_path):
    """切动画瞬间不清显示槽：start() 前预热的首帧必须活到帧 0 到货。

    旧行为在 _pending 没有 0 号帧时把 _img/_pm 清空，帧 0 要等共享预取
    线程异步交付；这期间 sprite.paint 取不到帧直接 return → sprite 区域
    画透明 = 桌宠闪消失一瞬（回归）。旧架构语义见 window.py:1542-1557：
    stop→jumpToFrame(0) 同步拿首帧→start，显示槽从不清空。
    """
    d = tmp_path / "clip"
    _make_frames(d)
    clip = FrameSeqClip(d)
    hits = []
    clip.frameChanged.connect(hits.append)
    try:
        clip.warm_first_frame()                 # 状态机切动画前的预热（同步首帧）
        warm = clip.currentImage()
        assert warm is not None
        assert clip.start() is True
        # 异步帧 0 到货前：显示槽保持预热帧，不得清空
        assert clip.currentImage() is warm
        assert clip.currentPixmap() is not None
        _pump_until(lambda: 0 in hits)        # 到货后自然被新帧覆盖
        assert clip.currentImage() is not None
    finally:
        clip.close()


def test_playthrough_ends_with_finished(tmp_path):
    d = tmp_path / "clip"
    _make_frames(d, count=3)
    clip = FrameSeqClip(d)
    frames, done = [], []
    clip.frameChanged.connect(frames.append)
    clip.finished.connect(lambda: done.append(1))
    try:
        clip.start()
        # 确定性纪律：本用例验证「显式推进序列 + 越末 finished」——计时器（41.6ms
        # 节拍）在负载下会抢跑自推进，把 finished 提前到断言点之前（全量套件里
        # 实测两连红，隔离必绿）。停表后全部推进只来自显式 _advance，时序确定。
        clip._timer.stop()
        _pump_until(lambda: frames == [0])
        clip._advance()                        # 请求帧 1，异步到货
        _pump_until(lambda: frames == [0, 1])
        clip._advance()                        # → 帧 2（末帧）
        _pump_until(lambda: frames == [0, 1, 2])
        assert done == []
        clip._advance()                        # 越末 → finished，停表
        assert done == [1]
        assert frames == [0, 1, 2]
        assert not clip._timer.isActive()
    finally:
        clip.close()


def test_advance_waits_without_frame_skip(tmp_path):
    """未到货等待语义：_advance 在帧未就绪时不跳帧、不上屏旧帧号。"""
    d = tmp_path / "clip"
    _make_frames(d, count=3)
    clip = FrameSeqClip(d)
    frames = []
    clip.frameChanged.connect(frames.append)
    try:
        clip.start()
        # 确定性纪律（同 test_playthrough_ends_with_finished）：停表后推进只来自
        # 显式 _advance 与到货回调。不停表时计时器会在「帧 1 上屏、awaiting 复位」
        # 的断言窗口内再抢跑一拍，把 awaiting 登记成 2（macOS CI 实测一红）。
        clip._timer.stop()
        _pump_until(lambda: frames == [0])
        clip._awaiting = -1
        clip._pending.clear()                  # 制造"未预取"状态
        clip._advance()                        # 未到货：只登记 awaiting，不上屏
        assert frames == [0]
        assert clip._awaiting == 1
        _pump_until(lambda: frames == [0, 1])  # 到货即上屏并续播
        assert clip._awaiting == -1
    finally:
        clip.close()


def test_jump_to_frame(tmp_path):
    d = tmp_path / "clip"
    _make_frames(d, count=4)
    clip = FrameSeqClip(d)
    try:
        clip.start()
        assert clip.jumpToFrame(3) is True
        assert clip.currentFrameNumber() == 3
        assert clip.currentImage() is not None  # 低频同步路径立即生效
        assert clip.jumpToFrame(99) is True     # 钳到末帧
        assert clip.currentFrameNumber() == 3
    finally:
        clip.close()


def test_alpha_channel_survives(tmp_path):
    d = tmp_path / "clip"
    _make_frames(d, count=2)
    clip = FrameSeqClip(d)
    hits = []
    clip.frameChanged.connect(hits.append)
    try:
        clip.start()
        _pump_until(lambda: 0 in hits)
        img = clip.currentImage()
        assert img is not None
        assert ((img.pixel(1, 1) >> 24) & 0xFF) == 0xFF    # 不透明块
        assert ((img.pixel(20, 20) >> 24) & 0xFF) == 0     # 透明区
    finally:
        clip.close()


def test_empty_dir_fails_clean(tmp_path):
    d = tmp_path / "empty"
    d.mkdir()
    clip = FrameSeqClip(d)
    errs = []
    clip.errorOccurred.connect(errs.append)
    try:
        assert clip.start() is False
        assert len(errs) == 1
        assert clip.frameCount() == 1           # 空目录安全回退
    finally:
        clip.close()


def test_decode_layer_compat_surface(tmp_path):
    """解码层兼容面：WarmClip/WebMClip 同形接口在帧序列 clip 上不得抛。

    （原名 ``test_decode_layer_compat_noops``：当时三个 throttle 方法确是裸
    ``return``。2026-10-30 省电模式接线后它们有真实语义，故改名并补断言。）
    """
    d = tmp_path / "clip"
    _make_frames(d)
    clip = FrameSeqClip(d)
    try:
        clip.warm_meta()
        clip.warm_first_frame()
        assert clip.currentImage() is not None  # warm 装载第 0 帧
        clip.cancel_first_frame_warm()
        assert clip.decode_throttle_divisor == 1  # property（与 WebMClip 同形）
        assert clip.decode_pace_external is False
        clip.set_decode_pace_external(True)
        assert clip.decode_pace_external is True        # 2026-10-30：不再是空实现
        clip.set_decode_pace_external(False)
        clip.set_decode_throttle(2)
        assert clip.decode_throttle_divisor == 2        # 2026-10-30：不再是空实现
        clip.set_recycle_minutes(5)
        assert clip.recycle_seconds == 300.0            # 2026-10-30：不再是空实现
        clip.clear_display_frame()
        assert clip.currentImage() is None
    finally:
        clip.close()


# ---------------------------------------------------------------- 省电模式：闲置降帧接口
# 背景（实测见 docs/PR-REPORT-CPU-IDLE-FPS-2026-10-30.md）：``idle_low_fps_enabled``
# （设置页「省电模式」）此前只在 legacy ``pet/window.py`` 被消费，而 overlay 是默认
# 拓扑 → 开关勾了等于没勾；帧序列 clip 这一侧连"能被节流"的入口都没有
# （``set_decode_throttle`` / ``set_decode_pace_external`` / ``set_recycle_minutes``
# 三个方法体是裸 ``return``）。本节锁住这三条入口的真实语义。

_ONE_FRAME_INTERVAL_MS = round(1000 / 24.0)     # 素材 24fps → 42ms/帧
_HALF_RATE_INTERVAL_MS = round(1000 / 24.0 * 2)  # 除数 2 → 83ms/帧


def _seed_pending(clip, count: int) -> None:
    """把 0..count-1 帧直接塞进 pending（跳过真实解码，只测播放节拍语义）。"""
    img = QImage(2, 2, QImage.Format.Format_ARGB32)
    clip._pending = {i: img for i in range(count)}


def test_decode_throttle_halves_presented_frames_and_keeps_wall_time(tmp_path):
    """省电档 = 隔帧呈现 + **时长不变**（不是慢放）。

    除数的两个动作必须同时发生，缺一条都不算"降帧"：① 帧表间隔 ×除数（呈现
    节拍变慢）；② 每拍前进除数帧（源时间线照原速走）。只做①是慢放；只做②是
    丢帧但不省解码。两条都做 ⇒ 同样时长里呈现帧数减半、解码次数减半（省的就是
    这里），这正是 legacy ``_is_reduced_publish_frame`` 的"帧号能被除数整除"语义。
    """
    d = tmp_path / "clip"
    _make_frames(d, count=6)
    clip = FrameSeqClip(d)
    try:
        assert clip.decode_throttle_divisor == 1
        clip.set_decode_throttle(2)
        assert clip.decode_throttle_divisor == 2
        assert clip._timer.interval() == _HALF_RATE_INTERVAL_MS
        # 24fps 素材 → 12fps 呈现；源时间线仍是 24fps（3 拍走 6 帧）
        presented_fps = 1000.0 / clip._timer.interval()
        assert 11.9 <= presented_fps <= 12.2, presented_fps
        assert 23.9 <= presented_fps * 2 <= 24.4, presented_fps * 2

        _seed_pending(clip, 6)
        hits, ended = [], []
        clip.frameChanged.connect(hits.append)
        clip.finished.connect(lambda: ended.append(1))
        clip._running = True
        for _ in range(3):
            clip._advance()
        assert hits == [2, 4], hits       # 每拍前进 2 帧（不是 1 帧的慢放）
        assert ended == [1], "越过末帧后仍必须发 finished（链式续播依赖它）"
    finally:
        clip.close()


def test_throttled_playback_requests_every_other_frame_through_prefetch(tmp_path):
    """真实预取链（异步 worker）下也成立：省电档只取偶数帧、不卡死。

    种子帧用例盖不到"向 worker 请求了哪一帧"这条；这里走完整链路
    （start → 帧定时器 → _request → 独立线程解码 → queued 交付）。
    """
    d = tmp_path / "clip"
    _make_frames(d, count=10)
    clip = FrameSeqClip(d)
    hits = []
    clip.frameChanged.connect(hits.append)
    try:
        clip.set_decode_throttle(2)
        clip.start()
        _pump_until(lambda: len(hits) >= 4, timeout_s=5.0)
        assert hits[0] == 0
        assert hits == list(range(0, hits[-1] + 1, 2)), hits   # 只有偶数帧
    finally:
        clip.close()


def test_default_divisor_presents_every_frame(tmp_path):
    """回归守卫：省电关（默认档）时逐帧呈现、间隔 42ms，与接线前逐位一致。"""
    d = tmp_path / "clip"
    _make_frames(d, count=6)
    clip = FrameSeqClip(d)
    try:
        assert clip.decode_throttle_divisor == 1
        assert clip._interval_ms() == _ONE_FRAME_INTERVAL_MS
        _seed_pending(clip, 6)
        hits = []
        clip.frameChanged.connect(hits.append)
        clip._running = True
        for _ in range(3):
            clip._advance()
        assert hits == [1, 2, 3], "默认档必须逐帧推进（跳帧会改变观感）"
        # 显式推 1（= 关档位）与"从未推过"逐位相同：连定时器都不碰（真 no-op）
        before = clip._timer.interval()
        clip.set_decode_throttle(1)
        assert clip._timer.interval() == before, "no-op 推送不许产生任何副作用"
        assert clip._interval_ms() == _ONE_FRAME_INTERVAL_MS
        assert clip.decode_throttle_divisor == 1
    finally:
        clip.close()


def test_decode_throttle_is_idempotent_and_clamps_illegal_values(tmp_path):
    """重复推送 / 非法值：不炸、不改档、钳到合法域（1 = 不节流）。"""
    d = tmp_path / "clip"
    _make_frames(d)
    clip = FrameSeqClip(d)
    try:
        clip.set_decode_throttle(2)
        assert (clip.decode_throttle_divisor, clip._timer.interval()) == (
            2, _HALF_RATE_INTERVAL_MS)
        clip.set_decode_throttle(2)        # 重复推送：幂等 no-op
        assert (clip.decode_throttle_divisor, clip._timer.interval()) == (
            2, _HALF_RATE_INTERVAL_MS)
        for bad in (0, -5, "x", None, object(), 1.9):
            clip.set_decode_throttle(bad)  # 非法值：不抛
            assert clip.decode_throttle_divisor == 1, bad
            assert clip._timer.interval() == _ONE_FRAME_INTERVAL_MS
    finally:
        clip.close()


def test_decode_pace_external_records_flag_idempotently(tmp_path):
    """外部 pace 接管标志：可读、幂等、真值化（异常值不炸）。"""
    d = tmp_path / "clip"
    _make_frames(d)
    clip = FrameSeqClip(d)
    try:
        assert clip.decode_pace_external is False
        clip.set_decode_pace_external(True)
        assert clip.decode_pace_external is True
        clip.set_decode_pace_external(True)          # 幂等
        assert clip.decode_pace_external is True
        clip.set_decode_pace_external("yes")         # 异常值：真值化，不炸
        assert clip.decode_pace_external is True
        clip.set_decode_pace_external(False)
        assert clip.decode_pace_external is False
        clip.set_decode_pace_external(None)
        assert clip.decode_pace_external is False
    finally:
        clip.close()


def test_recycle_minutes_normalizes_like_webm_clip(tmp_path):
    """回收阈值归一化与 WebMClip 同口径：>0 夹 [2,120] 分钟，0/非法 = 关闭。"""
    d = tmp_path / "clip"
    _make_frames(d)
    clip = FrameSeqClip(d)
    try:
        assert clip.recycle_seconds == 0.0            # 默认关（帧序列无子进程可回收）
        clip.set_recycle_minutes(5)
        assert clip.recycle_seconds == 300.0
        clip.set_recycle_minutes(5)                   # 幂等
        assert clip.recycle_seconds == 300.0
        for off in (0, -3, "abc", None):
            clip.set_recycle_minutes(off)
            assert clip.recycle_seconds == 0.0, off
        clip.set_recycle_minutes(1)                   # 低于下限 → 夹到 2 分钟
        assert clip.recycle_seconds == 120.0
        clip.set_recycle_minutes(999)                 # 高于上限 → 夹到 120 分钟
        assert clip.recycle_seconds == 7200.0
    finally:
        clip.close()


def test_recycle_minutes_releases_boundary_leftovers_only_when_due(tmp_path, monkeypatch):
    """回收阈值在**圈边界**生效：到期才丢残留预取帧，未到期与接线前一致。

    帧序列 clip 没有 ffmpeg 子进程可杀，``recycle_seconds`` 的落点是"圈末丢弃
    上一圈残留的预取帧"（``_pending`` 里除当前显示帧外的到货帧）。显示槽
    （``_img``/``_pm``）一律不动——回收不许造成画面闪断。
    """
    clock = [1000.0]
    monkeypatch.setattr(frameseq_clip_mod, "_now", lambda: clock[0])

    def _drive_to_boundary(clip, count: int) -> None:
        _seed_pending(clip, count)
        clip._running = True
        for _ in range(count - 1):
            clip._advance()                       # cur: 0 → count-1
        # 本圈永远消费不到的残留帧（上一圈/预热寄存的到货帧）。**必须种在最后一次
        # ``_advance`` 之前**：窗口结算（``_prefetch_window``）本身就会淘汰窗口外的
        # 条目，所以残留只能活在"已经走到末帧、还没跨圈"这一小段里——跨圈那一拍
        # （``nxt`` 越界）先发 ``finished``、再按阈值回收，中途不结算窗口。
        clip._pending[count + 40] = QImage(2, 2, QImage.Format.Format_ARGB32)
        clip._advance()                           # 越界：finished（+ 到期才回收）

    d = tmp_path / "clip"
    _make_frames(d, count=4)

    # ① 关闭回收（0）：残留帧照旧留着（与接线前逐位一致）
    clip = FrameSeqClip(d)
    try:
        _drive_to_boundary(clip, 4)
        assert 44 in clip._pending, clip._pending
    finally:
        clip.close()

    # ② 已配置但未到期：不回收
    clip = FrameSeqClip(d)
    try:
        clip.set_recycle_minutes(5)               # 300s
        clock[0] += 100.0
        _drive_to_boundary(clip, 4)
        assert 44 in clip._pending, clip._pending
    finally:
        clip.close()

    # ③ 已到期：圈末丢弃残留预取帧，显示槽不动
    clip = FrameSeqClip(d)
    try:
        clip.set_recycle_minutes(5)               # 300s
        clock[0] += 301.0
        _seed_pending(clip, 4)
        clip._running = True
        for _ in range(3):
            clip._advance()                       # cur: 0 → 3
        shown = clip.currentImage()
        assert shown is not None
        # 残留种在跨圈那一拍之前（同 ``_drive_to_boundary``：中途结算窗口会淘汰它）
        clip._pending[44] = QImage(2, 2, QImage.Format.Format_ARGB32)
        clip._advance()                           # 越界：finished + 圈末回收
        assert clip._pending == {}, clip._pending
        after = clip.currentImage()
        assert after is not None and after.cacheKey() == shown.cacheKey(), \
            "回收不得动当前显示帧（否则画面闪断）"
        assert clip.recycle_seconds == 300.0, "回收只重置计时，不改配置"
        clock[0] += 1.0
        _drive_to_boundary(clip, 4)               # 计时已重置：紧接着的圈末不回收
        assert 44 in clip._pending, clip._pending
    finally:
        clip.close()


# ---------------------------------------------------------------- MovieLibrary 接线
def _make_pack(tmp_path: Path) -> Path:
    """临时角色包：videos/idle/x.webm + frameseq/idle/x.g<戳12>/（当前源世代）。

    目录名必须按源身份命名（``frameseq_provision`` 契约）：无戳旧版 ``<stem>/``
    目录不再被采纳，库接线用例随之改成真实世代命名。
    """
    videos = tmp_path / "videos"
    (videos / "idle").mkdir(parents=True)
    webm = videos / "idle" / "x.webm"
    webm.write_bytes(b"placeholder")
    frames_dir = frameseq_provision.clip_out_dir(
        webm, videos, tmp_path / "frameseq")
    _make_frames(frames_dir)
    meta = json.loads((frames_dir / "meta.json").read_text(encoding="utf-8"))
    meta["source_sha256"] = frameseq_provision.source_sha256(webm)
    (frames_dir / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
    return videos


def test_library_prefers_frameseq_clip(tmp_path):
    videos = _make_pack(tmp_path)
    lib = MovieLibrary(character_id="shenshen", asset_dir=videos,
                       prewarm_enabled=False)
    try:
        assert "x" in lib._frameseq_dirs
        assert lib._frameseq_dirs["x"] == frameseq_provision.clip_out_dir(
            videos / "idle" / "x.webm", videos, tmp_path / "frameseq")
        clip = lib.movie("x")
        assert isinstance(clip, FrameSeqClip)
        assert clip.frameCount() == 4
    finally:
        for m in lib.movies().values():
            close = getattr(m, "close", None)
            if callable(close):
                close()


def test_library_ignores_unstamped_legacy_frames_dir(tmp_path):
    """无戳旧版产物（``<stem>/``，meta 无 source_sha256）不被采纳 → 走 webm。"""
    videos = tmp_path / "videos"
    (videos / "idle").mkdir(parents=True)
    (videos / "idle" / "x.webm").write_bytes(b"placeholder")
    legacy = tmp_path / "frameseq" / "idle" / "x"
    _make_frames(legacy)
    meta = json.loads((legacy / "meta.json").read_text(encoding="utf-8"))
    meta.pop("source_sha256", None)
    (legacy / "meta.json").write_text(json.dumps(meta), encoding="utf-8")

    lib = MovieLibrary(character_id="shenshen", asset_dir=videos,
                       prewarm_enabled=False)
    try:
        assert lib._frameseq_dirs == {}
        from pet.webm_clip import WebMClip
        assert isinstance(lib.movie("x"), WebMClip)   # 回退，不冻结
        assert legacy.is_dir()                        # 旧产物不删也不补戳
    finally:
        for m in lib.movies().values():
            cleanup = getattr(m, "cleanup", None)
            if callable(cleanup):
                cleanup()


def test_library_without_frameseq_keeps_webm_path(tmp_path):
    videos = tmp_path / "videos"
    (videos / "idle").mkdir(parents=True)
    (videos / "idle" / "x.webm").write_bytes(b"placeholder")
    lib = MovieLibrary(character_id="shenshen", asset_dir=videos,
                       prewarm_enabled=False)
    assert lib._frameseq_dirs == {}
    clip = lib.movie("x")
    from pet.webm_clip import WebMClip
    assert isinstance(clip, WebMClip)       # 现路径逐行不变


def test_shared_prefetch_thread_shutdown_and_recreate(tmp_path):
    """退出收口：aboutToQuit 停共享预取线程（防解释器退出 0xC0000409），
    且收口后可懒重建（测试/会话内 QApplication 反复生灭）。"""
    from pet import frameseq_clip

    _make_frames(tmp_path, count=2)
    clip = FrameSeqClip(tmp_path)
    threads = list(frameseq_clip._shared_threads)
    assert len(threads) == frameseq_clip.PREFETCH_THREADS
    assert all(th.isRunning() for th in threads)
    frameseq_clip._shutdown_shared_prefetch()
    assert frameseq_clip._shared_threads == []
    assert not any(th.isRunning() for th in threads)
    # 重建：新 clip 照常拿到运行中的线程（池会重新铺满）并能播
    clip2 = FrameSeqClip(tmp_path)
    threads2 = list(frameseq_clip._shared_threads)
    assert len(threads2) == frameseq_clip.PREFETCH_THREADS
    assert all(th.isRunning() for th in threads2)
    assert clip2.start()
    _pump_until(lambda: clip2.currentImage() is not None)
    clip2.stop()
    clip2.close()
    clip.close()


def test_about_to_quit_hook_connects_without_unique_connection_warning(tmp_path):
    """#408：``aboutToQuit`` 不得带 ``UniqueConnection`` 连普通函数。

    ``Qt.ConnectionType.UniqueConnection`` 只对 QObject 成员函数指针生效。连普通
    函数时 Qt 打一条 ``QObject::connect(...): unique connections require a
    pointer to member function of a QObject subclass`` 警告，**并丢弃整条连接**
    （本机实测 ``receivers() == 0``、``emit()`` 零次调用 ⇒ 退出收口这条路是死的，
    只剩 atexit 兜底，而 atexit 跑在 Qt 拆解之后，正是注释里那条 0xC0000409 的
    窗口）。本用例只钉「不再出这条警告」，接收者数量由下一条用例钉。
    """
    from PySide6.QtCore import qInstallMessageHandler

    _make_frames(tmp_path, count=2)
    messages: list[str] = []
    previous = qInstallMessageHandler(lambda _m, _c, msg: messages.append(msg))
    try:
        frameseq_clip_mod._shutdown_shared_prefetch()   # 清池，逼懒建走 connect
        clip = FrameSeqClip(tmp_path)
    finally:
        qInstallMessageHandler(previous)
        clip.close()
        frameseq_clip_mod._shutdown_shared_prefetch()

    offenders = [m for m in messages if "unique connections require" in m]
    assert offenders == [], f"aboutToQuit 连接用法仍非法：{offenders}"


def test_about_to_quit_hook_is_live_and_connected_once(tmp_path):
    """#408：``aboutToQuit`` 上必须真有接收者，且反复懒建只加一个。

    改前实测 ``app.receivers(SIGNAL("aboutToQuit()")) == 0``：普通函数 +
    ``UniqueConnection`` 被 Qt 整条丢弃，于是「只连一次」与「连上了」两件事同时
    是假的。改后是 QObject 成员 + 显式去重（``_hook_about_to_quit``），
    3 条线程的 3 次 connect 尝试收敛成 1 个接收者。
    """
    from PySide6.QtCore import SIGNAL

    signal_name = SIGNAL("aboutToQuit()")
    _make_frames(tmp_path, count=2)

    frameseq_clip_mod._shutdown_shared_prefetch()
    first = FrameSeqClip(tmp_path)                      # 懒建 3 线程 → 3 次接线尝试
    after_first = app.receivers(signal_name)
    assert after_first >= 1, (
        "aboutToQuit 上没有任何接收者：共享预取线程的退出收口在生产路径上是死的"
    )

    frameseq_clip_mod._shutdown_shared_prefetch()
    second = FrameSeqClip(tmp_path)                     # 再建 3 线程 → 再 3 次
    assert app.receivers(signal_name) == after_first, (
        "重复懒建不得叠加 aboutToQuit 连接（显式去重必须生效）"
    )
    second.close()
    first.close()
    frameseq_clip_mod._shutdown_shared_prefetch()


def test_concurrent_lazy_creation_fills_pool_exactly_once():
    """#408 ③：8 个线程同时"首次"建池，池只许铺满 ``PREFETCH_THREADS`` 条。

    生产依据：``MovieLibrary._warm_objects`` 用 ``threading.Thread`` 并发预热，
    预热 worker 经 ``movie()`` 建 clip 时就会走到 ``_shared_prefetch_thread()``。
    "先检查再创建"没有互斥时，两个线程能在同一个窗口里各自 add 一条线程
    （改前实测 8 线程 barrier 并发 → 池里 4 条，5/5 次；见
    ``.scratch/45-release/fragments/fix-408.md``）。
    """
    from PySide6.QtCore import SIGNAL

    signal_name = SIGNAL("aboutToQuit()")
    # 先顺序建一次池把钩子接上，再清池：这样"并发不得叠加第二条连接"是精确断言，
    # 不依赖本文件里谁先跑（"首次建池就撞上并发"那条由子进程用例覆盖）
    frameseq_clip_mod._shutdown_shared_prefetch()
    frameseq_clip_mod._shared_prefetch_thread()
    frameseq_clip_mod._shutdown_shared_prefetch()
    receivers_before = app.receivers(signal_name)

    barrier = threading.Barrier(8)
    errors: list[str] = []

    def work() -> None:
        try:
            barrier.wait(timeout=10)
            frameseq_clip_mod._shared_prefetch_thread()
        except BaseException as exc:      # noqa: BLE001 —— 线程里的异常必须带回来
            errors.append(repr(exc))

    try:
        workers = [threading.Thread(target=work) for _ in range(8)]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join()
        assert errors == [], f"并发建池抛异常：{errors}"
        assert len(frameseq_clip_mod._shared_threads) == frameseq_clip_mod.PREFETCH_THREADS, (
            "并发建池多铺了线程："
            f"{len(frameseq_clip_mod._shared_threads)} != {frameseq_clip_mod.PREFETCH_THREADS}"
        )
        assert app.receivers(signal_name) == receivers_before, (
            "并发建池叠加了 aboutToQuit 连接（退出收口会被跑多遍）"
        )
    finally:
        frameseq_clip_mod._shutdown_shared_prefetch()


#: 子进程脚本：真 QApplication + 真 ``aboutToQuit.emit()``，量 ①②③ 三件事。
#: 独立进程的理由（不是洁癖）：本进程的 ``aboutToQuit`` 上会挂着别的模块
#: （``pet/app.py``、``pet/chat/service.py``、``pet/overlay_shell.py``）的收口，
#: 在共享 pytest 进程里 emit 一次等于把它们的真实退出路径也跑一遍。
_CHILD_QUIT_SCRIPT = r'''
import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
import threading
import time

from PySide6.QtCore import SIGNAL, qInstallMessageHandler
from PySide6.QtWidgets import QApplication

messages = []
qInstallMessageHandler(lambda _m, _c, msg: messages.append(msg))
app = QApplication([])

import psutil          # noqa: E402 —— requirements.txt 已声明的运行期依赖
from pet import frameseq_clip as fc

process = psutil.Process()
signal_name = SIGNAL("aboutToQuit()")
baseline_native = process.num_threads()
baseline_receivers = app.receivers(signal_name)

# 首次建池从 8 个普通 Python 线程并发进入：生产里 MovieLibrary._warm_objects 的
# 预热 worker 就是这么建的（也正因如此，接收者可能落在没有 Qt 事件循环的线程上）。
barrier = threading.Barrier(8)
errors = []


def _work():
    try:
        barrier.wait(timeout=30)
        fc._shared_prefetch_thread()
    except BaseException as exc:          # noqa: BLE001 —— 子进程里如实上报
        errors.append(repr(exc))


workers = [threading.Thread(target=_work) for _ in range(8)]
for worker in workers:
    worker.start()
for worker in workers:
    worker.join()

pool = list(fc._shared_threads)
warned = [m for m in messages if "unique connections require" in m]
print("CHILD_ERRORS %d" % len(errors))
print("CHILD_THREADS %d" % fc.PREFETCH_THREADS)
print("CHILD_POOL %d" % len(pool))
print("CHILD_RUNNING_BEFORE %d" % sum(1 for t in pool if t.isRunning()))
print("CHILD_RECEIVERS %d" % (app.receivers(signal_name) - baseline_receivers))
print("CHILD_WARNINGS %d" % len(warned))

app.aboutToQuit.emit()                    # 与 exec() 退出是同一条信号

deadline = time.monotonic() + 5.0         # 有界总等待：正常瞬时（收口是同步的）
for thread in pool:
    thread.wait(max(0, int((deadline - time.monotonic()) * 1000)))

print("CHILD_POOL_AFTER %d" % len(fc._shared_threads))
print("CHILD_FINISHED_AFTER %d" % sum(1 for t in pool if t.isFinished()))
print("CHILD_RUNNING_AFTER %d" % sum(1 for t in pool if t.isRunning()))
native_deadline = time.monotonic() + 3.0
while process.num_threads() - baseline_native != 0 and time.monotonic() < native_deadline:
    time.sleep(0.02)
print("CHILD_NATIVE_DELTA_AFTER %d" % (process.num_threads() - baseline_native))
print("CHILD_PYTHON_THREADS_AFTER %d" % len(threading.enumerate()))
print("CHILD_END")
'''


def _run_quit_child(tmp_path):
    """跑子进程脚本，返回 (CompletedProcess, markers 字典)。"""
    import subprocess
    import sys

    repo_root = Path(__file__).resolve().parents[1]
    script = tmp_path / "frameseq_quit_child.py"
    script.write_text(_CHILD_QUIT_SCRIPT, encoding="utf-8")
    env = dict(os.environ)
    env["QT_QPA_PLATFORM"] = "offscreen"
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONPATH"] = os.pathsep.join(
        [str(repo_root)] + ([env["PYTHONPATH"]] if env.get("PYTHONPATH") else []))
    proc = subprocess.run(
        [sys.executable, str(script)],
        cwd=str(tmp_path), env=env, capture_output=True, text=True,
        timeout=180, encoding="utf-8", errors="replace",
    )
    marks = {}
    for line in (proc.stdout or "").splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[0].startswith("CHILD_") and parts[1].lstrip("-").isdigit():
            marks[parts[0]] = int(parts[1])
    return proc, marks


def test_about_to_quit_emit_really_shuts_prefetch_pool_down(tmp_path):
    """#408 ①②③（真 QApplication、真 emit、独立进程）：警告清零 + 退出真收口。

    这是 #408 的"功能性"那一半：改前 ``aboutToQuit`` 上根本没有接收者
    （``receivers()==0``），``emit()`` 之后 3 条预取线程照旧 running——退出收口
    只剩 atexit 兜底，而 atexit 跑在 QApplication 拆解之后。本用例逐条钉住：

    ① 建池全程零 ``unique connections require`` 警告；
    ② emit 之后池清空、每条 QThread ``isFinished()``、进程原生线程数回落、
       Python 线程无残留（``threading.enumerate()`` 只剩 MainThread）；
    ③ 8 个线程并发首次建池后，``aboutToQuit`` 上恰好 1 个接收者、池恰好
       ``PREFETCH_THREADS`` 条。

    ③ 的并发入口还顺带盖住了"接收者建在预热 worker 线程上"这条：那种线程没有
    Qt 事件循环，auto 连接会退化成 queued，emit 之后槽永远不跑（改前实测）。
    """
    proc, marks = _run_quit_child(tmp_path)
    out, err = proc.stdout or "", proc.stderr or ""
    assert proc.returncode == 0, f"stdout={out}\nstderr={err}"
    assert "CHILD_END" in out, f"子进程没跑完：stdout={out}\nstderr={err}"
    assert marks["CHILD_ERRORS"] == 0, out
    # ③ 并发建池：线程数恰好、接收者恰好 1、零 Qt 警告
    assert marks["CHILD_POOL"] == marks["CHILD_THREADS"], out
    assert marks["CHILD_RUNNING_BEFORE"] == marks["CHILD_THREADS"], out
    assert marks["CHILD_RECEIVERS"] == 1, out
    assert marks["CHILD_WARNINGS"] == 0, out
    # ② 真 emit 之后：真收口、真退出、真没泄漏
    assert marks["CHILD_POOL_AFTER"] == 0, out
    assert marks["CHILD_FINISHED_AFTER"] == marks["CHILD_THREADS"], out
    assert marks["CHILD_RUNNING_AFTER"] == 0, out
    assert marks["CHILD_NATIVE_DELTA_AFTER"] == 0, out
    assert marks["CHILD_PYTHON_THREADS_AFTER"] == 1, out


def test_decode_layer_attrs_are_properties():
    """decode_throttle_divisor/decode_pace_external 必须与 WebMClip 同形
    （property 只读）——`webm_clip.py::WebMClip.decode_throttle_divisor` / `frameseq_clip.py::FrameSeqClip.decode_throttle_divisor`，消费方按属性读，
    普通方法会在 FrameSeqClip 路径 TypeError（4.4b 评审实测）。"""
    assert isinstance(FrameSeqClip.__dict__["decode_throttle_divisor"], property)
    assert isinstance(FrameSeqClip.__dict__["decode_pace_external"], property)


# ------------------------------------------------------- O1：帧路径去浪费（2026-09-27）
class _PixmapProbe:
    """``frameseq_clip.QPixmap`` 的计数替身：记录 fromImage 的调用线程，转发真构建。

    测的是产品代码里那一次 QPixmap 构建请求（模块名绑定即 seam），不是产品对象替身。
    """

    calls: list[int] = []

    @staticmethod
    def fromImage(image):
        _PixmapProbe.calls.append(threading.get_ident())
        return QPixmap.fromImage(image)


class _DecodeProbe:
    """``frameseq_clip.QImage`` 的计数替身：记录"解一帧"（实测 ~1.2ms/帧）的次数。

    计数只认 ``scope``（本用例 tmp_path）下的帧文件：钉表后历史用例遗留的
    在播 clip 仍在后台推进解码，不收窄口径会把外来解码算进本用例（与
    test_frame_path_waste 的 H2 教训同款）。
    """

    def __init__(self):
        self.calls: list[str] = []
        self.scope: str = ""

    def __call__(self, path):
        import os as _os
        p = _os.path.normcase(str(path))
        if self.scope and not p.startswith(self.scope):
            return QImage(path)      # 范围外不计数
        self.calls.append(str(path))
        return QImage(path)


@pytest.fixture
def pixmap_probe(monkeypatch):
    from pet import frameseq_clip
    _PixmapProbe.calls = []
    monkeypatch.setattr(frameseq_clip, "QPixmap", _PixmapProbe)
    return _PixmapProbe


@pytest.fixture
def decode_probe(monkeypatch, tmp_path):
    from pet import frameseq_clip
    import os as _os
    probe = _DecodeProbe()
    probe.scope = _os.path.normcase(str(tmp_path))
    monkeypatch.setattr(frameseq_clip, "QImage", probe)
    # C2：本 fixture 的口径是"真实解码发生了几次"，而解码帧复用层（命中就不解）
    # 恰好会改变这个数字——断言强度不变的前提是本用例跑在**无复用层**的路径上。
    # 只在本 fixture 内关掉（C2 那一路的命中/共享由 tests/test_frame_cache.py 覆盖）。
    monkeypatch.setattr(frameseq_clip.frame_cache, "ENABLED", False)
    frameseq_clip.frame_cache.clear()
    return probe


def test_apply_builds_no_pixmap_and_current_pixmap_builds_lazily(
        tmp_path, pixmap_probe):
    """O1：上屏只存 QImage——QPixmap 由 currentPixmap() 消费者按帧惰性构建/缓存。

    overlay 渲染链（PetSprite → library.clip_current_image）只读 currentImage()，
    每帧 fromImage 是纯浪费；托盘/岛图标那类消费者仍必须拿到非空、同帧的 pixmap。
    """
    d = tmp_path / "clip"
    _make_frames(d, count=3)
    clip = FrameSeqClip(d)
    hits = []
    clip.frameChanged.connect(hits.append)
    try:
        clip.start()
        _pump_until(lambda: 0 in hits)
        clip._advance()
        _pump_until(lambda: hits == [0, 1])
        assert pixmap_probe.calls == [], "上屏/交付不得构建 QPixmap"

        img = clip.currentImage()
        pm1 = clip.currentPixmap()
        assert pm1 is not None and not pm1.isNull()
        assert len(pixmap_probe.calls) == 1
        # 语义与旧实现一致：返回值仍是当前显示帧那一张（同图、同像素）
        assert (pm1.width(), pm1.height()) == (img.width(), img.height())
        assert pm1.toImage().pixel(1, 1) == img.pixel(1, 1)
        assert clip.currentPixmap() is pm1, "同帧重复请求：复用缓存"
        assert len(pixmap_probe.calls) == 1

        clip._advance()                            # 新帧到达 → 缓存失效
        _pump_until(lambda: hits == [0, 1, 2])
        pm2 = clip.currentPixmap()
        assert pm2 is not None and pm2 is not pm1
        assert len(pixmap_probe.calls) == 2

        clip.clear_display_frame()                 # 清显示槽：pixmap 一并丢
        assert clip.currentPixmap() is None
        assert len(pixmap_probe.calls) == 2, "空显示槽不得构建 pixmap"
    finally:
        clip.close()


def test_warm_first_frame_never_builds_pixmap_off_gui_thread(tmp_path, pixmap_probe):
    """O1：warm_first_frame 跑在后台预热线程（library._run_phase / 落地预热 worker）。

    改前它在**非 GUI 线程**里 QPixmap.fromImage——Qt 的 QPixmap 只能在 GUI 线程
    构造。改后预热只解 QImage，pixmap 留给 GUI 线程按需构建。

    提交（显示槽写入）经 queued 信号投递到 clip 所属线程，因此等到事件队列
    排空才算"预热产物到货"——期间后台线程同样不得构建 QPixmap。
    """
    d = tmp_path / "clip"
    _make_frames(d, count=3)
    clip = FrameSeqClip(d)
    try:
        t = threading.Thread(target=clip.warm_first_frame, daemon=True)
        t.start()
        t.join(5.0)
        assert not t.is_alive()
        assert pixmap_probe.calls == [], "预热线程构建 QPixmap = 跨线程用 QPixmap"
        _pump_until(lambda: clip.currentImage() is not None)  # 提交队列排空
        assert clip.currentImage() is not None      # 预热产物仍在（QImage 跨线程安全）
        pm = clip.currentPixmap()
        assert pm is not None and pixmap_probe.calls == [threading.get_ident()]
    finally:
        clip.close()


def test_warm_then_start_reuses_frame_zero_without_second_decode(
        tmp_path, decode_probe):
    """O1：预热已解出帧 0 → 起播直接上屏，prefetch worker 不再解第二遍。

    旧行为：warm 解帧 0 上屏 → start() 见 _pending 无 0 → 又向 worker 请求帧 0
    （一次 ~1.2ms 帧解码 + 一次线程往返延迟）；预热等于半白做。
    """
    d = tmp_path / "clip"
    _make_frames(d, count=4)
    f0 = str(sorted(d.glob("f_*.webp"))[0])
    clip = FrameSeqClip(d)
    hits = []
    clip.frameChanged.connect(hits.append)
    try:
        clip.warm_first_frame()
        assert decode_probe.calls == [f0]
        warm = clip.currentImage()
        assert warm is not None

        assert clip.start() is True
        assert hits == [0], "预热帧在 start() 即上屏（帧 0 通知同步发出）"
        assert clip.currentImage() is warm, "复用同一份预热 QImage"
        QApplication.processEvents()                # 事件泵一轮：预取线程若有交付也在此到
        assert decode_probe.calls.count(f0) == 1, "起播不得再解一遍帧 0"
        assert clip._awaiting == -1                 # 没进"等帧 0"
    finally:
        clip.close()


def test_start_reuses_displayed_frame_zero(tmp_path, decode_probe):
    """O1：显示槽已是第 0 帧（上一圈停在帧 0）→ start() 不再请求帧 0。"""
    d = tmp_path / "clip"
    _make_frames(d, count=4)
    f0 = str(sorted(d.glob("f_*.webp"))[0])
    clip = FrameSeqClip(d)
    hits = []
    clip.frameChanged.connect(hits.append)
    try:
        clip.start()
        # 确定性纪律（同 test_playthrough_ends_with_finished）：停掉真实计时器，
        # 避免负载下帧 1 已到货时在 processEvents 里抢跑推进到帧 1 再断言。
        clip._timer.stop()
        _pump_until(lambda: 0 in hits)
        assert clip.currentFrameNumber() == 0
        assert decode_probe.calls.count(f0) == 1
        clip.stop()
        assert clip.start() is True
        clip._timer.stop()                  # 只验预取链路进 _pending，不让计时器先消费帧 1
        assert hits == [0, 0]
        assert clip._awaiting == -1                 # 未请求帧 0（无需等）
        _pump_until(lambda: 1 in clip._pending)     # 预取链路仍按旧深度续（帧 1 在途）
        assert decode_probe.calls.count(f0) == 1, "帧 0 不得二次解码"
    finally:
        clip.close()


def test_clear_display_frame_releases_pinned_first_frame(tmp_path, decode_probe):
    """pinned clip 的显示槽同样被 release_idle 回收（真机 A/B 撤回 O1 保留）。

    保留每 pinned clip 1 帧在三宠下实测多占 ~17.5MB 私有内存，只省一次 ~1.2ms
    帧 0 解码。回收后再起播：帧 0 恰好解一次、正常上屏。
    """
    d = tmp_path / "clip"
    _make_frames(d, count=4)
    clip = FrameSeqClip(d)
    hits = []
    clip.frameChanged.connect(hits.append)
    try:
        clip._ffr_pinned = True
        clip.warm_first_frame()
        assert clip.currentImage() is not None

        clip.clear_display_frame()
        assert clip.currentImage() is None, "pinned 也不常驻显示帧"
        assert clip._pm is None

        f0 = str(d / "f_0001.webp")
        before = decode_probe.calls.count(f0)
        assert clip.start() is True
        _pump_until(lambda: 0 in hits)
        assert clip.currentImage() is not None
        assert decode_probe.calls.count(f0) == before + 1, "帧 0 恰好重解一次"
    finally:
        clip.close()


def test_stop_and_clear_drop_inflight_pending(tmp_path):
    """O1：stop()/clear_display_frame() 丢掉在途到货帧（非 pinned clip）。

    在途结果只对"这一圈播放"有意义；停播后留着就是每 clip 1 帧的常驻浪费。
    pinned clip 例外（上一用例的预热帧 0 就寄存在 _pending 里）。
    """
    d = tmp_path / "clip"
    _make_frames(d, count=4)
    clip = FrameSeqClip(d)
    pinned = FrameSeqClip(d)
    try:
        in_flight = QImage(str(d / "f_0004.webp"))
        clip._pending[3] = in_flight
        clip.stop()
        assert clip._pending == {}

        pinned._ffr_pinned = True
        pinned._pending[3] = in_flight
        pinned.stop()
        assert 3 in pinned._pending
    finally:
        clip.close()
        pinned.close()


def test_retained_frame_is_not_reused_as_frame_zero(tmp_path, decode_probe):
    """O1 反向守门：显示槽里留的不是帧 0 时，start() 不得把它当成帧 0 复用。

    停播后显示槽留的是"当前那张"（可能是上一圈的末帧），_cur 也不一定是 0。
    复用判据必须是**这张图自己的帧号**，否则 start() 会把末帧当帧 0 上屏
    （画面与播放位置不一致）。
    """
    d = tmp_path / "clip"
    _make_frames(d, count=4)
    clip = FrameSeqClip(d)
    hits = []
    clip.frameChanged.connect(hits.append)
    try:
        clip._ffr_pinned = True
        clip.start()
        _pump_until(lambda: 0 in hits)
        clip.jumpToFrame(3)                         # 显示槽 = 帧 3（_cur = 3）
        last = clip.currentImage()
        clip.stop()                                 # 停在帧 3（显示槽保留当前图）
        assert clip.currentImage() is last
        assert clip._img_frame == 3

        decodes = len(decode_probe.calls)
        hits.clear()                                # 重启后的交付序列从零记起
        assert clip.start() is True
        assert clip.currentImage() is last, "帧 3 留作兜底，直到真帧 0 到货"
        _pump_until(lambda: clip.currentImage() is not last)
        # 时序口径：断言「重启后第一拍交付的是帧 0」而不是「此刻停在帧 0」——
        # 慢 runner 上帧表可能在断言前又推进了一拍（macOS CI 实测 assert 1==0
        # 抖动红），交付序列的首元素才是本用例要守的语义。
        assert hits and hits[0] == 0, "重启后首拍交付必须是帧 0"
        # 帧 0 解码计数同理只数「快照之后的帧 0」：第一圈链式预取的帧 1 可能
        # 在慢 runner 上于快照之后才落账（解码在 worker 线程、计数以调用线程
        # 为准），把总帧数差钉成 1 会把那次迟到误算进来（macOS CI 实测抖动）。
        frame0_after = [c for c in decode_probe.calls[decodes:]
                        if c.endswith("f_0001.webp")]
        assert len(frame0_after) == 1, "重启后帧 0 恰好解一次"
    finally:
        clip.close()


def test_single_frame_clip_starts_and_finishes(tmp_path, decode_probe):
    """边界：单帧素材——起播复用、推进即 finished，不越界请求。"""
    d = tmp_path / "clip"
    _make_frames(d, count=1)
    clip = FrameSeqClip(d)
    done = []
    clip.finished.connect(lambda: done.append(1))
    try:
        clip.warm_first_frame()
        assert clip.start() is True
        assert clip.currentImage() is not None
        assert clip.currentPixmap() is not None
        clip._advance()                             # 越末帧 → finished
        assert done == [1]
        assert len(decode_probe.calls) == 1         # 只有预热那一次解码
    finally:
        clip.close()


# ------------------------------------------------- 帧表懒列（R1：构造零 glob）
@pytest.fixture
def glob_probe(monkeypatch):
    """``pathlib.Path.glob`` 计数替身：转发真列目录，记录每次 (目录, 模式)。

    测的是"构造/元信息是否去列目录"这个产品行为（模块层 seam），产品对象全真。
    """
    import pathlib
    calls: list[tuple[str, str]] = []
    real_glob = pathlib.Path.glob

    def counting_glob(self, pattern, *args, **kwargs):
        calls.append((str(self), pattern))
        return real_glob(self, pattern, *args, **kwargs)

    monkeypatch.setattr(pathlib.Path, "glob", counting_glob)
    return calls


def _frame_globs(calls):
    return [c for c in calls if c[1] == "f_*.webp"]


def test_construct_lists_no_frames_and_meta_covers_metadata(tmp_path, glob_probe):
    """构造 N 个 clip 零 glob；frameCount/duration 走 meta，也不 glob。

    改前：每个 clip 构造即 ``sorted(dir.glob("f_*.webp"))``——每帧一个 Path 对象
    （实测每 clip ~239 个），低优先级预热为每宠整库随机 clip 建对象，多出
    90-110MB 堆。
    """
    d = tmp_path / "clip"
    _make_frames(d, count=5)
    clips = [FrameSeqClip(d) for _ in range(5)]
    try:
        assert _frame_globs(glob_probe) == [], "构造阶段不得列帧目录"
        for clip in clips:
            assert clip.frameCount() == 5
            assert clip.duration() == pytest.approx(5 / 24.0)
        assert _frame_globs(glob_probe) == [], "frameCount/duration 不得列帧目录"
    finally:
        for clip in clips:
            clip.close()


def test_start_never_lists_frames_when_meta_has_the_count(tmp_path, glob_probe):
    """M1：meta 带帧数时，整条播放路径（起播/跳帧/预热/推进）零 glob。

    改前（R1 懒列版）：起播在锁内 glob 一次并常驻 Path 列表。改后帧表按编号
    现推，glob 只留给 meta 缺失/非法的兜底（见
    ``test_frame_count_falls_back_to_listing_without_meta_frames``）。
    """
    d = tmp_path / "clip"
    _make_frames(d, count=3)
    clip = FrameSeqClip(d)
    hits = []
    clip.frameChanged.connect(hits.append)
    try:
        assert _frame_globs(glob_probe) == [], "起播前就列帧表 = 白建 Path 对象"
        assert clip.frameCount() == 3               # meta 已带帧数
        assert clip.start() is True
        _pump_until(lambda: 0 in hits)            # 帧 0 异步交付（真预取线程）
        assert clip.currentImage() is not None
        assert _frame_globs(glob_probe) == [], "起播不得列帧目录（meta 是权威）"

        assert clip.jumpToFrame(2) is True
        assert clip.warm_first_frame() is None
        clip._advance()                             # 末帧后 finished
        assert _frame_globs(glob_probe) == [], "播放路径不得列帧目录"
        assert clip.frameCount() == 3
    finally:
        clip.close()


def test_frame_count_falls_back_to_listing_without_meta_frames(
        tmp_path, glob_probe):
    """meta 缺 ``frames``（或非法）→ 帧数查询兜底列目录。"""
    d = tmp_path / "clip"
    _make_frames(d, count=4)
    meta = json.loads((d / "meta.json").read_text(encoding="utf-8"))
    del meta["frames"]
    (d / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
    clip = FrameSeqClip(d)
    try:
        assert clip.frameCount() == 4
        assert len(_frame_globs(glob_probe)) == 1
        assert clip.duration() == pytest.approx(4 / 24.0)   # 已列 → 零额外 glob
        assert len(_frame_globs(glob_probe)) == 1
    finally:
        clip.close()


def test_invalid_meta_frames_falls_back_and_empty_dir_still_fails(
        tmp_path, glob_probe):
    """非法 ``frames``（0/字符串）按无效处理；空目录仍 start False + 一次告警。"""
    d = tmp_path / "clip"
    _make_frames(d, count=2)
    meta = json.loads((d / "meta.json").read_text(encoding="utf-8"))
    meta["frames"] = 0
    (d / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
    clip = FrameSeqClip(d)
    try:
        assert clip.frameCount() == 2                # 0 无效 → 兜底列目录
        assert len(_frame_globs(glob_probe)) == 1
    finally:
        clip.close()

    # 字符串帧数同样是无效值（口径对齐 frameseq_provision.is_complete）
    meta["frames"] = "2"
    (d / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
    clip3 = FrameSeqClip(d)
    globs_before = len(_frame_globs(glob_probe))
    try:
        assert clip3.frameCount() == 2
        assert len(_frame_globs(glob_probe)) == globs_before + 1
    finally:
        clip3.close()

    empty = tmp_path / "empty"
    empty.mkdir()
    clip2 = FrameSeqClip(empty)
    errs = []
    clip2.errorOccurred.connect(errs.append)
    try:
        assert clip2.start() is False
        assert len(errs) == 1
        assert clip2.frameCount() == 1
    finally:
        clip2.close()


# --------------------------------------------- M1：帧表去物化（2026-09-28）
def _live_path_count() -> int:
    """进程内活着的 ``pathlib.Path`` 对象数（"帧表是否常驻 Path"的直接证据）。

    ``gc.get_objects()`` 里也有 ``weakref.proxy``：代理目标一旦回收，``isinstance``
    会对那个代理抛 ``ReferenceError``（分片全量里实测过：探针自己被一个已死的
    代理打断，与帧表无关）。所以先按 ``type()`` 摘掉弱引用代理（不 deref 就不会
    炸），再数**判得出类型**的对象——只回答"现在还有多少 Path 活者"。
    """
    gc.collect()
    proxies = weakref.ProxyTypes
    alive = 0
    for obj in gc.get_objects():
        if type(obj) in proxies:       # 代理不会是 Path；碰它才会抛 ReferenceError
            continue
        try:
            if isinstance(obj, Path):
                alive += 1
        except ReferenceError:         # 其它已失效的弱引用包装：判不了类型，不计
            continue
    return alive


def test_live_path_count_survives_a_dead_weakref_proxy():
    """探针不许被 gc 里"已死的弱引用代理"打断（分片全量实测：ReferenceError）。

    ``weakref.proxy`` 自身被 gc 追踪；目标回收后仍留在 ``gc.get_objects()`` 里，
    对它做 ``isinstance`` 会抛 ``ReferenceError: weakly-referenced object no longer
    exists``——那是探针崩了，不是帧表常驻 Path。这条用例把那个形状固定下来：
    存活计数必须跳过代理，且仍数得见真正活着的 Path。
    """
    class _Victim:
        pass

    victim = _Victim()
    proxy = weakref.proxy(victim)
    del victim
    gc.collect()
    keeper = [proxy]                        # 容器活着 ⇒ 代理仍在 gc 遍历结果里
    hoard = [Path(f"/tmp/live-{index}.webp") for index in range(3)]
    try:
        assert _live_path_count() >= 3      # 不抛且数得见真 Path
    finally:
        del hoard, keeper


def test_play_path_never_lists_frames_when_meta_is_authoritative(
        tmp_path, glob_probe):
    """M1：meta 权威 → 路径按编号现推，播放路径零 glob、零物化 Path 列表。

    改前：首次预热/起播 glob 一次并把 ~240 个 Path 常驻 ``_frames`` 且永不释放
    （实测 106 段 × 3 宠 ≈110MB RSS，``library.release_idle_frames`` 也不回收
    它）。素材命名是转换器写出的连续 ``f_%04d.webp``、帧数以 meta 的 ``frames``
    为权威，因此路径可以现推：``_frames[i]`` = ``dir/f_{i+1:04d}.webp``。
    """
    d = tmp_path / "clip"
    _make_frames(d, count=240)
    before = _live_path_count()
    clip = FrameSeqClip(d)
    try:
        assert clip.frameCount() == 240                  # 元信息走 meta，零 glob
        clip.warm_first_frame()                          # 生产预热入口
        assert clip.start() is True
        _pump_until(lambda: clip.currentImage() is not None)
        assert clip.jumpToFrame(239) is True
        clip._advance()                                  # 末帧后 finished

        assert _frame_globs(glob_probe) == [], "meta 权威：播放路径不得列帧目录"
        assert not isinstance(clip._frames, list), "帧表不得物化 Path 列表"
        assert len(clip._frames) == 240                  # 逻辑帧数仍以 meta 为准
        assert clip._frames[0] == d / "f_0001.webp"      # 路径按编号现推
        assert clip._frames[239] == d / "f_0240.webp"
        assert _live_path_count() - before < 20, "帧表不得常驻 Path 对象"
    finally:
        clip.close()


# ---------------------------------------- 收口：worker 回收（O2，2026-10-03）
def test_library_shutdown_closes_frameseq_clip_and_retires_worker(tmp_path):
    """库收口必须走 clip.close()：FrameSeqClip 的 worker 受控退役（不跨线程销毁）。

    改前 library.shutdown 的收口循环只试 cleanup（仅 WebMClip 有）否则 stop()，
    FrameSeqClip 永远走 stop 分支、close() 零调用 → worker 失去受控退役路径，
    只能靠 Python GC 在某个随机线程析构一个亲和于共享预取线程的 QObject
    （该文件 :84-92 的同类 AV 前科）。2026-10-03 起退休口径是「断信号 + 留引用」
    而非 deleteLater（挂在死线程队列里的 DeferredDelete 在共享线程被杀/重建时是
    实测的 access violation 源，邻域连跑 3/17 vs 0/6）；F1 在此之上补齐回收：
    退役槽排进 worker **自己的线程**（队列屏障 + deleteLater），销毁确认落地后
    钉表注销——引用不必再留到进程退出。
    """
    import shiboken6

    videos = _make_pack(tmp_path)
    lib = MovieLibrary(character_id="shenshen", asset_dir=videos,
                       prewarm_enabled=False)
    try:
        clip = lib.movie("x")
        assert isinstance(clip, FrameSeqClip)
        worker = clip._worker
        assert shiboken6.isValid(worker) and clip._prefetch_thread.isRunning()

        lib.shutdown()

        assert clip._closed is True, "库收口必须调 close()"
        assert clip._worker is worker and clip._retired_workers[-1] is worker, \
            "退役先留引用：销毁由 worker 自己的线程接手（不跨线程销毁）"
        assert clip._timer.isActive() is False
        # 屏障确认后：worker 在共享预取线程上销毁（不是 GUI 线程/GC 代劳）
        _pump_until(lambda: not shiboken6.isValid(worker), timeout_s=10.0)
    finally:
        lib.shutdown()


def test_frameseq_close_is_idempotent(tmp_path):
    """close() 幂等：重复调用不重复退役（_retired_workers 只入列一次）。"""
    d = tmp_path / "clip"
    _make_frames(d, count=3)
    clip = FrameSeqClip(d)
    worker = clip._worker
    clip.close()
    assert clip._closed is True
    # 身份比较而非 ==：worker 的销毁是异步的，失效包装对象的 == 语义不可依赖
    assert len(clip._retired_workers) == 1
    assert clip._retired_workers[0] is worker

    clip.close()  # 二次调用：幂等 no-op
    clip.close()
    assert len(clip._retired_workers) == 1
    assert clip._retired_workers[0] is worker


# ---------------------------------------- F1：收口回收（钉表注销协议）
def _pinned(table, obj) -> bool:
    """钉表是否强引用着 obj（身份比较：失效包装对象的 == 语义不可依赖）。"""
    return any(entry is obj for entry in table)


def test_close_releases_display_cache_and_unpins_after_drain(tmp_path):
    """F1：close() 当场交还显示缓存；排空确认落地后从进程级钉表注销。

    改前 ``_LIVE_CLIPS``/``_LIVE_WORKERS`` append-only、``close()`` 只把 worker
    塞进 ``_retired_workers``：每个收口的 clip 连同显示 QImage（~0.88MB）与 worker
    永久钉住；切角色时旧库每次新建的那批全部命中这条路径。
    """
    import pet.frameseq_clip as fs

    d = tmp_path / "clip"
    _make_frames(d, count=4)
    before_clips = len(fs._LIVE_CLIPS)
    before_workers = len(fs._LIVE_WORKERS)
    clip = FrameSeqClip(d)
    hits = []
    clip.frameChanged.connect(hits.append)
    assert clip.start() is True
    _pump_until(lambda: 0 in hits)
    assert clip.currentImage() is not None and clip.currentPixmap() is not None
    worker = clip._worker
    assert _pinned(fs._LIVE_CLIPS, clip) and _pinned(fs._LIVE_WORKERS, worker)

    # worker 销毁线程的取证：销毁发生在它自己所属的线程上才算收口正确
    destroy_threads: list[int] = []
    worker.destroyed.connect(
        lambda *_a: destroy_threads.append(threading.get_ident()))

    clip.close()

    # ① 停止接收：显示缓存当场交还内存（此后没有播放路径再读它）
    assert clip.currentImage() is None, "close 后显示槽必须交还"
    assert clip.currentPixmap() is None, "close 后惰性 pixmap 必须交还"
    assert clip._pending == {}

    # ②③④ 屏障确认（retired 排在在途交付之后）→ clip 注销；worker 在自己线程上
    # 销毁后才摘表（销毁未完成就摘 = 让 GC 在随机线程析构一个 QObject）
    _pump_until(lambda: not _pinned(fs._LIVE_CLIPS, clip), timeout_s=10.0)
    assert clip._drained is True
    _pump_until(lambda: not fs._pin_alive(worker), timeout_s=10.0)
    assert destroy_threads, "worker 的销毁必须能被观察到（destroyed 信号）"
    assert destroy_threads[0] != threading.get_ident(), \
        "worker 必须在自己的线程上销毁，不得由 GUI 线程/GC 代劳"
    fs.reap_retired_objects()
    assert not _pinned(fs._LIVE_WORKERS, worker)
    assert len(fs._LIVE_CLIPS) <= before_clips
    assert len(fs._LIVE_WORKERS) <= before_workers


def _create_and_close_clips(d, count: int = 5):
    """建 count 个 clip、制造在途交付、全部 close，并等排空确认落地。

    返回值只带弱引用与 worker 包装对象：clip 的强引用随本函数退出释放（"包装对象
    可回收"就是靠这一点）。断言写在调用方。
    """
    import pet.frameseq_clip as fs

    clips = [FrameSeqClip(d) for _ in range(count)]
    refs = [weakref.ref(c) for c in clips]
    workers = [c._worker for c in clips]
    for clip in clips:
        assert clip.start() is True          # 制造在途预取与在途交付
    for clip in clips:
        clip.close()
    # clip 侧由排空确认自动注销（retired FIFO 排在更早投递的交付之后）
    _pump_until(lambda: not any(_pinned(fs._LIVE_CLIPS, c) for c in clips),
                timeout_s=10.0)
    # worker 侧：retire 槽在自己线程上跑完、C++ 侧销毁落地
    _pump_until(lambda: all(not fs._pin_alive(w) for w in workers),
                timeout_s=10.0)
    return refs, workers


def test_closed_clips_keep_pin_tables_bounded_and_wrappers_collectable(tmp_path):
    """F1：创建并关闭 N 个 clip → 钉表有界、包装对象可回收（无需外部回收调用）。

    clip 侧由排空确认自动注销（``retired`` FIFO 排在更早投递的交付之后）；worker
    侧等 C++ 侧真销毁后由 ``reap_retired_objects`` 摘除（每次 close / 每次排空确认
    落地后顺手清一次）。
    """
    import pet.frameseq_clip as fs

    d = tmp_path / "clip"
    _make_frames(d, count=4)
    before_clips = len(fs._LIVE_CLIPS)
    before_workers = len(fs._LIVE_WORKERS)
    refs, workers = _create_and_close_clips(d, count=5)

    fs.reap_retired_objects()
    assert not any(_pinned(fs._LIVE_WORKERS, w) for w in workers)
    assert len(fs._LIVE_CLIPS) <= before_clips
    assert len(fs._LIVE_WORKERS) <= before_workers
    gc.collect()
    assert all(ref() is None for ref in refs), \
        "已收口且交付排空的 clip 包装对象必须可回收"


def _drop_library_without_shutdown(videos):
    """建库 → 取帧序列 clip → 丢弃整库（未 shutdown）→ 等钉表摘除。

    返回 clip 的弱引用；函数退出时释放对 clip 的强引用，调用方据此断言可回收。
    """
    import pet.frameseq_clip as fs

    before_clips = len(fs._LIVE_CLIPS)
    before_workers = len(fs._LIVE_WORKERS)
    lib = MovieLibrary(character_id="shenshen", asset_dir=videos,
                       prewarm_enabled=False)
    clip = lib.movie("x")
    assert isinstance(clip, FrameSeqClip)
    held = clip                   # 保持强引用：断言"已从钉表摘除"用身份比较
    worker = clip._worker
    ref = weakref.ref(clip)
    assert _pinned(fs._LIVE_CLIPS, held) and _pinned(fs._LIVE_WORKERS, worker)

    del clip, lib                 # 未 shutdown：库被丢弃（切角色路径的形状）
    gc.collect()

    _pump_until(lambda: not _pinned(fs._LIVE_CLIPS, held), timeout_s=10.0)
    _pump_until(lambda: not fs._pin_alive(worker), timeout_s=10.0)
    fs.reap_retired_objects()
    assert not _pinned(fs._LIVE_WORKERS, worker)
    assert len(fs._LIVE_CLIPS) <= before_clips
    assert len(fs._LIVE_WORKERS) <= before_workers
    return ref


def test_library_dropped_without_shutdown_releases_dead_pins(tmp_path):
    """F1/切角色路径：库被直接丢弃（未 shutdown）→ 子 clip 与 worker 一并回收。

    ``app.py`` 切角色是新建库 + 丢旧库（旧窗 deleteLater，不走 closeEvent →
    ``lib.shutdown()`` 零调用）：clip 的 C++ 侧随父库销毁，包装对象却留在
    ``_LIVE_CLIPS`` 里带着显示 QImage 常驻；worker 不是库的子对象、也不会被
    任何路径退役。库销毁后由一次机会式 reap 摘掉（含给仍活着的 worker 补排退役）。
    连丢三次库 = 连切三次角色的形状：钉表不得随切换次数线性增长。
    """
    import pet.frameseq_clip as fs

    videos = _make_pack(tmp_path)
    baseline_clips = len(fs._LIVE_CLIPS)
    baseline_workers = len(fs._LIVE_WORKERS)
    for _ in range(3):
        ref = _drop_library_without_shutdown(videos)
        gc.collect()
        assert ref() is None, "库销毁后已收口的 clip 包装对象必须可回收"
        assert len(fs._LIVE_CLIPS) <= baseline_clips
        assert len(fs._LIVE_WORKERS) <= baseline_workers


# ------------------------------ 后台预热提交（O3：显示槽只由 GUI 线程写）
class _GatedDecodeProbe:
    """``frameseq_clip.QImage`` 计数替身：非 GUI 线程的加载在闸门上阻塞。

    复现"后台已检查过显示槽为空、正在解码"的那段窗口：闸门放行前前台可以
    任意提交新帧。测的是产品代码那一次解码请求（模块名绑定即 seam）。
    """

    def __init__(self):
        self.entered = threading.Event()
        self.release = threading.Event()
        self.gui_thread = threading.get_ident()
        self.calls: list[tuple[int, str]] = []

    def __call__(self, path):
        self.calls.append((threading.get_ident(), str(path)))
        if threading.get_ident() != self.gui_thread:
            self.entered.set()
            self.release.wait(10.0)
        return QImage(path)


def test_background_warm_never_overwrites_newer_displayed_frame(
        tmp_path, monkeypatch):
    """后台预热不得倒写显示槽：提交走 GUI 线程、槽内复核空槽。

    改前 warm_first_frame 在后台线程里"检查 _img is None → 解 QImage（IO）→
    _apply(img, 0)"三步无原子性：期间 GUI 起播/跳帧提交的新帧会被倒写成帧 0
    （图与帧号不一致），release_idle_frames 刚清空的槽也会被重新填回。
    """
    from pet import frameseq_clip

    d = tmp_path / "clip"
    _make_frames(d, count=4)
    probe = _GatedDecodeProbe()
    monkeypatch.setattr(frameseq_clip, "QImage", probe)
    clip = FrameSeqClip(d)
    try:
        worker = threading.Thread(target=clip.warm_first_frame, daemon=True)
        worker.start()
        assert probe.entered.wait(5.0), "后台预热未进入解码"
        assert clip.currentImage() is None, "后台此刻还没提交（显示槽为空）"

        # 前台（GUI 线程）在后台解码期间提交帧 3
        assert clip.jumpToFrame(3) is True
        newer = clip.currentImage()
        assert clip._img_frame == 3

        probe.release.set()
        worker.join(5.0)
        assert not worker.is_alive()
        # 后台的提交是 queued 到 GUI 线程的：排空事件队列后必须被复核拦下
        for _ in range(3):
            QApplication.processEvents()

        assert clip._img_frame == 3, "后台预热把显示槽倒写成帧 0 了"
        assert clip.currentImage() is newer, "显示槽必须是前台提交的那一帧"
        assert 0 not in clip._pending, "被拦下的预热帧不得寄存回 _pending"
    finally:
        clip.close()


# ------------------------------ F1：屏障语义（复用上面的解码闸门做在途构造）
def test_close_barrier_waits_for_inflight_prefetch(tmp_path, monkeypatch):
    """F1：退役屏障排在在途 prefetch 之后——闸门不放行，排空确认就不能落地。

    构造（worker 侧解码卡在闸门上 = 在途请求还没处理完）：close() 只能把 retire
    排进 worker 线程的事件队列。确认（``_drained``）必须等那道在途请求处理完才
    可能出现，因此"确认已到"就等于"此后不再有更早投递的交付在飞"——钉表注销
    就是靠这条不变量才安全。
    """
    from pet import frameseq_clip as fs

    d = tmp_path / "clip"
    _make_frames(d, count=4)
    probe = _GatedDecodeProbe()
    monkeypatch.setattr(fs, "QImage", probe)
    clip = FrameSeqClip(d)
    hits = []
    clip.frameChanged.connect(hits.append)
    try:
        clip._timer.stop()                  # 只留显式预取，帧表不自推进
        assert clip.start() is True         # 请求帧 0 → worker 卡在解码闸门上
        assert probe.entered.wait(5.0), "worker 未进入解码闸门"

        clip.close()
        for _ in range(20):                 # 给确认足够的事件循环机会（不被它等）
            QApplication.processEvents()
        assert clip._drained is False, "在途 prefetch 未处理完，排空确认不得落地"
        assert _pinned(fs._LIVE_CLIPS, clip), "确认落地前必须继续钉住（UAF 窗口）"

        probe.release.set()
        _pump_until(lambda: clip._drained, timeout_s=10.0)
        _pump_until(lambda: not _pinned(fs._LIVE_CLIPS, clip), timeout_s=10.0)
        assert hits == [], "收口后不得再上屏（在途交付不得越过确认）"
        assert clip.currentImage() is None
    finally:
        probe.release.set()
        clip.close()


def test_background_warm_commits_pending_frame_zero_for_start(
        tmp_path, decode_probe):
    """正常路子（生产预热线程）：提交经 GUI 线程照旧落地，起播零解码。

    与 test_warm_then_start_reuses_frame_zero_without_second_decode 同一口径，
    只是预热跑在后台线程（生产路径）——预热结果寄存 _pending[0]、显示槽是帧 0，
    start() 直接弹出来上屏、不再让 worker 解第二遍。
    """
    d = tmp_path / "clip"
    _make_frames(d, count=4)
    f0 = str(d / "f_0001.webp")
    clip = FrameSeqClip(d)
    hits = []
    clip.frameChanged.connect(hits.append)
    try:
        worker = threading.Thread(target=clip.warm_first_frame, daemon=True)
        worker.start()
        worker.join(5.0)
        assert not worker.is_alive()

        _pump_until(lambda: clip._img_frame == 0)     # 提交在 GUI 线程落地
        warm = clip.currentImage()
        assert warm is not None and clip._pending[0] is warm
        assert decode_probe.calls.count(f0) == 1

        assert clip.start() is True
        assert hits == [0], "预热帧在 start() 即上屏（帧 0 通知同步发出）"
        assert clip.currentImage() is warm
        assert clip._awaiting == -1                   # 没进"等帧 0"
        QApplication.processEvents()
        assert decode_probe.calls.count(f0) == 1, "起播不得再解一遍帧 0"
    finally:
        clip.close()


def test_background_warm_on_half_destroyed_clip_degrades_quietly(tmp_path):
    """半销毁（C++ 侧已删）clip 的后台预热：安静降级，绝不把异常抛给预热线程。

    新提交路径要读线程归属、要投递信号，两者在已删对象上都会 RuntimeError；
    预热是尽力而为的后台动作（library._run_phase 逐 clip 吞异常），这里按既有
    口径安静返回，等下一次起播同步解码。
    """
    import shiboken6

    d = tmp_path / "clip"
    _make_frames(d, count=2)
    clip = FrameSeqClip(d)
    shiboken6.delete(clip)                        # 同步销毁 C++ 侧，包装器留下
    assert not shiboken6.isValid(clip)
    errors: list = []

    def _run() -> None:
        try:
            clip.warm_first_frame()
        except BaseException as exc:              # noqa: BLE001 - 断言"什么都没抛"
            errors.append(exc)

    worker = threading.Thread(target=_run, daemon=True)
    worker.start()
    worker.join(5.0)
    assert not worker.is_alive()
    assert errors == [], f"半销毁 clip 的预热不得抛异常：{errors}"


def test_dropped_without_close_stays_pinned_for_inflight_delivery(tmp_path):
    """丢弃未 close 的 clip：clip 与 worker 必须被进程级强钉（在途交付安全落地）。

    崩溃家族根因（mac CI 原生栈实锤）：clip 被 GC 析构时，共享预取线程的在途
    queued 交付（``_on_loaded`` / ``prefetch``）命中死对象 = UAF 段错误
    （QThread::exec → sendPostedEvents → qtPythonMetacall，KERN_INVALID_ADDRESS
    at 0x8）。钉表让"丢弃未收口"路径的对象存活到进程退出，交付安全落地。
    """
    import pet.frameseq_clip as fs

    d = tmp_path / "clip"
    _make_frames(d, count=4)
    before_c, before_w = len(fs._LIVE_CLIPS), len(fs._LIVE_WORKERS)
    clip = FrameSeqClip(d)
    clip.start()
    clip._request(1)                      # 制造在途交付
    worker = clip._worker
    del clip                              # 丢弃，不 close
    gc.collect()
    assert len(fs._LIVE_CLIPS) == before_c + 1, "clip 必须入钉表"
    assert len(fs._LIVE_WORKERS) == before_w + 1, "worker 必须入钉表"
    assert worker in fs._LIVE_WORKERS
    # 泵事件让在途交付落地：钉住的对象接管 = 不崩（修复前这里是 UAF 窗口）
    for _ in range(40):
        QApplication.processEvents()
        time.sleep(0.005)
