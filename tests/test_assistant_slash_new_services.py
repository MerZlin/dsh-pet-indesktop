# -*- coding: utf-8 -*-
"""新斜杠命令的服务层（Qt-free）：声明、locale、compact、fork/rewind、goal。"""
from __future__ import annotations

from copy import deepcopy
from types import SimpleNamespace

import pytest

from pet.assistant import command_center as center_mod
from pet.assistant import commands as commands_mod
from pet.assistant import goal_conversation, goal_conversation_card
from pet.assistant.goal_page import AUTHORISING_GESTURE
from pet.assistant.message_recall import RecallOutcome, STATUS_OK, STATUS_REFUSED


# ------------------------------------------------------------------ 声明/禁用/帮助


def test_expert_and_workflow_are_declared_but_disabled_by_the_same_reason():
    idle = commands_mod.CommandState()
    for name in ("expert", "workflow"):
        spec = commands_mod.DEFAULT_REGISTRY.get(name)
        assert spec is not None
        assert spec.available(idle) == commands_mod.RUNTIME_DISABLED_REASON
        assert spec.available(commands_mod.CommandState(busy=True)) == (
            commands_mod.RUNTIME_DISABLED_REASON)
    help_text = commands_mod.render_help()
    assert help_text.count(commands_mod.RUNTIME_DISABLED_REASON) >= 2
    assert commands_mod.RUNTIME_DISABLED_REASON in commands_mod.render_help(name="expert")
    assert commands_mod.RUNTIME_DISABLED_REASON in commands_mod.render_help(name="workflow")


def test_locale_reports_effective_and_refuses_unsupported_without_side_effects():
    assert center_mod.effective_locale() == "zh-CN"
    current = center_mod.command_locale("")
    assert "zh-CN" in current and "仅支持" in current
    assert "zh-CN" in center_mod.command_locale("zh-cn")
    for unsupported in ("en-US", "auto", "fr-FR"):
        said = center_mod.command_locale(unsupported)
        assert "不支持" in said and "zh-CN" in said
        assert "未改动" in said or "未写入" in said


# ------------------------------------------------------------------ compact 结果映射


def _result(status, **extra):
    values = {"status": status, "summary_source": "", "sequence": None, "detail": ""}
    values.update(extra)
    return SimpleNamespace(**values)


def test_compact_outcome_maps_every_status_and_errors():
    text, kind = center_mod.compact_outcome({
        "kind": "result",
        "result": _result("completed", summary_source="model", sequence=4),
    })
    assert kind == "" and "已压缩当前会话" in text and "模型摘要" in text and "4" in text

    text, kind = center_mod.compact_outcome({
        "kind": "result",
        "result": _result("empty", detail="there is no legal earlier boundary to compact yet"),
    })
    assert kind == "" and "没有可压缩的内容" in text and "边界" in text

    text, kind = center_mod.compact_outcome({
        "kind": "result", "result": _result("alreadyRunning")})
    assert kind == "" and "已经在压缩中" in text and "没有排队" in text

    text, kind = center_mod.compact_outcome({
        "kind": "result", "result": _result("cancelled")})
    assert kind == "" and "已取消" in text and "没有写入" in text

    busy, kind = center_mod.compact_outcome({
        "kind": "rpc_error", "code": -32002, "name": "protocol_violation",
        "message": "busy", "data": {"runningTurnId": "turn:x"},
    })
    assert kind == "failed" and "没有排队" in busy and "还在运行" in busy

    branch, kind = center_mod.compact_outcome({
        "kind": "rpc_error", "code": -32602, "name": "invalid_params",
        "message": "branch required", "data": {"reason": "branch_required"},
    })
    assert kind == "failed" and "多个分支" in branch

    unsupported, kind = center_mod.compact_outcome({
        "kind": "rpc_error", "code": -32601, "name": "method_not_found",
        "message": "missing", "data": {},
    })
    assert kind == "failed" and "不支持" in unsupported


# ------------------------------------------------------------------ fork / rewind


class _FakePanel:
    def __init__(self, config=None):
        self.config = config or SimpleNamespace(get=lambda key, default=None: "pipe")

    def _rewind_for(self, turn_id):
        raise AssertionError("checkpoint id must not touch rewind")


