# -*- coding: utf-8 -*-
"""tick 节奏：**自驱运动**按仿真需要降速，**用户交互**才吃满显示刷新率。

## 背景（R3 真机实测，`evidence/45/r3-desktop-report.md` §6.8）

8 宠真机稳态 60 s：`tiers.jsonl` 里 **62% 的样本是 T0（6 ms）**，实测 tick 率
**166 次/秒**、合成 143 帧/秒，而素材只有 24 fps（帧由 clip 自己的定时器直驱，
V-4 契约）。同一窗口里 8 只宠的**实际位移中位数只有 0–1 px/s**——它们只是在
碰撞/抛掷余波里轻微漂移，却被 ``_sprite_in_motion``（velocity≠0 ⇒ T0）判成
"满速运动"，于是整机每秒跑 166 拍仿真 + 143 次合成，真机 p95 19.05 ms。

## 本文件钉住的契约

1. **自驱运动**（只有 velocity / 碰撞余波，没有用户输入）⇒ 仍是 T0（不变量
   "在动就不能睡"保持），但**排程按仿真需要的 16 ms**，不再按显示器刷新率；
2. **用户交互**（按下/拖动/松手/右键/弹弓）⇒ **立刻回到刷新率节奏**（170 Hz
   ⇒ 6 ms），高刷体验只在真正需要它的那一刻付钱；
3. 交互尾巴（``ACTIVE_HOLD_MS``）过期后，如果只剩自驱运动，回落 16 ms——
   不必等到降档滞回；
4. 纯动画（无位移）仍是 T1 = 42 ms，静止仍是 T2 = 250 ms（既有语义不变）；
5. 直接 ``_apply_tier(TIER_ACTIVE)`` 的语义不变（= 满速刷新率）：那是显式
   请求，不受自驱判定影响；
6. 拖拽中的 sprite（``interaction_state == "drag"``）即使没有输入事件尾巴也按
   用户交互算——按住不动时也要满速。

纪律：全部同步直调 ``_sync_tier()`` / ``note_user_kinetic()``，不启动真实
QTimer、不 sleep；刷新率与时钟都可注入。
"""
from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QObject, QPointF, Qt
from PySide6.QtWidgets import QApplication

from pet.tick_driver import SELF_MOTION_TICK_MS, TickDriver
from pet.tick_governor import (
    ACTIVE_HOLD_MS,
    TIER_ACTIVE,
    TIER_IDLE_ANIM,
    TIER_IDLE_STILL,
)

app = QApplication.instance() or QApplication([])


class _Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t

    def advance_ms(self, ms: float) -> None:
        self.t += ms / 1000.0


class FakeSprite(QObject):
    """驱动器只需要 velocity / interaction_state / visible 三样。"""

    def __init__(self, *, velocity=(0.0, 0.0), state="normal", visible=True):
        super().__init__()
        self.velocity = QPointF(*velocity)
        self.interaction_state = state
        self.visible = visible


class FakeOverlay(QObject):
    def __init__(self, sprites):
        super().__init__()
        self.sprites = list(sprites)
        self._driver = None

    def isVisible(self):  # noqa: N802 - Qt 命名
        return True

    def tick_advance(self, dt):
        return None


def _driver(monkeypatch, *, sprites, refresh=170.0):
    clock = _Clock()
    driver = TickDriver(clock=clock)
    monkeypatch.setattr(driver, "_refresh_rate", lambda: refresh)
    overlay = FakeOverlay(sprites)
    overlay._driver = driver
    driver.attach(overlay)
    return driver, clock, overlay


def _sprite_moving(driver):
    return FakeSprite(velocity=(30.0, 0.0))


# ---------------------------------------------------------------- 1. 自驱运动
def test_self_driven_motion_uses_simulation_cadence(monkeypatch):
    """只有 velocity（碰撞/漂移）⇒ T0 + 16 ms，不再按 170 Hz 的 6 ms。"""
    sprite = _sprite_moving(None)
    driver, _clock, _overlay = _driver(monkeypatch, sprites=[sprite])

    driver._sync_tier()

    assert driver.applied_tier == TIER_ACTIVE, "在动就不能睡：档位仍是 T0"
    assert driver.timer.interval() == SELF_MOTION_TICK_MS == 16, (
        f"自驱运动应按 16 ms 排程，实际 {driver.timer.interval()} ms")


