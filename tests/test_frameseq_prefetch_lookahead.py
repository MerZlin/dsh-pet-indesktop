# -*- coding: utf-8 -*-
"""D3.1d 回归：帧序列预取前瞻（``PREFETCH_LOOKAHEAD``）真的把尖峰吸收掉。

实机机制（``evidence/45/d31b-frame-cache.md`` §1.3 + ``d31d-tail-fix.md``）：
一拍 41.7ms、单帧解码 ~2.03ms，接线前是**链式单帧预取**（消费第 n 帧后才
请求 n+1），因此同一时刻最多 1 帧在途、余量只有一拍多一点。GUI 线程任何一次
超预算的拍（8 宠同一拍里各建一个 clip 的实测尖峰 9.66–13.58ms）都会让 worker
的交付晚于下一拍到货，``_advance`` 记一次「到期帧未就绪」。

本文件的三条验收：
1. **机制**：起播后一次铺开 ``PREFETCH_LOOKAHEAD`` 帧（不是 1 帧）；
2. **行为**：同样的尖峰调度下，前瞻 1 会缺帧、前瞻 3 不缺帧（红→绿）；
3. **有界**：在途 + 已到货帧数永不超过前瞻深度（内存上界成立）。

纪律（AGENTS.md 时序测试）：不 sleep 赌时序——钟经 ``frameseq_clip._now``
注入，worker 用确定性的"就绪时刻"模型（解码耗时 + 一次尖峰阻塞），
逐拍手动派发 ``_on_loaded``，帧定时器事件不进事件循环。
"""
from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtGui import QImage
from PySide6.QtWidgets import QApplication

from pet import frameseq_clip, perf_stats
from pet.frameseq_clip import FrameSeqClip
from tests.test_frameseq_clip import _make_frames

app = QApplication.instance() or QApplication([])

#: 一拍（帧表定时器间隔，24fps 素材）
TICK_MS = 1000.0 / 24.0
#: 单帧解码成本（实机口径 2.03ms，见 d31b §1.3）
DECODE_MS = 2.03


class FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = float(start)

    def __call__(self) -> float:
        return self.now

    def advance_ms(self, ms: float) -> None:
        self.now += float(ms) / 1000.0


class FakeWorker:
    """确定性预取 worker：请求在 ``ready_at`` 时刻之前交付不到。

    ``stall(ms)`` 模拟"GUI 线程独占 GIL 的那一拍"——期内发起的解码要等它过去
    才开始算解码时间（实机形态：13ms 尖峰里 worker 拿不到 GIL）。
    """

    def __init__(self, clip: FrameSeqClip, clock: FakeClock) -> None:
        self.clip = clip
        self.clock = clock
        self.queue: list[list] = []      # [ready_ms, idx]
        self.stall_until_ms = 0.0
        self.requests: list[int] = []

    def stall(self, ms: float) -> None:
        now_ms = self.clock() * 1000.0
        self.stall_until_ms = max(self.stall_until_ms, now_ms + float(ms))

    def request(self, idx: int) -> None:
        # 与产品 _request 的去重口径一致（实体积的记账在真 _request 里，
        # 这里替换掉它，所以要自己判一次，否则测的就不是"窗口"语义）
        if (idx < 0 or idx >= len(self.clip._frames)
                or idx in self.clip._pending or idx in self.clip._inflight):
            return
        self.clip._inflight.add(idx)
        self.requests.append(idx)
        start_ms = max(self.clock() * 1000.0, self.stall_until_ms)
        self.queue.append([start_ms + DECODE_MS, idx])

    def deliver_ready(self) -> None:
        now_ms = self.clock() * 1000.0
        rest = []
        for ready_ms, idx in self.queue:
            if ready_ms <= now_ms:
                self.clip._on_loaded(idx, QImage(4, 4, QImage.Format.Format_ARGB32))
            else:
                rest.append([ready_ms, idx])
        self.queue = rest


