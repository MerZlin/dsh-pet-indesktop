# -*- coding: utf-8 -*-
"""C3C：T1（空转但动画在播）固定 42ms + CoarseTimer，不再 AC 满速空转。

背景（C3C 合同 §1）：T1 里 30 秒 tick 1873 次 ≈ 62.4 次/秒，而素材只有 24fps、
30 秒真实动画帧 723——**动画帧是 clip 自己的 QTimer 经 ``frameChanged`` 直驱上屏
的，完全不依赖 tick**（V-4 契约）。tick 在 T1 里只跑仿真拍。原设计 T1 就是
``42ms≈24fps, CoarseTimer``；后续"AC 供电时提到满速（≤16ms, PreciseTimer）"是
补丁而非 T1 的语义，正是空调动画档空转的来源。

契约（本文件逐条钉住，对应合同 §4 的 7 条）：

1. **核心反例**：AC 供电且 T1 时 ``timer.interval() == 42`` 且
   ``timerType == CoarseTimer``（改前是 ≤16ms + Precise，必红）；
2. 电池 T1 仍是 42ms + Coarse（旧行为不变）；
3. T0 仍是满速 Precise（``tick_interval_ms(170) == 6`` 口径不变）；
4. T2/T3 仍是 250/1000ms + Coarse；
5. **探头活动 = T0**：``sprite.probe_active`` 为真时 ``_sync_tier()`` 必须给出 T0
   （边缘探头依赖每拍 ``set_probe_pose`` 做 tween）；无探头的 sprite 仍落 T1；
6. AC↔电池切换不再改变 T1 间隔，也不产生警告/错误日志；
7. 帧直驱不依赖 tick：一次 ``frameChanged`` 不跑任何 tick 也产生一次脏上报。

纪律（AGENTS.md 时序测试）：全部同步直调 ``_sync_tier()`` / ``_apply_tier()``，
不启动真实 QTimer、不 sleep；电源读数在 ``_power_probe`` 边界打桩；降档滞回靠
注入假钟推进，不赌真实时间。
"""
from __future__ import annotations

import logging
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QObject, QPointF, Qt, Signal
from PySide6.QtGui import QImage
from PySide6.QtWidgets import QApplication

from pet.pet_sprite import PetSprite
from pet.tick_driver import TickDriver
from pet.tick_governor import (
    ACTIVE_HOLD_MS,
    DOWNGRADE_HOLD_MS,
    POWER_CACHE_TTL_S,
    TIER_ACTIVE,
    TIER_IDLE_ANIM,
    TIER_IDLE_STILL,
    TIER_INTERVAL_MS,
    TIER_OCCLUDED,
)
from tests.test_tick_driver import FakeClock, FakeOverlay, FakeScreen, FakeSprite

app = QApplication.instance() or QApplication([])

T1_INTERVAL = 42


class ProbeSprite(FakeSprite):
    """带 ``probe_active`` / ``visible`` 的假 sprite（C3C-FIX：探头稳态标志）。

    ``probe_active`` = ``_probe_exposure < 1.0``，是**稳态会话标志**（PEEKING 可以
    长期保持、隐藏 pause 也不清），不是"正在动"。C3C 曾把它当活动判据 → 永久 T0，
    隐藏也不降 T3（Astra P1）。本文件因此钉住：它**不得**影响档位。
    """

    def __init__(self, pos=(10, 10), *, probe_active=False, visible=True):
        super().__init__(pos)
        self.probe_active = bool(probe_active)
        self.visible = bool(visible)


def _driver(monkeypatch, sprites=None, rr: float = 170.0, *, ac: bool = True):
    """170Hz 屏 + 静止可见 sprite 的驱动器；``ac`` 打桩电源状态。"""
    from PySide6.QtGui import QGuiApplication

    screen = FakeScreen(rr)
    monkeypatch.setattr(QGuiApplication, "screens", staticmethod(lambda: [screen]))
    clock = FakeClock()
    driver = TickDriver(clock=clock)
    driver.attach(FakeOverlay(list(sprites or [FakeSprite()]), screen=screen))
    driver._governor._power_probe = lambda: bool(ac)
    return driver, clock