# ---------------------------------------------------------------- 2. 用户交互
def test_user_input_restores_refresh_cadence(monkeypatch):
    """用户输入 ⇒ 立刻回刷新率节奏（170 Hz → 6 ms），不是 16 ms。"""
    sprite = _sprite_moving(None)
    driver, _clock, _overlay = _driver(monkeypatch, sprites=[sprite])
    driver._sync_tier()
    assert driver.timer.interval() == 16

    driver.note_user_kinetic()

    assert driver.applied_tier == TIER_ACTIVE
    assert driver.timer.interval() == 6, (
        f"用户交互必须按刷新率排程，实际 {driver.timer.interval()} ms")


def test_drag_state_counts_as_user_without_input_tail(monkeypatch):
    """按住不动（interaction_state == drag）也按用户交互算。"""
    sprite = FakeSprite(velocity=(0.0, 0.0), state="drag")
    driver, _clock, _overlay = _driver(monkeypatch, sprites=[sprite])

    driver._sync_tier()

    assert driver.applied_tier == TIER_ACTIVE
    assert driver.timer.interval() == 6


def test_user_tail_expiry_falls_back_to_simulation_cadence(monkeypatch):
    """交互尾巴过期后，只剩自驱运动 ⇒ 回落 16 ms。"""
    sprite = _sprite_moving(None)
    driver, clock, _overlay = _driver(monkeypatch, sprites=[sprite])
    driver.note_user_kinetic()
    assert driver.timer.interval() == 6

    clock.advance_ms(ACTIVE_HOLD_MS + 50)
    driver._sync_tier()

    assert driver.applied_tier == TIER_ACTIVE
    assert driver.timer.interval() == 16


# ---------------------------------------------------------------- 3. 既有档位不变
def test_animating_only_stays_at_material_cadence(monkeypatch):
    """纯动画（无位移、无输入）仍是 T1 = 42 ms。"""
    sprite = FakeSprite()
    driver, clock, _overlay = _driver(monkeypatch, sprites=[sprite])
    clock.advance_ms(ACTIVE_HOLD_MS + 900)     # 走完启动动能尾巴
    driver.note_frame()
    driver._sync_tier()                        # 起降档计时（滞回 800ms）
    clock.advance_ms(900)                      # 走完降档滞回
    driver.note_frame()
    driver._sync_tier()

    assert driver.applied_tier == TIER_IDLE_ANIM
    assert driver.timer.interval() == 42


def test_still_goes_to_idle_heartbeat(monkeypatch):
    """静止（无帧、无位移、无输入）在滞回到期后落 T2 = 250 ms。"""
    sprite = FakeSprite()
    driver, clock, _overlay = _driver(monkeypatch, sprites=[sprite])
    driver._sync_tier()
    clock.advance_ms(2000)
    driver._sync_tier()

    assert driver.applied_tier == TIER_IDLE_STILL
    assert driver.timer.interval() == 250


# ---------------------------------------------------------------- 4. 显式语义不变
def test_explicit_t0_apply_keeps_full_refresh(monkeypatch):
    """直接 ``_apply_tier(T0)`` 仍是满速刷新率（显式请求，不受自驱判定影响）。"""
    driver, _clock, _overlay = _driver(monkeypatch, sprites=[FakeSprite()])

    driver._apply_tier(TIER_ACTIVE)

    assert driver.timer.interval() == TickDriver.tick_interval_ms(170.0) == 6
    assert driver.timer.timerType() == Qt.TimerType.PreciseTimer


def test_non_windows_or_unknown_refresh_never_goes_below_sixteen(monkeypatch):
    """无刷新率读数（None）时，自驱运动与用户交互都落在 16 ms（V-6 口径）。"""
    sprite = _sprite_moving(None)
    driver, _clock, _overlay = _driver(monkeypatch, sprites=[sprite], refresh=None)

    driver._sync_tier()
    assert driver.timer.interval() == 16

    driver.note_user_kinetic()
    assert driver.timer.interval() == 16