def test_fork_checkpoint_id_is_explicitly_unavailable_and_does_no_call(monkeypatch):
    from pet.assistant import message_recall

    called = []
    monkeypatch.setattr(message_recall, "recall_message",
                        lambda *a, **k: called.append((a, k)))
    monkeypatch.setattr(message_recall, "recall_old_engine",
                        lambda *a, **k: called.append((a, k)))
    panel = _FakePanel()
    said = center_mod.command_fork(panel, "checkpoint_abc")
    assert "没有工作区 checkpoint" in said and "checkpoint id" in said
    assert "不可用" in said
    assert called == []


def test_fork_latest_uses_branch_recall_and_distinguishes_from_checkpoint(monkeypatch):
    from pet.assistant import message_recall

    intent = SimpleNamespace(turn_id="turn:7", event_id="event:7")
    lane = SimpleNamespace(
        recall_intents=lambda: (SimpleNamespace(turn_id="turn:6", event_id="event:6"), intent),
        harness_session_id=lambda: "session:abc",
    )
    panel = _FakePanel()
    panel._harness_lane = lane
    seen = {}

    def fake_recall(panel_arg, **kwargs):
        seen["panel"] = panel_arg
        seen.update(kwargs)
        return RecallOutcome(STATUS_OK, turn_id="turn:7", branch_id="branch:new")

    monkeypatch.setattr(message_recall, "recall_message", fake_recall)
    said = center_mod.command_fork(panel, "latest")
    assert seen["panel"] is panel
    assert seen["turn_id"] == "turn:7"
    assert seen["anchor_event_id"] == "event:7"
    assert seen["session_id"] == "session:abc"
    assert seen["bound_intent"] is intent
    assert "分支召回" in said and "不是工作区 checkpoint" in said
    assert "没有回滚" in said


def test_rewind_status_is_read_only_and_never_calls_undo(monkeypatch):
    sink = SimpleNamespace(
        changes=lambda: (SimpleNamespace(path="a.txt", restorable=True, reason=""),
                         SimpleNamespace(path="b.txt", restorable=False, reason="文件已变动")),
        restore=lambda: (_ for _ in ()).throw(AssertionError("rewind must stay read-only")),
    )
    panel = _FakePanel()
    panel._undo_target_turn = lambda: "turn:1"
    panel._rewind_for = lambda turn_id: sink
    panel.undo_turn = lambda *a, **k: (_ for _ in ()).throw(AssertionError("no /undo"))
    said = center_mod.command_rewind(panel, "")
    assert "没有工作区 checkpoint" in said
    assert "a.txt" in said and "只读查看" in said and "/undo" in said
    latest = center_mod.command_rewind(panel, "latest")
    assert "只读查看" in latest and "/undo" in latest


def test_rewind_checkpoint_id_is_explicitly_unavailable():
    panel = _FakePanel()
    said = center_mod.command_rewind(panel, "checkpoint_abc")
    assert "没有工作区 checkpoint" in said and "checkpoint id" in said
    assert "不可用" in said and "/undo" in said


# ------------------------------------------------------------------ /goal


class _GoalConnection:
    def __init__(self):
        self.calls = []
        self.goals = [{
            "goalId": "goal:one",
            "objective": "写季度报告",
            "status": "active",
            "storedRevision": 2,
            "nextAction": "continue",
            "acceptance": {"criteria": [
                {"id": "manual:1", "kind": "manual", "statement": "核对数字"},
            ]},
        }]

    def call(self, method, params=None):
        params = dict(params or {})
        self.calls.append((method, params))
        if method == "goal.list":
            return {"kind": "goal.list", "goals": deepcopy(self.goals)}
        if method in ("goal.pause", "goal.resume"):
            goal = next(item for item in self.goals if item["goalId"] == params["goalId"])
            assert params["expectedRevision"] == goal["storedRevision"]
            goal["status"] = "paused" if method == "goal.pause" else "active"
            goal["storedRevision"] += 1
            return {"kind": method, "accepted": True}
        if method == "goal.create":
            self.goals.append({
                "goalId": "goal:new",
                "objective": params["objective"],
                "status": "active",
                "storedRevision": 1,
                "acceptance": params["acceptance"],
            })
            return {"kind": "goal.create", "accepted": True, "goalId": "goal:new"}
        raise AssertionError(method)


