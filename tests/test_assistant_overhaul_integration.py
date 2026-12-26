# -*- coding: utf-8 -*-
"""UI 专项集成：长草稿输入区、布局不跳动、焦点与决策回执。"""
from __future__ import annotations

import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QPoint, QRect  # noqa: E402
from PySide6.QtGui import QTextCursor  # noqa: E402
from PySide6.QtWidgets import QWidget  # noqa: E402

from pet.assistant import composer_sizing, theme  # noqa: E402
from pet.assistant import session_navigation  # noqa: E402
from pet.assistant.decision_dock import MIN_MESSAGE_AREA  # noqa: E402
from tests.test_assistant_overhaul_c1 import _long_session_with_mark  # noqa: E402
from tests.test_assistant_overhaul_d import _three_live  # noqa: E402
from tests.test_assistant_panel import _panel, _pump_deferred, app  # noqa: E402

SIZES = ((860, 580), (940, 680), (1440, 900))
WRAPPED_DRAFT = "核对交接文档中的任务记录，保留原有标题。" * 6
LONG_DRAFT = "\n".join(
    f"第 {index} 行：把下载目录里的截图按月份归档，并写一份清单给我。"
    for index in range(1, 30))


def _show(panel, width, height):
    panel.resize(width, height)
    panel.show()
    _pump_deferred()
    panel.resize(width, height)
    _pump_deferred()
    return panel


def _rect_in(parent: QWidget, widget: QWidget) -> QRect:
    return QRect(widget.mapTo(parent, QPoint(0, 0)), widget.size())


def _pump(rounds=4):
    for _ in range(rounds):
        app.processEvents()
    _pump_deferred()


def _text_bottom(panel) -> int:
    block = panel.input.document().firstBlock()
    layout = block.layout()
    total = 0.0
    while block.isValid():
        layout = block.layout()
        total += layout.boundingRect().height()
        block = block.next()
    return int(total)


def test_wrapped_draft_at_860_grows_to_show_every_line_without_clipping(tmp_path):
    """T/R3 860×580 的 120 字自动换行草稿：输入区按真实行高长到够用，末行不裁。"""
    panel, _service, _cfg = _panel(tmp_path)
    try:
        _show(panel, 860, 580)
        panel.input.setPlainText(WRAPPED_DRAFT)
        _pump()

        assert panel.composer.height() > theme.COMPOSER_HEIGHT
        assert panel.composer.height() == composer_sizing.desired_height(
            panel.composer, panel.input)
        bar = panel.input.verticalScrollBar()
        assert bar.maximum() == 0, "刚好装得下时不该出现滚动条"
        assert panel.input.viewport().height() >= _text_bottom(panel) + 8
        assert panel.conversation_stack.height() >= MIN_MESSAGE_AREA
        assert panel.height() == 580
        assert _rect_in(panel, panel.composer).bottom() <= panel.height()
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_long_draft_caps_at_max_and_scrolls_inside_while_messages_stay(tmp_path):
    """超长草稿到顶后输入框内部滚动，末行可达，消息区仍保留最小高度。"""
    panel, _service, _cfg = _panel(tmp_path)
    try:
        _show(panel, 860, 580)
        panel.input.setPlainText(LONG_DRAFT)
        _pump()

        assert panel.composer.height() == min(theme.COMPOSER_MAX_HEIGHT, int(panel.height() * .35))
        bar = panel.input.verticalScrollBar()
        assert bar.maximum() > 0 and bar.isVisible()
        cursor = panel.input.textCursor()
        cursor.movePosition(QTextCursor.MoveOperation.End)
        panel.input.setTextCursor(cursor)
        _pump()
        rect = panel.input.cursorRect()
        assert rect.bottom() <= panel.input.viewport().height(), (
            f"末行光标仍在视口外：{rect.bottom()} > {panel.input.viewport().height()}")
        assert panel.conversation_stack.height() >= MIN_MESSAGE_AREA
        assert panel.height() == 580
        composer = _rect_in(panel, panel.composer)
        for button in (panel.send_button, panel.stop_button):
            if not button.isVisible():
                continue
            rect = _rect_in(panel, button)
            assert panel.rect().contains(rect)
            assert composer.contains(rect)
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


@pytest.mark.parametrize(("width", "height"), SIZES)
def test_resize_round_trip_keeps_draft_height_and_focus_without_jump(tmp_path, width, height):
    panel, _service, _cfg = _panel(tmp_path)
    try:
        _show(panel, 1440, 900)
        panel.set_input_text(WRAPPED_DRAFT)
        panel.input.setFocus()
        _pump()
        heights = {}
        for size in ((1440, 900), (860, 580), (940, 680), (1440, 900), (width, height)):
            panel.resize(*size)
            _pump()
            expected = composer_sizing.desired_height(panel.composer, panel.input)
            assert panel.composer.height() == expected, (size, panel.composer.height(), expected)
            heights[size[0]] = panel.composer.height()
            composer = _rect_in(panel, panel.composer)
            stack = _rect_in(panel, panel.conversation_stack)
            assert composer.top() >= stack.bottom(), (size, composer, stack)
            assert composer.bottom() <= panel.height()
            assert stack.height() >= MIN_MESSAGE_AREA
            assert panel.input.hasFocus(), f"{size} 缩放后输入框丢了焦点"
            assert panel.input_text() == WRAPPED_DRAFT
        assert heights[860] >= heights[940] >= heights[1440]
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