def _play(tmp_path, monkeypatch, *, lookahead: int, ticks: int = 40,
          stall_every: int = 4, stall_ms: float = 60.0) -> tuple[int, int]:
    """跑一段确定性播放，返回 ``(到期帧未就绪次数, 预取驻留帧数峰值)``。"""
    d = tmp_path / f"clip{lookahead}"
    _make_frames(d, count=ticks + 8)
    clip = FrameSeqClip(d)
    clock = FakeClock()
    monkeypatch.setattr(frameseq_clip, "_now", clock)
    monkeypatch.setattr(frameseq_clip, "PREFETCH_LOOKAHEAD", lookahead)
    worker = FakeWorker(clip, clock)
    monkeypatch.setattr(clip, "_request", worker.request)
    monkeypatch.setattr(perf_stats, "ENABLED", True)
    perf_stats.reset()
    peak = 0
    try:
        assert clip.start() is True
        for i in range(ticks):
            clock.advance_ms(TICK_MS)       # 帧表定时器到点（41.7ms 一拍）
            if stall_every and i and i % stall_every == 0:
                # 这一拍 GUI 独占线程：worker 拿不到 GIL，在途解码整体后移。
                # 实机形态是连续 2–3 个重拍叠加（单拍 13ms 还吃不掉 39ms 余量），
                # 所以取一个"比一拍更长的阻塞"来代表同一类事件。
                worker.stall(stall_ms)
            worker.deliver_ready()
            clip._advance()
            peak = max(peak, len(clip._pending) + len(clip._inflight))
        return perf_stats.frame_due_missing, peak
    finally:
        clip.close()
        perf_stats.disable()
        perf_stats.reset()


def test_lookahead_window_is_deeper_than_one():
    """默认前瞻必须 > 1（1 = 接线前的链式单帧预取，就是被尖峰饿死的那一版）。"""
    assert frameseq_clip.PREFETCH_LOOKAHEAD >= 2
    assert frameseq_clip.PREFETCH_LOOKAHEAD == frameseq_clip._lookahead_from_env(3)


def test_start_fills_the_lookahead_window(tmp_path, monkeypatch):
    """起播一次铺满窗口：请求流水是 0..LOOKAHEAD-1，而不是只有一个 0。"""
    d = tmp_path / "clip"
    _make_frames(d, count=12)
    clip = FrameSeqClip(d)
    sent: list[int] = []

    def fake_request(idx: int) -> None:
        if (idx < 0 or idx >= len(clip._frames)
                or idx in clip._pending or idx in clip._inflight):
            return
        clip._inflight.add(idx)
        sent.append(idx)

    monkeypatch.setattr(clip, "_request", fake_request)
    try:
        assert clip.start() is True
        assert sent == list(range(frameseq_clip.PREFETCH_LOOKAHEAD))
    finally:
        clip.close()


def test_lookahead_absorbs_a_late_delivery_spike(tmp_path, monkeypatch):
    """同一条尖峰调度：前瞻 1 缺帧（红），前瞻 3 不缺帧（绿）。

    这是「一次 13ms 尖峰把帧饿死」的最小复现：worker 每拍正常赶得上（2.03ms
    ≪ 41.7ms），只有被尖峰占住的那一拍交付推迟；前瞻 1 时被推迟的就是**下一
    个要上屏的帧**，前瞻 3 时被推迟的是还有两拍余量的帧。
    """
    missing_one, _ = _play(tmp_path, monkeypatch, lookahead=1)
    missing_three, _ = _play(tmp_path, monkeypatch, lookahead=3)
    assert missing_one > 0, "前瞻 1 必须复现缺帧（否则本用例没测到问题）"
    assert missing_three == 0, f"前瞻 3 应当吸收同一条尖峰，实测缺帧 {missing_three}"


def test_prefetch_residency_is_bounded_by_lookahead(tmp_path, monkeypatch):
    """内存上界：在途 + 已到货帧数 ≤ 前瞻深度（每帧 0.879 MiB，故上界可算）。"""
    for lookahead in (1, 3):
        _missing, peak = _play(tmp_path, monkeypatch, lookahead=lookahead)
        assert peak <= lookahead, (lookahead, peak)