class _GoalOwner:
    def __init__(self):
        self.refreshed = 0
        self.goal_action_history = _GoalHistory()
        self.goal_conversation_card = SimpleNamespace(refresh=self._refresh)
        self.goal_autocontinue = SimpleNamespace(reconsider=lambda: None,
                                                 pause_goal=lambda goal_id: None)

    def _refresh(self):
        self.refreshed += 1


class _GoalHistory:
    def __init__(self):
        self.bound = []
        self.finished = []

    def bind(self, call, identity, method, goal, args):
        self.bound.append((method, goal.goal_id, args))
        return call

    def finish(self, result):
        self.finished.append(result)
        return result


@pytest.fixture
def goal_env(monkeypatch):
    connection = _GoalConnection()
    monkeypatch.setattr(goal_conversation_card, "goal_connection",
                        lambda owner: connection)
    monkeypatch.setattr(goal_conversation, "_goal_attest_identity",
                        lambda owner, link: {"profileId": "profile:test"})
    return connection, _GoalOwner()


def test_goal_query_pause_resume_clear_use_goal_service_and_history(goal_env):
    connection, owner = goal_env
    said = goal_conversation.command_goal(owner, "")
    assert "写季度报告" in said and "写季度报告" and connection.calls == [("goal.list", {})]

    connection.calls.clear()
    paused = goal_conversation.command_goal(owner, "pause")
    assert "已暂停目标" in paused and "写季度报告" in paused
    assert [name for name, _ in connection.calls] == [
        "goal.list", "goal.pause", "goal.list",
    ]
    assert owner.goal_action_history.bound[-1][0] == "stop"
    assert owner.goal_action_history.finished

    connection.calls.clear()
    resumed = goal_conversation.command_goal(owner, "resume")
    assert "已恢复目标" in resumed
    assert [name for name, _ in connection.calls] == [
        "goal.list", "goal.resume", "goal.list",
    ]
    assert owner.goal_action_history.bound[-1][0] == "resume"

    connection.calls.clear()
    cleared = goal_conversation.command_goal(owner, "clear")
    assert "已暂停目标" in cleared
    assert "没有对应接口" in cleared and "不支持" in cleared
    assert [name for name, _ in connection.calls][:2] == ["goal.list", "goal.pause"]
    assert owner.refreshed >= 3


def test_goal_replace_and_objective_create_through_goal_create(goal_env):
    connection, owner = goal_env
    replaced = goal_conversation.command_goal(owner, "replace 写年度报告")
    methods = [name for name, _ in connection.calls]
    assert methods[:2] == ["goal.list", "goal.pause"]
    assert "goal.create" in methods
    create = next(params for name, params in connection.calls if name == "goal.create")
    assert create["objective"] == "写年度报告"
    assert create["confirmedBy"] == AUTHORISING_GESTURE
    assert "已替换目标" in replaced and "旧目标已暂停" in replaced
    assert "写年度报告" in goal_conversation.command_goal(owner, "")

    connection.calls.clear()
    objective = goal_conversation.command_goal(owner, "objective 另一个目标")
    assert "goal.create" in [name for name, _ in connection.calls]
    create = next(params for name, params in connection.calls if name == "goal.create")
    assert create["objective"] == "另一个目标"
    assert "已替换目标" in objective
    # 全程只发 goal.* RPC，不用模型/会话提交。
    assert {name for name, _ in connection.calls} <= {
        "goal.list", "goal.pause", "goal.resume", "goal.create",
    }


def test_goal_reports_ambiguity_instead_of_guessing(goal_env):
    connection, owner = goal_env
    connection.goals.append({
        "goalId": "goal:two", "objective": "另一件事", "status": "active",
        "storedRevision": 1, "acceptance": {"criteria": []},
    })
    said = goal_conversation.command_goal(owner, "pause")
    assert "多个可推进目标" in said and "goal:one" in said and "goal:two" in said
    assert "goal.pause" not in [name for name, _ in connection.calls]
