# -*- coding: utf-8 -*-
"""C3C-FIX：探头世界只在**过渡期**请求满速仿真（Astra P1 的修复回归，offscreen）。

背景：C3C 曾把 ``sprite.probe_active`` 加进 ``TickDriver._sprite_in_motion``，
想让探头 tween 保持满速。但 ``probe_active`` = ``_probe_exposure < 1.0`` 是
**稳态会话标志**，不是"正在动"：

- ``PEEKING`` 稳态按设计"不推进、不需要 timer"，可以长期保持；
- 隐藏时 ``probe.pause()`` 只冻结 tick，**不清曝光**，所以 ``probe_active`` 仍为真。

结果档位被永久钉在 T0，连真正隐藏都降不到 T3。修复方向：撤销那个判据，改成
**探头世界在真正需要每拍推进时主动请求**（``PetSprite.note_tick_activity()``），
PEEKING 稳态与 pause 期间不请求。

本文件钉住四态：
- ENTERING / STRAIGHTENING / RETURNING / STRAIGHTENED → 每拍请求（T0）；
- PEEKING → 不请求（落到 T1，姿态不变）；
- 隐藏（pause）→ 不请求（活动尾巴过后正常降 T3）；
- resume 后仍在过渡 → 下一拍恢复请求。

纪律：全注入 FakeClock + 同步 tick，禁固定 sleep；计数挂在**真实**方法上
（包一层记录后转调原方法），不伪造 ``_kinetic_cb``。
"""
from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QObject, QPointF, QRect, Qt, Signal
from PySide6.QtGui import QImage
from PySide6.QtWidgets import QApplication

from pet.pet_sprite import PetSprite
from pet.sprite_edge_probe import (
    EDGE_ENTER_MS,
    EDGE_IDLE_SECONDS,
    EDGE_REST_SECONDS,
    EDGE_RETURN_MS,
    EDGE_STRAIGHTEN_MS,
    ENTERING,
    OFF,
    PEEKING,
    RETURNING,
    STRAIGHTENED,
    STRAIGHTENING,
    SpriteEdgeProbeWorld,
)

app = QApplication.instance() or QApplication([])

BOUNDS = QRect(0, 0, 1280, 720)


# ---------------------------------------------------------------- 测试替身
class FakeConfig:
    def __init__(self, **values):
        self.values = dict(values)

    def get(self, key, default=None):
        return self.values.get(key, default)


class FakeClock:
    def __init__(self, start=1000.0):
        self.now = float(start)

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += float(seconds)
        return self.now


class _Clip(QObject):
    frameChanged = Signal(int)

    def __init__(self):
        super().__init__()
        self.image = QImage(640, 360, QImage.Format.Format_ARGB32)
        self.image.fill(Qt.GlobalColor.transparent)

    def currentFrameNumber(self):
        return 0

    def currentImage(self):
        return self.image

    def frameCount(self):
        return 1

    def start(self):
        return True

    def stop(self):
        pass

    def jumpToFrame(self, _index):
        """ClipProtocol 核心成员：替身不做真实跳帧，接受即成功。"""
        return True

    def set_playback_speed(self, speed):
        """ClipProtocol 核心成员：记下倍率，替身不改变帧交付节拍。"""
        self.playback_speed = float(speed)


class _Library:
    no_mirror: set[str] = set()
    character_id = "fix_char"

    def __init__(self):
        self._clip = _Clip()

    def movie(self, _name, **_kw):
        return self._clip


class ActivityCounter:
    """把 ``sprite.note_tick_activity`` 包一层记录后转调**原方法**。

    这样既证明「世界确实调了这个公开方法」，也不会绕过方法体（方法自身转
    ``_kinetic_cb`` 的那一段仍被执行，见 ``test_note_tick_activity_forwards_to_kinetic_cb``）。
    """

    def __init__(self, sprite):
        self.calls = 0
        self._original = sprite.note_tick_activity

        def _wrapped():
            self.calls += 1
            self._original()

        sprite.note_tick_activity = _wrapped

    def reset(self):
        self.calls = 0


def _sprite(pos=(0.0, 300.0)):
    sprite = PetSprite(_Library(), pos=QPointF(*pos), scale=0.5)
    sprite.set_bounds(QRect(BOUNDS))
    sprite.bind_clip("idle1")
    return sprite


def _world(clock):
    return SpriteEdgeProbeWorld(
        FakeConfig(edge_probe_enabled=True), BOUNDS, clock=clock)


def _tick(world, clock, sprite, seconds, *, step=1 / 60):
    remaining = float(seconds)
    while remaining > 1e-9:
        dt = min(step, remaining)
        clock.advance(dt)
        world.tick([sprite], dt)
        sprite.advance(dt)
        remaining -= dt


def _drive_to_peeking(world, clock, sprite, *, limit=900):
    for _ in range(limit):
        _tick(world, clock, sprite, 0.02, step=0.02)
        if world.mode_of(sprite) == PEEKING:
            return
    raise AssertionError(f"未能推进到 PEEKING：{world.mode_of(sprite)}")


