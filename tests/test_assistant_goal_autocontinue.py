import sys
from types import SimpleNamespace

import pytest
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QLabel, QLineEdit, QPushButton

from pet.assistant import goal_page, harness_session
from tests.test_assistant_harness_sessions import _FakeService, _config, _pump, _release
from tests.test_harness_client_support import harness_binary, isolated, write_script

pytestmark = pytest.mark.skipif(harness_binary() is None, reason="pet-harness is not built")
OBJECTIVE = "验证自动续作"


def _answer(text):
    return {"text": text, "finishReason": "stop"}


def _tool(name, **arguments):
    return {"toolCalls": [{"name": name, "arguments": arguments}], "finishReason": "tool_use"}


def _artifact(id_, path):
    return {"id": id_, "statement": id_, "required": True, "kind": "artifact",
            "independence": "machine", "evidence": {"path": path, "expect": {"exists": True}}}


def _manual(id_="manual-result", statement="由我核对结果"):
    return {"id": id_, "statement": statement, "required": True, "kind": "manual",
            "evidence": {}, "independence": "user_attested"}


def _model_goal(basis, *, criteria=None):
    return _tool("goal.create", objective=OBJECTIVE, basis=basis,
                 criteria=list(criteria or [_manual()]))


def _send(panel, text):
    panel.set_input_text(text)
    panel.send_message()


def _published_model_texts(client) -> str:
    """harness 事件库已发布的模型回复/工具调用文本（落库事实，不随 last_view 被下一回合冲掉）。"""
    import json
    import sqlite3
    from contextlib import closing

    from pet.assistant.memory_turn_refs import open_readonly

    facts = getattr(getattr(client, "hello", None), "instance_facts", None)
    root = str(getattr(facts, "store_root", "") or "")
    if not root:
        return ""
    db, _problem = open_readonly(root)
    if db is None:
        return ""
    try:
        with closing(db):
            rows = db.execute(
                "SELECT envelope FROM events WHERE category = 'model_message' "
                "AND published_at IS NOT NULL AND json_valid(envelope)"
            ).fetchall()
        chunks = []
        for (raw,) in rows:
            try:
                envelope = json.loads(raw)
            except (TypeError, ValueError):
                continue
            payload = envelope.get("payload") if isinstance(envelope, dict) else None
            if isinstance(payload, dict):
                chunks.append(json.dumps(payload, ensure_ascii=False))
        return "\n".join(chunks)
    except sqlite3.Error:
        return ""


def _labels(panel):
    return [label.text() for label in panel.goal_conversation_card.findChildren(QLabel)
            if label.isVisible()]


def _button(panel, text):
    return next((b for b in panel.goal_conversation_card.findChildren(QPushButton)
                 if b.isVisible() and b.isEnabled() and b.text() == text), None)


def _create_goal(panel, lane, *, limit, extra_criteria=()):
    _send(panel, "开始")
    assert _pump(lambda: lane.last_view and not panel._busy, 15)
    client = lane.assistant().client()
    criteria = [_artifact("still-missing", "missing.txt"), *extra_criteria]
    goal = client.call("goal.create", {
        "objective": OBJECTIVE, "confirmedBy": "user_clicked_continue_until_done",
        "mutationId": "create", "acceptance": {"mode": "all", "criteria": criteria},
        "budget": {"maxContinuations": limit},
    })
    assert goal["accepted"], goal
    panel.goal_conversation_card.refresh()
    assert _pump(lambda: _button(panel, "展开判据"), 10)
    _button(panel, "展开判据").click()
    return client, goal["goalId"]


def _manual_start(panel, lane, *, limit=25, extra_criteria=()):
    client, goal_id = _create_goal(panel, lane, limit=limit, extra_criteria=extra_criteria)
    _button(panel, "继续").click()
    assert lane.turn is not None, panel.state_text()
    return client, goal_id


def _read(client, goal_id):
    return client.call("goal.read", {"goalId": goal_id})


def _goal(client, budget=20):
    found = []

    def ready():
        if not found:
            found.extend(client.call("goal.list", {})["goals"])
        return bool(found)

    assert _pump(ready, budget), "模型建的目标没有出现在列表里"
    return found[0]


def _decision_done(panel, budget=20):
    """等到自动续作这一次判定真正走完（绑定读、目标读都没有在手）。"""
    controller = panel.goal_autocontinue
    return _pump(lambda: controller._discovering is None and controller._pending is None
                 and not controller._discovery_queue and not controller._deferred, budget)


def _count_goal_submissions(monkeypatch):
    attempts = []
    original = harness_session.HarnessTurn.submit

    def capture(turn):
        submission = getattr(turn, "submission", None)
        payload = getattr(submission, "payload", None) or {}
        if payload.get("goalContinuation"):
            attempts.append(payload["goalContinuation"]["goalId"])
        return original(turn)

    monkeypatch.setattr(harness_session.HarnessTurn, "submit", capture)
    return attempts


def test_goal_update_results_bind_only_by_their_own_blob():
    """`goal.update` 不写 basis/lastTurn：绑定只能来自这一次工具结果的 blob。"""
    from pet.assistant.goal_continue import goal_ids_in_tool_results

    class FakeClient:
        def __init__(self):
            self.reads = []

        def read_blob_text(self, digest):
            self.reads.append(digest)
            return {
                "update": '{"goalId":"goal:model-1","status":"active"}',
                "noise": "not json",
            }.get(digest, "{}")

    client = FakeClient()
    assert goal_ids_in_tool_results(client, ["update", "update"]) == ("goal:model-1",)
    assert client.reads == ["update"]
    for digest in ("noise", "missing"):
        with pytest.raises(ValueError):
            goal_ids_in_tool_results(client, [digest])