def _settle_to_t1(driver, clock) -> None:
    """走真实降档路径进 T1：动画在播 + 无运动 + 越过降档滞回。

    ``animating`` 用的是 ``time.monotonic()``（不是注入的假钟），所以每一步都要
    重新 ``note_frame()`` 保证"动画在播"仍然成立；``recent_kinetic`` 用假钟，
    推进过 ``ACTIVE_HOLD_MS`` 后失效。
    """
    driver.note_frame()
    driver._sync_tier()
    clock.advance(ACTIVE_HOLD_MS / 1000.0 + 0.1)
    driver.note_frame()
    driver._sync_tier()
    clock.advance(DOWNGRADE_HOLD_MS / 1000.0 + 0.1)
    driver.note_frame()
    driver._sync_tier()


def _settle_to_idle_still(driver, clock) -> None:
    """走真实降档路径落到"什么都没在发生"的档（隐藏 → T3）。

    不调 ``note_frame()``：``animating`` 必须为假，否则只会降到 T2。
    """
    driver._last_frame_notify = None
    driver._governor.notify_kinetic()
    clock.advance(ACTIVE_HOLD_MS / 1000.0 + 0.1)
    driver._sync_tier()                       # 静默计时开始
    clock.advance(DOWNGRADE_HOLD_MS / 1000.0 + 0.1)
    driver._sync_tier()                       # 越过滞回 → 目标档生效


# ------------------------------------------------------- 1. 核心反例（AC + T1）
def test_ac_t1_uses_42ms_coarse_timer(monkeypatch):
    """AC 供电时的 T1 必须按 42ms + CoarseTimer 跑（不再提成满速）。"""
    driver, clock = _driver(monkeypatch, ac=True)
    _settle_to_t1(driver, clock)

    assert driver.applied_tier == TIER_IDLE_ANIM, "前提：确实进了 T1"
    assert driver.timer.interval() == T1_INTERVAL, (
        "AC 下的 T1 间隔必须是 42ms，"
        f"实际 {driver.timer.interval()}ms（满速口径是 {TickDriver.tick_interval_ms(170.0)}ms）")
    assert driver.timer.timerType() == Qt.TimerType.CoarseTimer, (
        f"T1 必须用 CoarseTimer，实际 {driver.timer.timerType()}")


def test_ac_t1_full_speed_flag_is_false(monkeypatch):
    """``_full_speed(T1)`` 与电源无关，恒为 False（T0 恒 True）。"""
    driver, _clock = _driver(monkeypatch, ac=True)
    assert driver._full_speed(TIER_ACTIVE) is True
    assert driver._full_speed(TIER_IDLE_ANIM) is False
    assert driver._full_speed(TIER_IDLE_STILL) is False
    assert driver._full_speed(TIER_OCCLUDED) is False


# ------------------------------------------------------------ 2. 电池 T1 不变
def test_battery_t1_keeps_42ms_coarse(monkeypatch):
    """电池下 T1 仍是 42ms + CoarseTimer（旧行为不变）。"""
    driver, clock = _driver(monkeypatch, ac=False)
    _settle_to_t1(driver, clock)

    assert driver.applied_tier == TIER_IDLE_ANIM
    assert driver.timer.interval() == TIER_INTERVAL_MS[TIER_IDLE_ANIM] == T1_INTERVAL
    assert driver.timer.timerType() == Qt.TimerType.CoarseTimer


def test_ac_and_battery_t1_intervals_are_identical(monkeypatch):
    """AC 与电池下 T1 的间隔/定时器类型逐位相同（电源不再是变量）。"""
    results = {}
    for ac in (True, False):
        driver, clock = _driver(monkeypatch, ac=ac)
        _settle_to_t1(driver, clock)
        results[ac] = (driver.applied_tier, driver.timer.interval(),
                       driver.timer.timerType())

    assert results[True] == results[False], (
        f"AC 与电池的 T1 必须一致，实际 AC={results[True]} 电池={results[False]}")


# ------------------------------------------------------------------ 3. T0 不变
def test_t0_stays_full_speed_precise(monkeypatch):
    """T0 仍是"按刷新率 + PreciseTimer"（V-6 公式不变）。"""
    driver, _clock = _driver(monkeypatch, ac=False)

    driver._apply_tier(TIER_ACTIVE)

    assert TickDriver.tick_interval_ms(170.0) == 6, "V-6 口径：170Hz→6ms"
    assert driver.timer.interval() == 6
    assert driver.timer.timerType() == Qt.TimerType.PreciseTimer