# ------------------------------------------------- 1. 方法本身（合同 §3.4）
def test_note_tick_activity_forwards_to_kinetic_cb():
    """挂 ``_kinetic_cb`` 时调用一次；无回调时 no-op；不动 pos/rect/帧/脏区。"""
    sprite = _sprite()
    seen: list[int] = []
    sprite._kinetic_cb = lambda: seen.append(1)

    pos_before = QPointF(sprite.pos)
    rect_before = QRect(sprite.rect())
    frame_before = sprite._frame_sig
    dirty_before = sprite._frame_dirty

    sprite.note_tick_activity()
    assert seen == [1], f"必须恰好转给 _kinetic_cb 一次，实际 {len(seen)} 次"

    assert sprite.pos == pos_before, "note_tick_activity 不得位移"
    assert sprite.rect() == rect_before, "note_tick_activity 不得改绘制矩形"
    assert sprite._frame_sig == frame_before, "不得碰帧签名"
    assert sprite._frame_dirty is dirty_before, "不得置脏"

    sprite._kinetic_cb = None
    sprite.note_tick_activity()          # 无回调：no-op，不抛
    assert seen == [1]


def test_note_tick_activity_does_not_report_dirty():
    """经真实 overlay 挂接时：只升档，不产生任何重绘请求。"""
    from pet.overlay_window import OverlayWindow

    class _RecordingOverlay(OverlayWindow):
        def __init__(self):
            super().__init__()
            self.updates = 0

        def update(self, *_a):
            self.updates += 1

    overlay = _RecordingOverlay()
    sprite = _sprite()
    overlay.add_sprite(sprite)
    overlay.updates = 0

    sprite.note_tick_activity()

    assert overlay.updates == 0, "活动请求不得触发重绘"


def test_note_tick_activity_drives_real_driver_to_t0():
    """端到端链路：note_tick_activity → _kinetic_cb → overlay._note_kinetic → 档位 T0。

    这条把「探头世界请求活动」与「档位回到满速」接起来：真实
    ``OverlayWindow`` + 真实 ``TickDriver``，只有 ``add_sprite`` 挂的那条
    ``_kinetic_cb`` 在中间。
    """
    from pet.overlay_window import OverlayWindow
    from pet.tick_driver import TickDriver
    from pet.tick_governor import ACTIVE_HOLD_MS, DOWNGRADE_HOLD_MS
    from pet.tick_governor import TIER_ACTIVE, TIER_IDLE_ANIM

    from tests.test_tick_driver import FakeScreen

    clock = FakeClock()
    screen = FakeScreen(60.0)
    driver = TickDriver(clock=clock)
    overlay = OverlayWindow(driver=driver)
    sprite = _sprite(pos=(400.0, 300.0))
    try:
        overlay.add_sprite(sprite)
        driver.attach(overlay)
        overlay.show()

        # 走真实降档路径落到 T1（动画在播、无运动、越过滞回）
        for _ in range(2):
            driver.note_frame()
            driver._sync_tier()
            clock.advance(ACTIVE_HOLD_MS / 1000.0 + 0.1
                          if _ == 0 else DOWNGRADE_HOLD_MS / 1000.0 + 0.1)
        driver.note_frame()
        driver._sync_tier()
        assert driver.applied_tier == TIER_IDLE_ANIM, "前置：先落到 T1"

        sprite.note_tick_activity()          # 探头过渡期的逐拍请求

        assert driver.applied_tier == TIER_ACTIVE, (
            f"活动请求必须立即升到 T0，实际 T{driver.applied_tier}")
        assert driver.timer.interval() == TickDriver.tick_interval_ms(
            screen.refreshRate())
    finally:
        driver.stop()
        overlay.close()


# --------------------------------------------- 2. 过渡期每拍请求（合同 §3.3）
def test_entering_requests_activity_every_tick():
    """ENTERING 过渡期每一拍都请求活动（T0）。"""
    clock = FakeClock()
    world = _world(clock)
    sprite = _sprite()
    counter = ActivityCounter(sprite)

    # 贴左缘静止到"进入"那一刻
    _tick(world, clock, sprite, EDGE_REST_SECONDS + 0.05)
    assert world.mode_of(sprite) == ENTERING, f"前置：应在 ENTERING，实际 {world.mode_of(sprite)}"
    assert counter.calls >= 1, "进入过渡开始就必须请求活动"

    counter.reset()
    _tick(world, clock, sprite, EDGE_ENTER_MS / 1000.0 * 0.5)
    assert counter.calls >= 3, (
        f"ENTERING 期间每拍都要请求活动，实际 {counter.calls} 次")


