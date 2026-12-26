# -*- coding: utf-8 -*-
"""`/btw` 独立副会话：连续追问、历史投影与 resume 边界。"""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402

pytest.importorskip("PySide6")

from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from pet.assistant.command_center import SideQuestionService  # noqa: E402
from pet.assistant.side_question_ui import SideQuestionPanel, SideQuestionResult  # noqa: E402
from pet.assistant.side_question_wiring import result_mapping  # noqa: E402
from pet.harness_client import SideQuestionResult as WireResult  # noqa: E402
from tests.test_assistant_side_question_ui import (  # noqa: E402
    _cleanup_controller,
    _controller,
    _fake_completed,
    _pump_deferred,
    _wait_until,
)

app = QApplication.instance() or QApplication([])


def _wire(**changes):
    value = {
        "kind": "sideQuestion",
        "sideQuestionId": "side:followup",
        "status": "completed",
        "question": "第二次",
        "answer": "第二个回答",
        "usage": {},
        "cache": {"usedSnapshot": True},
        "sideSessionId": "session:side-followup",
        "sideBranchId": "branch:side-followup",
        "history": [
            {"question": "第一次", "answer": "**第一个回答** 和 `note.md`", "status": "completed"},
            {"question": "第二次", "answer": "第二个回答", "status": "completed"},
        ],
    }
    value.update(changes)
    return value


def test_wire_and_view_keep_the_full_side_conversation():
    result = WireResult.from_wire(_wire())
    assert [row["answer"] for row in result.to_mapping()["history"]] == [
        "**第一个回答** 和 `note.md`", "第二个回答"]
    view = SideQuestionPanel()
    try:
        view.apply_result(SideQuestionResult.from_value(result))
        assert len(view.turn_views) == 2
        assert [turn.question for turn in view.turn_views] == ["第一次", "第二次"]
        assert view.question_text() == "第二次"
        rendered = view.reading.toPlainText()
        assert rendered.count("肥鱼") == 2
        assert "font-weight:" in view.reading.toHtml()
        assert ">第一个回答</span>" in view.reading.toHtml()
        assert "**第一个回答**" not in rendered
        assert "note.md" in rendered
        assert "第二个回答" in view.answer_text()
        assert view.reading.focusPolicy() == Qt.FocusPolicy.TabFocus
    finally:
        view.deleteLater()
        _pump_deferred()


def test_result_mapping_preserves_all_optional_fields_from_the_real_wire_result():
    result = WireResult.from_wire(_wire())
    mapped = result_mapping(result)
    assert mapped["sideSessionId"] == "session:side-followup"
    assert mapped["sideBranchId"] == "branch:side-followup"
    assert [row["answer"] for row in mapped["history"]] == [
        "**第一个回答** 和 `note.md`", "第二个回答"]


def test_side_question_service_uses_the_conversation_method_for_a_resume():
    class Transport:
        def __init__(self):
            self.calls = []

        def call(self, method, params, *, timeout=None):
            self.calls.append((method, params, timeout))
            return _wire()

    transport = Transport()
    result = SideQuestionService(
        client_provider=transport,
        session_id_provider=lambda: "session:abc",
    ).ask("继续刚才的问题", side_question_id="side:followup", resume=True)
    assert result.status == "completed"
    method, params, _ = transport.calls[0]
    assert method == "session.sideConversation"
    assert params["resume"] is True
    assert params["sideQuestionId"] == "side:followup"


class _FollowupService:
    def __init__(self):
        self.resumes = []

    def ask(self, question, *, timeout=None, side_question_id="", resume=False):
        self.resumes.append(resume)
        return _fake_completed(question, side_question_id, answer=f"回答：{question}")

    def mark_cancelled(self, side_question_id):
        pass

    def cancel(self, side_question_id, *, timeout=None):
        raise AssertionError("completed side conversations do not cancel")


def test_controller_resumes_only_after_a_completed_answer(monkeypatch):
    service = _FollowupService()
    controller, probe = _controller(monkeypatch, service)
    try:
        assert controller.ask("第一次") is True
        assert _wait_until(lambda: probe.last and probe.last.status == "completed")
        assert controller.ask("第二次") is True
        assert _wait_until(lambda: probe.last and probe.last.question == "第二次"
                           and probe.last.status == "completed")
        assert service.resumes == [False, True]
    finally:
        _cleanup_controller(controller)


def test_controller_does_not_resume_or_display_old_history_after_session_switch(monkeypatch):
    from pet.assistant.side_question_wiring import SideQuestionTarget

    service = _FollowupService()
    current = "session:one"
    controller, probe = _controller(monkeypatch, service)
    controller._resolve_target = lambda: (
        SideQuestionTarget(assistant=object(), session_id=current, branch_id="branch:main"),
        "",
    )
    try:
        assert controller.ask("第一次") is True
        assert _wait_until(lambda: probe.last and probe.last.status == "completed")
        current = "session:two"
        assert controller.ask("第二次") is True
        assert probe.last.status == "running"
        assert probe.last.history == [], "a new session must not display the old conversation"
        assert _wait_until(lambda: probe.last and probe.last.status == "completed")
        assert service.resumes == [False, False]
    finally:
        _cleanup_controller(controller)