def test_t0_not_downgraded_by_power_state(monkeypatch):
    """T0 与电源无关（电池下仍是 T0 + PreciseTimer）。

    R3 起 T0 的**间隔**按来源分两档（用户交互=刷新率、自驱运动=16ms）。本用例
    场景里没有任何用户输入，所以 ``_sync_tier`` 重排到自驱口径 16ms——这是设计
    行为；"不被电源状态降档"的口径仍是 T0 + PreciseTimer（见断言）。
    """
    driver, _clock = _driver(monkeypatch, ac=False)
    driver._apply_tier(TIER_ACTIVE)
    assert driver.timer.interval() == TickDriver.tick_interval_ms(170.0)

    driver._governor._power_probe = lambda: True
    driver._sync_tier()

    assert driver.applied_tier == TIER_ACTIVE
    assert driver.timer.timerType() == Qt.TimerType.PreciseTimer
    assert driver.timer.interval() == driver.SELF_MOTION_TICK_MS


# --------------------------------------------------------------- 4. T2/T3 不变
def test_t2_t3_intervals_unchanged(monkeypatch):
    """T2 = 250ms、T3 = 1000ms，都是 CoarseTimer（降载档语义不变）。"""
    driver, _clock = _driver(monkeypatch, ac=True)

    driver._apply_tier(TIER_IDLE_STILL)
    assert driver.timer.interval() == TIER_INTERVAL_MS[TIER_IDLE_STILL] == 250
    assert driver.timer.timerType() == Qt.TimerType.CoarseTimer

    driver._apply_tier(TIER_OCCLUDED)
    assert driver.timer.interval() == TIER_INTERVAL_MS[TIER_OCCLUDED] == 1000
    assert driver.timer.timerType() == Qt.TimerType.CoarseTimer


def test_downgrade_hysteresis_unchanged(monkeypatch):
    """降档滞回不变：静默到期仍降到 T2（250ms）。"""
    driver, clock = _driver(monkeypatch, ac=False)
    driver._last_frame_notify = None
    driver._governor.notify_kinetic()

    clock.advance(ACTIVE_HOLD_MS / 1000.0 + 0.1)
    driver._sync_tier()
    clock.advance(DOWNGRADE_HOLD_MS / 1000.0 + 0.1)
    driver._sync_tier()

    assert driver.applied_tier == TIER_IDLE_STILL
    assert driver.timer.interval() == TIER_INTERVAL_MS[TIER_IDLE_STILL]


# ------------------------------------- 5. 探头稳态标志**不是**活动（C3C-FIX / Astra P1）
def test_sprite_in_motion_ignores_probe_active_flag():
    """P1 核心反例：``probe_active`` 是稳态会话标志，``_sprite_in_motion`` 必须无视它。

    ``probe_active`` = ``_probe_exposure < 1.0``：PEEKING 稳态可以长期保持（设计上
    "不推进、不需要 timer"），隐藏 ``probe.pause()`` 也不清曝光。把它当运动就会
    永久 T0、隐藏也不降 T3。真正的活动请求由探头世界在过渡期显式发出
    （``PetSprite.note_tick_activity``）。
    """
    sprite = ProbeSprite(probe_active=False)
    assert TickDriver._sprite_in_motion(sprite) is False

    sprite.probe_active = True
    assert TickDriver._sprite_in_motion(sprite) is False, (
        "probe_active 是稳态标志，不得算作运动")

    # 鸭子 sprite 没有 probe_active 字段 → 不得因此报错
    assert TickDriver._sprite_in_motion(FakeSprite()) is False


def test_probe_active_sprite_does_not_pin_t0(monkeypatch):
    """可见的 PEEKING 稳态（probe_active=True）必须能在 400ms 尾巴后降到 T1。"""
    sprite = ProbeSprite(probe_active=True)
    driver, clock = _driver(monkeypatch, [sprite], ac=True)

    _settle_to_t1(driver, clock)

    assert driver.applied_tier == TIER_IDLE_ANIM, (
        f"PEEKING 稳态不得钉住 T0，实际 T{driver.applied_tier}")
    assert driver.timer.interval() == T1_INTERVAL
    assert driver.timer.timerType() == Qt.TimerType.CoarseTimer


def test_hidden_probe_sprite_downgrades_to_t3(monkeypatch):
    """隐藏的探头 sprite（probe_active 仍为真，pause 不清曝光）必须降到 T3。"""
    sprite = ProbeSprite(probe_active=True, visible=False)
    driver, clock = _driver(monkeypatch, [sprite], ac=True)

    _settle_to_idle_still(driver, clock)

    assert driver.applied_tier == TIER_OCCLUDED, (
        f"隐藏后必须降到 T3，实际 T{driver.applied_tier}")
    assert driver.timer.interval() == TIER_INTERVAL_MS[TIER_OCCLUDED] == 1000


