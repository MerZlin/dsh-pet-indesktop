# -*- coding: utf-8 -*-
"""动效规范（ops5.5，2026-11-21）的机器判据：P0 接系统开关 + P1 用户气泡入场。

用户气泡、页面、会话库、活动坞与首次揭示的交付/旁路共用同一条短时透明度过渡；
2026-12 的印象光影在 `test_assistant_impression.py` 验收。审批 / 提问 / 流式正文 / 宽度与几何动画仍不做：

* **P0**：两枚既有视觉 timer（侧栏在跑标记的旋转、步骤节点的脉冲）接
  `theme.motion_ms()`。系统关动画时**表停、形态固定在可辨识的静态姿势**，且不新增计时器。
  辅助页接管主区 → 暂停；返回对话页 → 恢复（既有路径不许被新闸挡死）。
* **P1**：只给"用户刚发出的那条气泡"做 120ms opacity 0→1（`QEasingCurve.OutCubic`），
  结束即摘 `QGraphicsEffect`；历史加载 / 助手气泡 / 流式增量一律不挂 effect；
  减少动画时**根本不创建 effect**。
* **平台判据**：offscreen 下 `system_animations_enabled()` 恒 False（`theme.MOTION_EFFECTS`
  三项全 False），所以每条用例都双向 monkeypatch，绝不把 offscreen 的 False 当产品结论。
"""

from __future__ import annotations

import os
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402

pytest.importorskip("PySide6")

from PySide6.QtCore import QTimer  # noqa: E402
from PySide6.QtWidgets import QApplication, QGraphicsOpacityEffect, QWidget  # noqa: E402

from pet.assistant import cards as cards_mod  # noqa: E402
from pet.assistant import chrome as chrome_mod  # noqa: E402
from pet.assistant import motion as motion_mod  # noqa: E402
from pet.assistant import theme  # noqa: E402
from pet.assistant.status_glyph import StatusGlyph  # noqa: E402
from tests.test_assistant_panel import _pump_deferred, _pump_until  # noqa: E402

app = QApplication.instance() or QApplication([])


def _pump(n: int = 4) -> None:
    for _ in range(n):
        app.processEvents()


def _bubble_with_running_step():
    bubble = cards_mod.AssistantBubble(cards_mod.ROLE_ASSISTANT, "")
    bubble.add_step("🖥️ 正在跑一条命令：pytest -q")
    bubble.resize(760, 300)
    bubble.show()
    bubble.steps.expand()
    _pump()
    return bubble


# ------------------------------------------------------------ P0 · 令牌
def test_the_enter_token_is_below_the_ceiling():
    assert theme.MOTION_ENTER_MS == 120
    assert 0 < theme.MOTION_ENTER_MS <= theme.MOTION_MS
    assert theme.MOTION_MS > 0


# ------------------------------------------------------------ P0 · 步骤脉冲
def test_the_pulse_parks_in_a_readable_static_shape(tmp_path, monkeypatch):
    monkeypatch.setattr(theme, "system_animations_enabled", lambda: False)
    bubble = _bubble_with_running_step()
    try:
        bubble.steps._sync_pulse()
        _pump()
        assert bubble.steps.pulse_active() is False, "系统关动画时脉冲表还在跑"
        assert bubble.steps._pulse == cards_mod.STATIC_PULSE, bubble.steps._pulse
        nodes = bubble.steps.findChildren(StatusGlyph)
        assert nodes, "步骤条里没有节点"
        assert all(node.pulse() == cards_mod.STATIC_PULSE for node in nodes), (
            "静态姿势没有推给节点（环会停在最暗那一帧）",
            [node.pulse() for node in nodes])
    finally:
        bubble.hide()
        bubble.deleteLater()


