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
from tests.test_assistant_panel import _panel, _pump_deferred, _pump_until  # noqa: E402

app = QApplication.instance() or QApplication([])


def _pump(n: int = 4) -> None:
    for _ in range(n):
        app.processEvents()


def _panel_with_running_turn(tmp_path):
    """一台面板 + 一条"正在跑"的会话行（侧栏旋转的观众）。"""
    panel, service, config = _panel(tmp_path)
    panel.resize(1200, 800)
    panel.show()
    _pump()
    panel._running_session_id = lambda: "sess-motion"
    # 旋转表的另一道闸是"有没有观众"（`session_list.count() > 0`）——这里给一个假观众，
    # 本用例要测的是**系统开关**那一道闸，不是观众判据。
    panel.session_list.count = lambda: 1
    _pump()
    return panel, service, config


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


# ------------------------------------------------------------ P0 · 侧栏旋转
def test_the_spin_stops_and_parks_when_the_system_says_no(tmp_path, monkeypatch):
    monkeypatch.setattr(theme, "system_animations_enabled", lambda: False)
    panel, _service, _config = _panel_with_running_turn(tmp_path)
    try:
        panel._sync_spin_timer()
        _pump()
        assert panel._spin_timer.isActive() is False, "系统关动画时旋转表还在跑"
        assert panel._spin_angle == 0, panel._spin_angle
        delegate = panel.session_list.itemDelegate()
        assert getattr(delegate, "_spin", 0) == 0, getattr(delegate, "_spin", None)
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_the_spin_runs_and_advances_when_the_system_allows_it(tmp_path, monkeypatch):
    monkeypatch.setattr(theme, "system_animations_enabled", lambda: True)
    panel, _service, _config = _panel_with_running_turn(tmp_path)
    try:
        panel._sync_spin_timer()
        _pump()
        assert panel._spin_timer.isActive() is True, "系统允许动画时旋转表没起来"
        panel._advance_spin()
        _pump()
        delegate = panel.session_list.itemDelegate()
        assert getattr(delegate, "_spin", 0) == 30, getattr(delegate, "_spin", None)
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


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


# ------------------------------------------------------------ P0 · 辅助页暂停/返回
def test_a_helper_page_pauses_the_spin_and_returning_resumes(tmp_path, monkeypatch):
    monkeypatch.setattr(theme, "system_animations_enabled", lambda: True)
    panel, _service, _config = _panel_with_running_turn(tmp_path)
    try:
        panel._sync_spin_timer()
        _pump()
        assert panel._spin_timer.isActive() is True
        panel.open_settings()
        _pump(6)
        _pump_deferred()
        assert panel._spin_timer.isActive() is False, "进辅助页没收表"
        panel.back_to_conversation()
        _pump(6)
        _pump_deferred()
        panel._sync_spin_timer()
        _pump()
        assert panel._spin_timer.isActive() is True, "返回对话页之后旋转没有恢复"
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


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


# ------------------------------------------------------------ P1 · 只给刚发出的用户气泡
def test_only_the_just_sent_user_bubble_fades_in(tmp_path, monkeypatch):
    monkeypatch.setattr(theme, "system_animations_enabled", lambda: True)
    panel, service, _config = _panel(tmp_path)
    try:
        panel.resize(1200, 800)
        panel.show()
        _pump()
        # 历史/普通挂载：不进动效
        history = panel._add_bubble(cards_mod.ROLE_USER, "旧的一条")
        assert history.surface.graphicsEffect() is None, "普通挂载的用户气泡不许淡入"
        # 助手气泡：全程不挂
        reply = panel._add_bubble(cards_mod.ROLE_ASSISTANT, "答一句")
        assert reply.surface.graphicsEffect() is None
        # 真发一条：走 `_dispatch_turn` 的那条路
        panel.set_input_text("帮我整理待办")
        panel.send_message()
        _pump()
        sent = [b for b in panel._bubbles if b.role == cards_mod.ROLE_USER][-1]
        assert sent.surface.graphicsEffect() is not None, "刚发出的那条用户气泡没有入场动效"
        assert _pump_until(lambda: sent.surface.graphicsEffect() is None, 2.0), (
            "淡入结束后 effect 必须摘掉")
        # 流式增量不许给助手气泡挂 effect
        rid = service.sent[-1][2]
        service.started.emit(rid)
        service.delta.emit(rid, "正在整理…")
        _pump()
        assert reply.surface.graphicsEffect() is None and all(
            b.surface.graphicsEffect() is None for b in panel._bubbles[1:]
            if b.role == cards_mod.ROLE_ASSISTANT), "流式正文被挂上了 effect"
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_a_reopened_session_never_fades_in(tmp_path, monkeypatch):
    monkeypatch.setattr(theme, "system_animations_enabled", lambda: True)
    panel, _service, _config = _panel(tmp_path)
    try:
        panel.resize(1200, 800)
        panel.show()
        _pump()
        panel._add_bubble(cards_mod.ROLE_USER, "第一条")
        _pump(8)
        panel.refresh_sessions()
        _pump()
        for bubble in panel._bubbles:
            assert bubble.surface.graphicsEffect() is None, "重开会话时气泡不许淡入"
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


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


def test_delivery_and_side_question_fade_only_on_their_first_reveal(monkeypatch):
    monkeypatch.setattr(theme, "system_animations_enabled", lambda: True)
    from pet.assistant.conversation_visual import DeliveryLedger
    from pet.assistant.side_question_ui import SideQuestionPanel, SideQuestionResult

    fact = SimpleNamespace(name="报告.md", path="D:/workspace/报告.md", bytes=128,
                           source_label="新建", line=lambda: "报告.md")
    delivery = DeliveryLedger()
    side = SideQuestionPanel()
    try:
        delivery.set_entries((("turn:1", fact),), lambda *_: None)
        assert delivery.graphicsEffect() is not None, "交付物首次出现没有短过渡"
        assert _pump_until(lambda: delivery.graphicsEffect() is None, 2.0)
        delivery.set_entries((("turn:1", fact),), lambda *_: None)
        assert delivery.graphicsEffect() is None, "同一交付刷新不应反复淡入"

        result = SideQuestionResult(sideQuestionId="side:1", status="completed",
                                    question="问题", answer="回答")
        side.apply_result(result)
        assert side.graphicsEffect() is not None, "旁路首次出现没有短过渡"
        assert _pump_until(lambda: side.graphicsEffect() is None, 2.0)
        side.apply_result(result)
        assert side.graphicsEffect() is None, "同一旁路刷新不应反复淡入"
    finally:
        delivery.hide()
        side.hide()
        delivery.deleteLater()
        side.deleteLater()