def test_window_step_follows_decode_throttle_divisor(tmp_path, monkeypatch):
    """省电档（除数 2）：窗口按 2 步铺开，只请求偶数帧（与旧链式口径一致）。"""
    d = tmp_path / "clip"
    _make_frames(d, count=12)
    clip = FrameSeqClip(d)
    sent: list[int] = []

    def fake_request(idx: int) -> None:
        if (idx < 0 or idx >= len(clip._frames)
                or idx in clip._pending or idx in clip._inflight):
            return
        clip._inflight.add(idx)
        sent.append(idx)

    monkeypatch.setattr(clip, "_request", fake_request)
    try:
        clip.set_decode_throttle(2)
        assert clip.start() is True
        assert sent == [i * 2 for i in range(frameseq_clip.PREFETCH_LOOKAHEAD)]
    finally:
        clip.close()


# --------------------------------------------------------------------- 等价性
class _FakePoint:
    def __init__(self, x: float = 0.0, y: float = 0.0) -> None:
        self._x, self._y = float(x), float(y)

    def x(self) -> float:
        return self._x

    def y(self) -> float:
        return self._y


class _FakeRect:
    def __init__(self, w: int = 40, h: int = 40) -> None:
        self._w, self._h = w, h

    def x(self) -> float:
        return 0.0

    def y(self) -> float:
        return 0.0

    def width(self) -> float:
        return float(self._w)

    def height(self) -> float:
        return float(self._h)


class _FakeSprite:
    """碰撞世界/抛掷物理消费的鸭子类型 sprite（与 tests/test_sprite_collision.py 同口径）。"""

    def __init__(self, x: float, y: float, w: int = 40, h: int = 40,
                 collision_id: str = "") -> None:
        # 稳定成员 id：缺省会退回 f"sprite-{id(obj)}"，那样两次回放的求解器
        # 内部排序键不同，数值上会有末位差异（等价性验证必须钉住它）。
        self.collision_id = collision_id
        self.pos = _FakePoint(x, y)
        self.velocity = _FakePoint()
        self.interaction_state = "normal"
        self.dragging = False
        self.scale = 1.0
        self.visible = True
        self.collision_enabled = True
        self._w, self._h = w, h

    def set_pos(self, point) -> None:
        self.pos = point

    def set_velocity(self, point) -> None:
        self.velocity = point

    def rect(self):
        return _FakeRect(self._w, self._h)

    def body_rect(self):
        return _FakeRect(self._w, self._h)


class _ScriptedBehavior:
    """确定性"行为层"替身：按 tick 号从固定种子推速度（不依赖素材/计时器）。"""

    def __init__(self, seed: int = 1234) -> None:
        import random

        self.rng = random.Random(seed)

    def tick(self, sprites, dt: float) -> None:
        for sprite in sprites:
            if sprite.interaction_state != "normal":
                continue
            sprite.set_velocity(_FakePoint(self.rng.uniform(-900, 900),
                                           self.rng.uniform(-900, 900)))


def _replay_motion(lookahead: int, monkeypatch, ticks: int = 300):
    """跑一段确定的 8 sprite 碰撞+抛掷回放，返回逐拍位姿与碰撞事件序列。"""
    from PySide6.QtCore import QRect

    from pet.screen_host.host import ScreenHost
    from pet.sprite_collision import SpriteCollisionWorld
    from pet.sprite_physics import ThrowPhysicsController

    monkeypatch.setattr(frameseq_clip, "PREFETCH_LOOKAHEAD", lookahead)

    class _Overlay:
        def __init__(self, sprites):
            self.sprites = sprites
            self.host = None
            self.behavior = None

    class _Screen:
        def name(self):
            return "fake-screen"

    sprites = [_FakeSprite(60.0 + 70.0 * i, 120.0 + 25.0 * i,
                           collision_id=f"pet{i}") for i in range(8)]
    overlay = _Overlay(sprites)
    host = ScreenHost(_Screen(), overlay, QRect(0, 0, 1200, 800))
    host.behavior = _ScriptedBehavior()
    # 注入确定性钟：碰撞世界的纯位置分离去抖是**墙钟**口径（0.24s），真钟会让
    # 两次回放的抑制判定不同——等价性验证必须把钟也钉住（不 sleep 赌时序）。
    fake_now = [1000.0]
    host.collision = SpriteCollisionWorld(clock=lambda: fake_now[0])
    host.physics = ThrowPhysicsController(QRect(0, 0, 1200, 800))
    events: list = []
    host.collision.add_collision_listener(
        lambda ev: events.append((ev.tick, ev.pair, round(ev.j, 3))))
    frames = []
    for _ in range(ticks):
        fake_now[0] += 1.0 / 60.0
        host.tick(1.0 / 60.0)
        frames.append(tuple(
            (round(s.pos.x(), 6), round(s.pos.y(), 6),
             round(s.velocity.x(), 6), round(s.velocity.y(), 6),
             s.interaction_state)
            for s in sprites))
    return frames, events