def test_straightening_and_returning_request_activity():
    """STRAIGHTENING（点击拉直）与 RETURNING（倒计时到点退回）期间每拍请求。"""
    clock = FakeClock()
    world = _world(clock)
    sprite = _sprite()
    counter = ActivityCounter(sprite)
    _drive_to_peeking(world, clock, sprite, )

    assert world.on_sprite_clicked(sprite) is True
    assert world.mode_of(sprite) == STRAIGHTENING
    counter.reset()
    _tick(world, clock, sprite, EDGE_STRAIGHTEN_MS / 1000.0 * 0.5)
    assert counter.calls >= 3, (
        f"STRAIGHTENING 期间每拍都要请求活动，实际 {counter.calls} 次")

    # 推到 STRAIGHTENED，再等倒计时走完 → RETURNING
    _tick(world, clock, sprite, EDGE_STRAIGHTEN_MS / 1000.0)
    assert world.mode_of(sprite) == STRAIGHTENED
    _tick(world, clock, sprite, EDGE_IDLE_SECONDS + 0.05)
    assert world.mode_of(sprite) == RETURNING, (
        f"前置：倒计时到点应进 RETURNING，实际 {world.mode_of(sprite)}")

    counter.reset()
    _tick(world, clock, sprite, EDGE_RETURN_MS / 1000.0 * 0.5)
    assert counter.calls >= 3, (
        f"RETURNING 期间每拍都要请求活动，实际 {counter.calls} 次")


def test_straightened_countdown_requests_activity():
    """STRAIGHTENED 拉直倒计时期同样每拍请求（倒计时靠 tick 推进）。"""
    clock = FakeClock()
    world = _world(clock)
    sprite = _sprite()
    _drive_to_peeking(world, clock, sprite)
    assert world.on_sprite_clicked(sprite) is True
    _tick(world, clock, sprite, EDGE_STRAIGHTEN_MS / 1000.0)
    assert world.mode_of(sprite) == STRAIGHTENED

    counter = ActivityCounter(sprite)
    _tick(world, clock, sprite, 0.2)
    assert world.mode_of(sprite) == STRAIGHTENED, "前提：倒计时还没走完"
    assert counter.calls >= 3, (
        f"STRAIGHTENED 倒计时期间每拍都要请求活动，实际 {counter.calls} 次")


# ------------------------------------------- 3. PEEKING 稳态不请求（合同 §3.3）
def test_peeking_steady_state_never_requests_activity():
    """PEEKING 稳态：不推进、不需要 timer → 不得请求活动（落 T1）。"""
    clock = FakeClock()
    world = _world(clock)
    sprite = _sprite()
    _drive_to_peeking(world, clock, sprite)

    counter = ActivityCounter(sprite)
    _tick(world, clock, sprite, 1.0)

    assert world.mode_of(sprite) == PEEKING
    assert counter.calls == 0, (
        f"PEEKING 稳态不得请求活动（否则永久 T0），实际 {counter.calls} 次")


def test_cancelled_session_requests_nothing():
    """取消会话（拖拽/碰撞/抛掷）后不再请求活动。

    取消后 sprite 若仍静止贴边，探头会按设计重新累计静止时长再入场（那是新会话，
    不是残留请求），所以这里把它挪到屏幕中央，让"取消后无请求"这件事可判定。
    """
    clock = FakeClock()
    world = _world(clock)
    sprite = _sprite()
    _drive_to_peeking(world, clock, sprite)
    world.cancel(sprite, "test_cancel")
    sprite.set_pos(QPointF(BOUNDS.width() / 2, 300.0))   # 离开边缘：不会被重新入场
    assert world.mode_of(sprite) == OFF

    counter = ActivityCounter(sprite)
    _tick(world, clock, sprite, 0.5)
    assert counter.calls == 0, f"取消后不得请求活动，实际 {counter.calls} 次"


# --------------------------------------------- 4. 隐藏冻结 / 恢复（合同 §3.5）
def test_pause_stops_activity_requests():
    """隐藏（pause）：过渡期也不再请求活动（冻结），从而能正常降 T3。"""
    clock = FakeClock()
    world = _world(clock)
    sprite = _sprite()
    # 进到 ENTERING 中途（仍在过渡）
    _tick(world, clock, sprite, EDGE_REST_SECONDS + 0.05)
    assert world.mode_of(sprite) == ENTERING

    counter = ActivityCounter(sprite)
    world.pause()
    _tick(world, clock, sprite, 0.5)

    assert counter.calls == 0, (
        f"隐藏期间不得请求活动（否则永不降 T3），实际 {counter.calls} 次")


def test_resume_in_transition_requests_again():
    """resume 后若仍在过渡，下一拍恢复请求。"""
    clock = FakeClock()
    world = _world(clock)
    sprite = _sprite()
    _tick(world, clock, sprite, EDGE_REST_SECONDS + 0.05)
    assert world.mode_of(sprite) == ENTERING

    world.pause()
    _tick(world, clock, sprite, 0.5)          # 冻结期：进度不推进
    counter = ActivityCounter(sprite)
    assert counter.calls == 0

    world.resume()
    _tick(world, clock, sprite, 0.05)

    assert world.mode_of(sprite) == ENTERING, (
        f"前提：恢复后仍在过渡期，实际 {world.mode_of(sprite)}")
    assert counter.calls >= 1, "恢复后仍在过渡必须继续请求活动"