def test_probe_flag_toggle_does_not_move_tier(monkeypatch):
    """来回切 ``probe_active`` 不得改变档位（它不是活动信号）。"""
    sprite = ProbeSprite(probe_active=False)
    driver, clock = _driver(monkeypatch, [sprite], ac=True)
    _settle_to_t1(driver, clock)
    baseline = (driver.applied_tier, driver.timer.interval())

    for value in (True, False, True):
        sprite.probe_active = value
        driver.note_frame()
        driver._sync_tier()
        assert (driver.applied_tier, driver.timer.interval()) == baseline, (
            f"probe_active={value} 把档位从 {baseline} 改成了 "
            f"{(driver.applied_tier, driver.timer.interval())}")


# ------------------------------------------------- 6. 电源切换不改 T1 间隔
def test_power_flip_keeps_t1_interval(monkeypatch, caplog):
    """AC↔电池来回切：T1 间隔/类型始终 42ms + Coarse，且不产生 WARNING 以上日志。"""
    driver, clock = _driver(monkeypatch, ac=False)
    _settle_to_t1(driver, clock)
    assert (driver.timer.interval(), driver.timer.timerType()) == (
        T1_INTERVAL, Qt.TimerType.CoarseTimer)

    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="pet.tick_driver"):
        for ac in (True, False, True):
            driver._governor._power_probe = lambda v=ac: v
            clock.advance(POWER_CACHE_TTL_S + 0.1)   # 越过电源缓存 TTL
            driver.note_frame()
            driver._sync_tier()

            assert driver.applied_tier == TIER_IDLE_ANIM, "电源切换不得改变档位"
            assert driver.timer.interval() == T1_INTERVAL, (
                f"电源={ac} 时 T1 间隔被改成 {driver.timer.interval()}ms")
            assert driver.timer.timerType() == Qt.TimerType.CoarseTimer

    problems = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert problems == [], f"电源切换产生了警告/错误日志：{problems}"


def test_on_ac_power_api_still_available():
    """``TickGovernor.on_ac_power`` 公共 API 不删（仍有独立测试与未来用途）。"""
    from pet.tick_governor import TickGovernor

    governor = TickGovernor(clock=FakeClock(), power_probe=lambda: False)
    assert governor.on_ac_power() is False
    governor2 = TickGovernor(clock=FakeClock(), power_probe=lambda: True)
    assert governor2.on_ac_power() is True


# ------------------------------------------------ 7. 帧直驱不依赖 tick
class _FakeClip(QObject):
    frameChanged = Signal(int)

    def __init__(self):
        super().__init__()
        self.frame = 0
        self.image = QImage(640, 360, QImage.Format.Format_ARGB32)
        self.image.fill(Qt.GlobalColor.transparent)

    def currentFrameNumber(self):
        return self.frame

    def currentImage(self):
        return self.image

    def frameCount(self):
        return 1

    def start(self):
        return True

    def stop(self):
        pass

    def jumpToFrame(self, _index):
        return True

    def set_playback_speed(self, speed):
        """ClipProtocol 核心成员：记下倍率，替身不改变帧交付节拍。"""
        self.playback_speed = float(speed)


class _FakeLibrary:
    no_mirror: set[str] = set()

    def __init__(self, clip):
        self._clip = clip

    def movie(self, _name, **_kw):
        return self._clip


def test_frame_changed_repaints_without_any_tick():
    """帧到达直驱上屏：不跑任何 tick 也产生一次脏上报（T1 42ms 不影响帧率）。"""
    clip = _FakeClip()
    sprite = PetSprite(_FakeLibrary(clip), pos=QPointF(20, 20), scale=0.5)
    sprite.bind_clip("idle")
    sprite.advance(0.0)                      # 消费 bind 的首帧标记

    reports: list = []
    sprite._dirty_cb = lambda old, new: reports.append((old, new))

    clip.frame = 1
    clip.frameChanged.emit(1)

    assert len(reports) == 1, (
        f"帧到达必须直驱一次脏上报（不经 tick），实际 {len(reports)} 次")
    old, new = reports[0]
    assert old == new == sprite.paint_bounds()