def test_motion_and_collision_sequence_is_identical_across_lookahead_depths(
        tmp_path, monkeypatch):
    """等价性：同组输入下，前瞻 1 与前瞻 3 的位姿/碰撞事件序列逐位一致。

    前瞻只改**帧表预取**（``FrameSeqClip`` 的在途帧数），不进入碰撞
    （``pet/collision.py``/``pet/sprite_collision.py``）与运动（``sprite_physics``）
    的任何调用点；本用例把这个结论钉成可执行断言：8 sprite 在同一个宿主里跑
    300 拍确定性回放，两种前瞻深度下每只宠的位置/速度/交互态与全部碰撞事件
    （帧号/配对/冲量）必须逐位相同。
    """
    monkeypatch.setenv("PET_FRAMESEQ_LOOKAHEAD", "1")
    frames_one, events_one = _replay_motion(1, monkeypatch)
    frames_three, events_three = _replay_motion(3, monkeypatch)
    assert frames_three == frames_one
    assert events_three == events_one
    # 回放本身必须有信息量：8 只宠互相撞过（否则"一致"没有意义）
    assert events_one, "回放没有产生任何碰撞事件，等价性断言空转"


# ------------------------------------------- 起播首拍：缺帧的真正来源（D3.1d §2.4）
def test_start_from_carried_frame_zero_prefetches_the_next_frame(
        tmp_path, monkeypatch):
    """预热/上一圈留下的帧 0 直接上屏时，**同一次调用里**必须把下一窗取出来。

    回归背景（实机探针 ``d31d-miss-probe``，8 宠 75s，18 064 拍）：46 次
    「到期帧未就绪」**全部**落在"起播后 42ms、`_cur=0`、`_pending=0`、
    `_inflight=0`"——即起播那一拍根本没有在途请求，第一个 playback tick
    （41.7ms 后）才在等待分支里发请求，那一拍必然白等。缺的就是本函数
    第一分支里的那一次 ``_prefetch_window``。
    """
    d = tmp_path / "clip"
    _make_frames(d, count=12)
    clip = FrameSeqClip(d)
    clip._pending[0] = QImage(4, 4, QImage.Format.Format_ARGB32)  # 起播前就有帧 0
    sent: list[int] = []

    def fake_request(idx: int) -> None:
        if (idx < 0 or idx >= len(clip._frames)
                or idx in clip._pending or idx in clip._inflight):
            return
        clip._inflight.add(idx)
        sent.append(idx)

    monkeypatch.setattr(clip, "_request", fake_request)
    try:
        assert clip.start() is True
        assert sent == [i + 1 for i in range(frameseq_clip.PREFETCH_LOOKAHEAD)]
        assert 0 not in sent                      # 帧 0 已在手，绝不重复解码
    finally:
        clip.close()


def test_playback_from_carried_frame_zero_has_no_miss_on_first_tick(
        tmp_path, monkeypatch):
    """同一条尖峰调度下：起播即有帧 0 时，第一拍不再记「到期帧未就绪」。"""
    d = tmp_path / "clip"
    _make_frames(d, count=20)
    clip = FrameSeqClip(d)
    clock = FakeClock()
    monkeypatch.setattr(frameseq_clip, "_now", clock)
    monkeypatch.setattr(frameseq_clip, "PREFETCH_LOOKAHEAD", 3)
    worker = FakeWorker(clip, clock)
    monkeypatch.setattr(clip, "_request", worker.request)
    monkeypatch.setattr(perf_stats, "ENABLED", True)
    perf_stats.reset()
    clip._pending[0] = QImage(4, 4, QImage.Format.Format_ARGB32)
    try:
        assert clip.start() is True
        for _ in range(6):
            clock.advance_ms(TICK_MS)
            worker.deliver_ready()
            clip._advance()
        assert perf_stats.frame_due_missing == 0
    finally:
        clip.close()
        perf_stats.disable()
        perf_stats.reset()