@pytest.mark.parametrize(("width", "height"), SIZES)
def test_settings_round_trip_returns_same_draft_and_no_layout_jump(tmp_path, width, height):
    panel, _service, cfg = _panel(tmp_path)
    try:
        cfg.set("assistant_harness_engine", "off")
        _show(panel, width, height)
        panel.set_input_text(WRAPPED_DRAFT)
        panel.input.setFocus()
        _pump()
        before = _rect_in(panel, panel.composer)
        panel.open_settings()
        _pump()
        assert panel.page_stack.currentWidget() is panel.settings_page
        panel.back_to_conversation()
        _pump()
        assert panel.page_stack.currentWidget() is panel.conversation_page
        assert panel.input_text() == WRAPPED_DRAFT
        assert panel.input.hasFocus()
        assert _rect_in(panel, panel.composer) == before
        assert panel.conversation_stack.height() >= MIN_MESSAGE_AREA
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_decision_card_with_long_draft_keeps_messages_and_real_receipt(tmp_path):
    panel, _service, cfg = _panel(tmp_path)
    try:
        cfg.set("assistant_harness_engine", "off")
        _show(panel, 860, 580)
        panel.set_input_text(LONG_DRAFT)
        _pump()
        lane, approval, _card, _strip = _three_live(panel)
        _pump()
        assert panel.decision_dock.height() > 0
        assert panel.conversation_stack.height() >= MIN_MESSAGE_AREA
        assert panel.composer.height() >= theme.COMPOSER_HEIGHT
        assert _rect_in(panel, panel.decision_dock).bottom() <= _rect_in(panel, panel.composer).top()
        assert panel.input_text() == LONG_DRAFT
        approval.deny_button.click()
        assert approval.deny_button.text() == "确认不允许"
        approval.deny_button.click()
        _pump()
        assert lane._approval_card is approval
        assert approval.is_resolved()
        assert "回执" in approval.hint_text()
        assert _rect_in(panel, panel.composer).bottom() <= panel.height()
        lane._drop_approval_card()
        _pump()
        assert panel.conversation_stack.height() >= MIN_MESSAGE_AREA
        assert panel.composer.height() >= theme.COMPOSER_HEIGHT
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_long_draft_keeps_full_last_line_when_approval_mounts_at_860(tmp_path):
    """审批挂载改变预算后，输入区保持量高且末行光标完整落在视口内。"""
    panel, _service, cfg = _panel(tmp_path)
    try:
        cfg.set("assistant_harness_engine", "off")
        _show(panel, 860, 580)
        panel.set_input_text(LONG_DRAFT)
        cursor = panel.input.textCursor()
        cursor.movePosition(QTextCursor.MoveOperation.End)
        panel.input.setTextCursor(cursor)
        panel.input.ensureCursorVisible()
        _pump()
        assert panel.composer.height() == min(theme.COMPOSER_MAX_HEIGHT, int(panel.height() * .35))
        viewport_height = panel.input.viewport().height()
        scroll_max = panel.input.verticalScrollBar().maximum()

        _lane, _approval, _card, _strip = _three_live(panel)
        _pump()

        assert panel.composer.height() == min(theme.COMPOSER_MAX_HEIGHT, int(panel.height() * .35))
        assert panel.composer.height() == composer_sizing.desired_height(
            panel.composer, panel.input)
        assert panel.input.viewport().height() == viewport_height, (
            f"决策坞挂载后输入视口从 {viewport_height} 缩到 "
            f"{panel.input.viewport().height()}")
        assert panel.input.verticalScrollBar().maximum() == scroll_max
        rect = panel.input.cursorRect()
        assert rect.top() >= 0 and rect.bottom() < panel.input.viewport().height(), (
            f"末行被裁切：cursor={rect} viewport={panel.input.viewport().height()}")
        assert panel.conversation_stack.height() >= MIN_MESSAGE_AREA
        dock = _rect_in(panel, panel.decision_dock)
        composer = _rect_in(panel, panel.composer)
        assert dock.bottom() <= composer.top()
        assert composer.bottom() <= panel.height()
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_refresh_sessions_does_not_guess_near_title_among_multiple(tmp_path):
    """多条候选时普通侧栏刷新不擅自打开最近一条；启动恢复由 _load_session / 侧栏发布负责。"""
    panel, _service, cfg = _panel(tmp_path)
    try:
        cfg.set("assistant_harness_engine", "off")
        before = panel.current_session_id()
        target = _long_session_with_mark(cfg, title="将要删除", mark="验收标记词")
        near = _long_session_with_mark(cfg, title="将要删除（同名近似）", mark="别的字")
        _show(panel, 940, 680)
        panel.refresh_sessions()
        _pump()
        assert panel.current_session_id() == before
        assert panel.current_session_id() not in (near, target)
        assert session_navigation.recent_session_id(panel) in (near, target)
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()
