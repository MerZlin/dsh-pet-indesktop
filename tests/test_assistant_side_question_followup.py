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
from pet.assistant.side_question_wiring import result_mapping  # noqa: E402
from pet.harness_client import SideQuestionResult as WireResult  # noqa: E402
from tests.test_assistant_side_question_ui import _cleanup_controller, _fake_completed, _pump_deferred, _wait_until  # noqa: E402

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