def test_the_pulse_runs_when_allowed(tmp_path, monkeypatch):
    monkeypatch.setattr(theme, "system_animations_enabled", lambda: True)
    bubble = _bubble_with_running_step()
    try:
        bubble.steps._sync_pulse()
        _pump()
        assert bubble.steps.pulse_active() is True
    finally:
        bubble.hide()
        bubble.deleteLater()


def test_no_timer_is_added_when_motion_is_off(tmp_path, monkeypatch):
    monkeypatch.setattr(theme, "system_animations_enabled", lambda: False)
    bubble = cards_mod.AssistantBubble(cards_mod.ROLE_ASSISTANT, "")
    try:
        bubble.add_step("🖥️ 正在跑一条命令：pytest -q")
        bubble.resize(700, 260)
        bubble.show()
        bubble.steps.expand()
        _pump()
        assert not bubble.steps.pulse_active(), "系统关动画时脉冲表被起来了"
        running = [timer for timer in bubble.findChildren(QTimer) if timer.isActive()]
        assert not running, ("系统关动画时不该有计时器在跑（用 timer 换 timer 不允许）",
                             len(running))
    finally:
        bubble.hide()
        bubble.deleteLater()


# ------------------------------------------------------------ P1 · fade_in 本体
def test_fade_in_is_skipped_entirely_when_motion_is_off(monkeypatch):
    monkeypatch.setattr(theme, "system_animations_enabled", lambda: False)
    widget = QWidget()
    widget.show()
    try:
        animation = motion_mod.fade_in(widget)
        assert animation is None, "减少动画时不许创建动画对象"
        assert widget.graphicsEffect() is None, "减少动画时连 effect 都不许挂"
    finally:
        widget.hide()
        widget.deleteLater()


def test_fade_in_attaches_an_opacity_effect_and_drops_it_at_the_end(monkeypatch):
    monkeypatch.setattr(theme, "system_animations_enabled", lambda: True)
    widget = QWidget()
    widget.resize(200, 80)
    widget.show()
    try:
        animation = motion_mod.fade_in(widget)
        assert animation is not None
        effect = widget.graphicsEffect()
        assert isinstance(effect, QGraphicsOpacityEffect), effect
        assert 0.0 <= effect.opacity() <= 1.0
        assert _pump_until(lambda: widget.graphicsEffect() is None, 2.0), (
            "动画结束后 effect 没有摘掉（稳态必须为零开销）")
        assert animation.state() != animation.State.Running
    finally:
        widget.hide()
        widget.deleteLater()


def test_fade_in_on_a_hidden_widget_does_nothing(monkeypatch):
    monkeypatch.setattr(theme, "system_animations_enabled", lambda: True)
    widget = QWidget()
    try:
        assert motion_mod.fade_in(widget) is None
        assert widget.graphicsEffect() is None
    finally:
        widget.deleteLater()


def test_a_second_fade_in_on_the_same_widget_settles_instead_of_restarting(monkeypatch):
    monkeypatch.setattr(theme, "system_animations_enabled", lambda: True)
    widget = QWidget()
    widget.resize(200, 80)
    widget.show()
    try:
        first = motion_mod.fade_in(widget)
        assert first is not None
        second = motion_mod.fade_in(widget)
        # 同一控件上的第二次：停旧的、立刻置 1.0、不做新的（重启会闪）
        assert second is None
        effect = widget.graphicsEffect()
        assert effect is None or effect.opacity() == 1.0, effect
        assert _pump_until(lambda: widget.graphicsEffect() is None, 2.0)
    finally:
        widget.hide()
        widget.deleteLater()


def test_hiding_or_destroying_mid_fade_does_not_raise(monkeypatch):
    monkeypatch.setattr(theme, "system_animations_enabled", lambda: True)
    widget = QWidget()
    widget.resize(200, 80)
    widget.show()
    animation = motion_mod.fade_in(widget)
    assert animation is not None
    widget.hide()
    widget.deleteLater()
    _pump(8)
    # 销毁之后迟到的那一帧只许被静默丢弃
    assert True
