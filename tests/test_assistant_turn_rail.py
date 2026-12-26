# -*- coding: utf-8 -*-
"""助手回合构图：稳定身份、回答优先、工作过程渐进披露。"""
from __future__ import annotations

import pytest

pytest.importorskip("PySide6")

from PySide6.QtWidgets import QApplication  # noqa: E402

from pet.assistant import cards  # noqa: E402

app = QApplication.instance() or QApplication([])


def _pump(n: int = 3) -> None:
    for _ in range(n):
        app.processEvents()


def _bubble(text: str = "") -> "cards.AssistantBubble":
    bubble = cards.AssistantBubble(cards.ROLE_ASSISTANT, text)
    bubble.apply_available_width(700)
    bubble.resize(700, 800)
    bubble.show()
    _pump()
    return bubble


def test_assistant_turn_has_a_stable_identity_header():
    bubble = _bubble("已经整理好了。")
    try:
        assert bubble.role_label is not None
        assert bubble.role_label.text() == "肥鱼"
        assert bubble.turn_header.isVisibleTo(bubble)
        assert bubble.role_label.font().pixelSize() >= 15
        assert bubble.avatar.width() == cards.theme.AVATAR_MESSAGE
    finally:
        bubble.deleteLater()
        _pump()


def test_answer_precedes_the_progressive_work_summary():
    bubble = _bubble("")
    try:
        bubble.upsert_tool(dict(
            turn_id="turn:one", operation_id="op:read", tool_name="fs.read",
            state="committed", outcome="succeeded", text="读取 项目笔记.md",
            summary="完成"))
        bubble.finish("读完了，三条待办已经按优先级排好。")
        _pump()
        body_y = bubble.body.mapTo(bubble, bubble.body.rect().topLeft()).y()
        steps_y = bubble.steps.mapTo(bubble, bubble.steps.rect().topLeft()).y()
        assert body_y < steps_y, "回答必须先读，工作过程作为其后的渐进披露"
        assert bubble.steps.toggle.isVisibleTo(bubble)
        assert "读取" in bubble.turn_header.toolTip()
        assert "1 步" in bubble.turn_header.toolTip()
    finally:
        bubble.deleteLater()
        _pump()


def test_running_work_summary_stays_visible_before_the_first_answer_token():
    bubble = _bubble("")
    try:
        bubble.set_state(cards.STATE_STREAMING)
        bubble.add_step("🖥️ 正在跑一条命令：pytest -q")
        _pump()
        assert bubble.turn_header.activity_label.isVisibleTo(bubble)
        assert "正在跑一条命令" in bubble.turn_header.activity_label.text()
        assert bubble.steps.toggle.isVisibleTo(bubble)
    finally:
        bubble.deleteLater()
        _pump()


def test_user_bubble_does_not_get_an_assistant_turn_header():
    bubble = cards.AssistantBubble(cards.ROLE_USER, "帮我整理一下")
    try:
        bubble.resize(700, 200)
        bubble.show()
        _pump()
        assert bubble.turn_header is None
        assert bubble.role_label is None
        assert bubble.avatar is None
    finally:
        bubble.deleteLater()
        _pump()


def test_user_goal_is_a_full_width_task_brief():
    bubble = cards.AssistantBubble(cards.ROLE_USER, "先读项目笔记，再整理今天必须完成的事。")
    try:
        bubble.apply_available_width(920)
        bubble.resize(920, 180)
        bubble.show()
        _pump()
        assert bubble.user_brief_label.text() == "目标"
        assert bubble.user_brief_label.isVisibleTo(bubble)
        assert bubble.surface.width() >= 900
        assert bubble.surface.height() <= 64
        assert bubble.surface.mapTo(bubble, bubble.surface.rect().topLeft()).x() == 0
    finally:
        bubble.deleteLater()
        _pump()


def test_turn_anchor_appears_only_when_the_reading_axis_has_room():
    bubble = _bubble("已经整理好了。")
    try:
        bubble.apply_available_width(920)
        bubble.resize(920, 500)
        _pump()
        assert bubble.turn_anchor.isVisibleTo(bubble)
        assert bubble.turn_header.parentWidget() is bubble.turn_anchor
        bubble.turn_header.set_activity("读取 项目笔记.md · 1 步")
        assert bubble.turn_header.activity_label.isHidden()
        assert bubble.surface.mapTo(bubble, bubble.surface.rect().topLeft()).x() > (
            bubble.turn_anchor.mapTo(bubble, bubble.turn_anchor.rect().topRight()).x())

        bubble.apply_available_width(700)
        bubble.resize(700, 500)
        _pump()
        assert bubble.turn_anchor.isHidden()
        assert bubble.turn_header.parentWidget() is bubble.surface
        assert bubble.turn_header.isVisibleTo(bubble)
        assert bubble.turn_header.activity_label.isVisibleTo(bubble)
    finally:
        bubble.deleteLater()
        _pump()


def test_expanded_tools_form_an_evidence_rail_without_a_gray_card():
    bubble = _bubble("读取完成。")
    try:
        bubble.upsert_tool(dict(
            turn_id="turn:rail", operation_id="op:rail", tool_name="fs.read",
            state="committed", outcome="succeeded", text="读取 项目笔记.md",
            summary="三项待办"))
        bubble.steps.expand()
        _pump()
        assert bubble.steps.toggle.text().startswith("工具证据")
        assert "读取 项目笔记.md" not in bubble.steps.toggle.text()
        assert bubble.steps._rows
        margins = bubble.steps._rows[0].layout().contentsMargins()
        assert margins.left() == cards.theme.EVIDENCE_RAIL_INSET
        assert bubble.steps._rows[0].property("evidenceRail") is True
        sheet = cards.theme.stylesheet(None)
        assert 'QWidget#assistant-steps[expanded="true"]' in sheet
        assert "QWidget#assistant-step-row[evidenceRail=\"true\"]" in sheet
    finally:
        bubble.deleteLater()
        _pump()


def test_delivery_closure_lists_real_artifacts_and_uses_the_existing_opener(monkeypatch):
    bubble = _bubble("验收报告已经写好。")
    opened = []
    monkeypatch.setattr(cards.artifacts_mod, "open_artifact", lambda path: opened.append(path) or "")
    try:
        assert bubble.delivery.isHidden()
        bubble.upsert_tool(dict(
            turn_id="turn:delivery", operation_id="op:delivery", tool_name="fs.write",
            state="committed", outcome="succeeded", text="写入 验收报告.md",
            artifacts=[{"path": "D:/workspace/验收报告.md", "bytes": 2048,
                        "source": "modified"}]))
        _pump()
        assert bubble.delivery.isVisibleTo(bubble)
        assert bubble.delivery.testAttribute(cards.Qt.WidgetAttribute.WA_StyledBackground)
        assert "验收报告.md" in bubble.delivery.artifact_label.text()
        assert "这一轮改过" in bubble.delivery.fact_label.text()
        assert "2,048" in bubble.delivery.fact_label.text()
        bubble.delivery.open_button.click()
        assert opened == ["D:/workspace/验收报告.md"]
    finally:
        bubble.deleteLater()
        _pump()
