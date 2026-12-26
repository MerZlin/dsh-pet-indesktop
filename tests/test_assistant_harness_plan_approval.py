from __future__ import annotations

import json
import os
import sqlite3
from contextlib import closing

import pytest

from pet.assistant import harness_lane, harness_session, plan_mode
from pet.assistant.panel import APPROVED_PLAN_INSTRUCTION, AssistantPanel
from pet.config import Config
from tests.test_assistant_harness_panel import _pump
from tests.test_assistant_panel import _FakeService, _pump_deferred
from tests.test_harness_client_support import harness_binary, isolated, write_script

pytestmark = pytest.mark.skipif(harness_binary() is None, reason="pet-harness is not built")

V1 = ("读取现有说明",)
V2 = (
    "核对目录清单",
    "记录未确认的事项",
    "逐项核对输入与输出。" * 22,
    "记下每项尚缺的证据。" * 22,
    "同原始记录复核差异。" * 22,
)
REPLY = "已开始核对；没有独立验证结果。"


def _plan_update(steps):
    return {
        "finishReason": "tool_use",
        "toolCalls": [{"name": "plan.update", "arguments": {"items": [
            {"id": str(i), "text": step, "status": "pending"}
            for i, step in enumerate(steps, 1)
        ]}}],
    }


def _reply(text):
    return {"text": text, "finishReason": "stop"}


@pytest.fixture
def open_planning_panel(tmp_path, monkeypatch):
    monkeypatch.delenv(harness_session.ENGINE_ENV, raising=False)
    with isolated(tmp_path):
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        root = tmp_path / "harness"
        cfg = Config(base=tmp_path / "config")
        panel = None
        expected_engine = harness_session.ENGINE_PIPE
        if os.name != "nt":
            expected_engine = harness_session.ENGINE_STDIO
            cfg.set("assistant_harness_engine", expected_engine)
        assert harness_session.engine_mode(cfg) == expected_engine
        cfg.set("assistant_harness_root", str(root))
        cfg.set("assistant_harness_verify", "off")
        cfg.set("assistant_harness_approval", "allow")
        cfg.set("chat_agent_write_root", str(workspace))
        try:
            def open_panel(turns):
                nonlocal panel
                cfg.set("assistant_harness_script", str(write_script(tmp_path, turns)))
                assert cfg.save()
                service = _FakeService()
                panel = AssistantPanel(cfg, service=service)
                panel.toggle_plan_mode()
                assert panel.plan_state() == plan_mode.STATE_PLANNING
                lane = harness_lane.lane_for(panel)
                assert _pump(lambda: lane.assistant() is not None, 20), panel.state_text()
                return panel, service, cfg, lane, root

            yield open_panel
        finally:
            if panel is not None:
                harness_lane.close_lane(panel)
                panel.deleteLater()
                _pump_deferred()


def _send_and_wait(panel, lane, text, reply):
    panel.set_input_text(text)
    panel.send_message()
    assert _pump(lambda: lane.turn is None and lane.last_view is not None
                 and lane.last_view.is_terminal and lane.last_view.body == reply, 20), (
        panel.state_text(), lane.last_view, lane.fault,
    )
    return lane.last_view


def _assert_harness_execution(panel, service, lane, root, planning, approved_steps):
    card = panel.plan_card()
    card.approve_button.click()
    assert not service.sent, "approved execution was dispatched to legacy ChatService"
    assert lane.turn is not None, panel.state_text()
    submitted = lane.turn.submission.payload
    assert "planMode" not in submitted
    system = submitted["context"]["system"]
    assert "计划已获用户批准" in system
    assert all(step in system for step in approved_steps)
    if approved_steps == V2:
        assert V1[0] not in system
    assert _pump(lambda: lane.turn is None and lane.last_view is not None
                 and lane.last_view.is_terminal and lane.last_view.body == REPLY, 20), panel.state_text()
    execution = lane.last_view
    assert execution.turn_id != planning.turn_id
    assert (execution.session_id, execution.branch_id) == (planning.session_id, planning.branch_id)
    assert execution.terminal_state == "delivered_unverified"

    with closing(sqlite3.connect(root / "harness.sqlite3")) as db:
        rows = [json.loads(row[0]) for row in db.execute(
            "SELECT envelope FROM events WHERE session_id = ? AND turn_id IN (?, ?) ORDER BY row_id",
            (planning.session_id, planning.turn_id, execution.turn_id),
        )]
    assert any(row["category"] == "tool_call" and row["payload"]["toolName"] == "plan.update"
               and row["identity"]["turnId"] == planning.turn_id for row in rows)
    emitted = [row for row in rows if row["identity"]["turnId"] == execution.turn_id]
    assert {row["category"] for row in emitted} >= {"user_intent", "model_message", "turn_terminal"}
    assert {row["identity"]["branchId"] for row in emitted} == {planning.branch_id}
    intent, = [row["payload"] for row in emitted if row["category"] == "user_intent"]
    content = lane.assistant().client().read_blob_text(intent["contentRef"]["digest"])
    assert APPROVED_PLAN_INSTRUCTION in content


def test_approved_execution_is_recorded_on_the_planning_branch(open_planning_panel):
    panel, service, cfg, lane, root = open_planning_panel([
        _plan_update(V1), _reply("第一版待批准。"), _reply(REPLY),
    ])
    planning = _send_and_wait(panel, lane, "请先拟一份计划。", "第一版待批准。")
    assert "第 1 版" in panel.plan_card().text()
    _assert_harness_execution(panel, service, lane, root, planning, V1)
    stored = plan_mode.snapshot(cfg, panel.current_session_id())
    assert (stored.state, stored.status, stored.revision, stored.steps) == (
        plan_mode.STATE_EXECUTING, plan_mode.STATUS_APPROVED, 1, V1,
    )


def test_awaiting_plan_update_changes_the_version_that_can_be_approved(open_planning_panel):
    panel, service, cfg, lane, root = open_planning_panel([
        _plan_update(V1), _reply("第一版待批准。"),
        _plan_update(V2), _reply("第二版待批准。"),
        _reply("只是澄清，不改计划。"), _reply(REPLY),
    ])
    _send_and_wait(panel, lane, "请先拟一份计划。", "第一版待批准。")
    sid = panel.current_session_id()
    assert "第 1 版" in panel.plan_card().text()
    planning = _send_and_wait(panel, lane, "请修订这份计划。", "第二版待批准。")
    stored = plan_mode.snapshot(cfg, sid)
    assert (stored.state, stored.revision, stored.steps) == (plan_mode.STATE_AWAITING_APPROVAL, 2, V2)
    assert "第 2 版" in panel.plan_card().text()
    assert all(step in panel.plan_card().text() for step in V2)
    _send_and_wait(panel, lane, "请只澄清，不再修改。", "只是澄清，不改计划。")
    assert plan_mode.snapshot(cfg, sid).revision == 2
    _assert_harness_execution(panel, service, lane, root, planning, V2)
    stored = plan_mode.snapshot(cfg, sid)
    assert (stored.state, stored.status, stored.revision, stored.steps) == (
        plan_mode.STATE_EXECUTING, plan_mode.STATUS_APPROVED, 2, V2,
    )
