# -*- coding: utf-8 -*-
"""第四种动作类（`goal`）：后台目标的推进接进调度器的唯一时钟。

W18 只落了适配器（`pet/scheduler/harness_action.py`）与 Rust 侧接收方
（`Harness::submit_goal_window`），四处分支没动——于是"按点自动推进"在树上不存在，
只有显式点「持续做至完成」有用。这份测试钉的正是那四处：

    policy   动作 → 行（A3）/ 分级（L1）/ 文案
    model    创建期校验（只许 `{class, goal_id}`，id 形状在创建期就收）
    engine   到期判定 → `dispatch == "goal"`（与"跑工具"分开的两个派发器）
    service  派发到 `HarnessGoalAction`，结局走既有的 `ActionReport` 通道

以及两条不许退的边界：没有投递口时**记失败**（不假装投过），人不在时**跳过**。
"""
from __future__ import annotations

import pytest

from datetime import datetime, timezone

from pet.scheduler import actions, engine, harness_action, model, policy, store, timeline

GOAL_ACTION = {"class": policy.ACTION_GOAL, "goal_id": "goal-abc123"}


# ---------------------------------------------------------------------------
# policy: 行 / 分级 / 文案
# ---------------------------------------------------------------------------


def test_a_goal_action_is_a_write_row_not_a_silent_one():
    """目标推进会买一个回合（会写文件），所以它不能静默：A3，不是 A2。"""
    assert policy.action_row(GOAL_ACTION) == policy.ROW_TOOL_WRITE
    assert policy.is_silent_eligible(GOAL_ACTION) is False
    assert policy.requires_presence(GOAL_ACTION) is True
    assert policy.catchup_default(GOAL_ACTION) == policy.CATCHUP_NONE
    assert policy.effective_tier(GOAL_ACTION) == int(policy.L1)


def test_the_fourth_class_is_declared_and_described():
    assert policy.ACTION_GOAL in policy.ACTION_CLASSES
    assert policy.human_action(GOAL_ACTION) == "推进后台目标 goal-abc123"
    # 确认卡的分级行来自行而不是类：A3 的句子对目标推进同样成立（到点直接做，不弹确认）。
    assert policy.row_label(policy.action_row(GOAL_ACTION)) == policy.row_label(
        policy.ROW_TOOL_WRITE
    )


# ---------------------------------------------------------------------------
# model: 创建期校验
# ---------------------------------------------------------------------------


def test_a_goal_action_carries_only_an_id_and_is_accepted():
    assert model._validate_action(GOAL_ACTION) is None
    # 生产目标 id 是 `goal:<16 hex>`（Rust `goals::rpc::create`）：**带一个命名空间冒号**。
    # 这个形状必须收，否则"按计划自动推进"永远建不出来（W39 记录过的缺陷：整串被按
    # `submissionId` 的字符集卡死 → 每一个真实目标 id 都在创建期 `schema_invalid`）。
    assert model._validate_action({"class": policy.ACTION_GOAL, "goal_id": "goal:9f3a1b2c3d4e5f60"}) is None


@pytest.mark.parametrize(
    "action",
    [
        {"class": policy.ACTION_GOAL},
        {"class": policy.ACTION_GOAL, "goal_id": ""},
        {"class": policy.ACTION_GOAL, "goal_id": "  "},
        {"class": policy.ACTION_GOAL, "goal_id": 7},
        # 目标正文不属于任务定义：任务文件是明文落盘的。
        {"class": policy.ACTION_GOAL, "goal_id": "g1", "objective": "写一篇 5000 字"},
        # 形状在创建期就收：冒号**至多一个**（Rust 侧 `suffix()` 只剥第一个冒号之前的部分，
        # 再多的冒号会原样留在 submissionId 的尾段里）。
        {"class": policy.ACTION_GOAL, "goal_id": "g1:2:3"},
        {"class": policy.ACTION_GOAL, "goal_id": "goal:"},
        {"class": policy.ACTION_GOAL, "goal_id": "goal:a b"},
        {"class": policy.ACTION_GOAL, "goal_id": "g" * (model.MAX_GOAL_ID_CHARS + 1)},
    ],
)
def test_a_bad_goal_action_is_refused_at_creation(action):
    assert model._validate_action(action) == model.REJECT_SCHEMA_INVALID


# ---------------------------------------------------------------------------
# engine: 到期判定
# ---------------------------------------------------------------------------


def _task(action, *, catchup=policy.CATCHUP_NONE):
    return {
        "task_id": "t1",
        "state": model.STATE_ENABLED,
        "action": action,
        "catchup": catchup,
        "allow_absent_egress": False,
    }


class _Presence:
    quiet = False
    suspended = False
    idle_s = 0.0
    idle_cap_s = 0
    surface = True


class _Absent(_Presence):
    idle_s = 9999.0
    idle_cap_s = 60


def test_a_due_goal_is_dispatched_to_the_goal_action():
    status, code, dispatch, detail = engine._due_decision_hint(
        _task(GOAL_ACTION), GOAL_ACTION, _Presence(),
        late_s=0, catchup=policy.CATCHUP_NONE, grace_s=0, catchup_slack_s=60,
    )
    assert dispatch == engine.DECISION_DISPATCH_GOAL, (status, code, dispatch, detail)
    assert code == ""


def test_a_goal_tool_and_exec_still_dispatch_differently():
    """三种副作用动作 → 三个不同的派发器；混成一个就等于"哪条都不会真的跑"。"""
    tool = {"class": policy.ACTION_TOOL, "tool": "fs_write", "args": {"path": "a", "content": "b"}}
    assert engine._due_decision_hint(
        _task(tool), tool, _Presence(), late_s=0, catchup=policy.CATCHUP_NONE,
        grace_s=0, catchup_slack_s=60,
    )[2] == engine.DECISION_DISPATCH_TOOL
    assert engine._due_decision_hint(
        _task(GOAL_ACTION), GOAL_ACTION, _Presence(), late_s=0, catchup=policy.CATCHUP_NONE,
        grace_s=0, catchup_slack_s=60,
    )[2] == engine.DECISION_DISPATCH_GOAL


def test_an_absent_user_skips_a_goal_before_it_is_dispatched():
    status, code, dispatch, _ = engine._due_decision_hint(
        _task(GOAL_ACTION), GOAL_ACTION, _Absent(),
        late_s=0, catchup=policy.CATCHUP_NONE, grace_s=0, catchup_slack_s=60,
    )
    assert (status, code, dispatch) == (engine.END_SKIPPED, "absent", "")


# ---------------------------------------------------------------------------
# service: 派发与结局
# ---------------------------------------------------------------------------


class _RecordingSubmit:
    """替代 RPC：记下每次投递的参数，并给出 harness 形状的回执。"""

    def __init__(self, result=(True, "ok", "")):
        self.calls = []
        self.result = result

    def __call__(self, goal_id, window, *, timeout_s=30.0):
        self.calls.append((goal_id, window, timeout_s))
        return self.result


def _service(tmp_path, submit):
    """一个只装第四类动作的服务：`goal` 不需要 GUI、不需要工具面。"""
    from pet.scheduler.service import SchedulerService

    return SchedulerService(
        config_dir=tmp_path,
        store_override=store.SchedulerStore(tmp_path, "instance-a"),
        goal_submit=submit,
        # 同步执行：测试不许等线程，也不许靠 sleep 判时序。
        spawn=lambda name, target: target(),
    )


def _decision(planned="2026-11-16T10:00:00Z"):
    return engine.Decision(
        task_id="t1",
        key="occ-1",
        planned_utc=planned,
        status=engine.END_EXECUTED,
        code="",
        dispatch=engine.DECISION_DISPATCH_GOAL,
        late_s=0,
    )


def test_the_service_dispatches_a_goal_through_the_adapter_and_records_the_outcome(tmp_path):
    submitted = _RecordingSubmit()
    service = _service(tmp_path, submitted)
    finished = []
    original = service._finish_occurrence

    def _capture(key, report):
        finished.append((key, report))
        return original(key, report)

    service._finish_occurrence = _capture
    service._dispatch_occurrence(
        _task(GOAL_ACTION), _decision(), datetime(2026, 11, 16, 10, 0, tzinfo=timezone.utc), None
    )
    assert submitted.calls, "the goal action must actually be dispatched"
    goal_id, window, _timeout = submitted.calls[0]
    assert goal_id == "goal-abc123"
    # 窗口键由**计划时刻**算出，且没有冒号（它要进 submissionId）。
    assert window == harness_action.window_key("2026-11-16T10:00:00Z")
    assert ":" not in window
    # 结局走的是既有的那一条通道（worker → ActionReport → 调度器线程），不是新账。
    assert finished, "the occurrence must be closed through the shared report path"
    key, report = finished[0]
    assert key == "occ-1"
    assert (report.status, report.code) == (engine.END_DELIVERED, "ok")


def test_without_a_submit_provider_a_goal_occurrence_fails_instead_of_pretending(
    tmp_path,
):
    service = _service(tmp_path, None)
    finished = []
    original = service._finish_occurrence

    def _capture(key, report):
        finished.append((key, report))
        return original(key, report)

    service._finish_occurrence = _capture
    service._dispatch_occurrence(
        _task(GOAL_ACTION), _decision(), datetime(2026, 11, 16, 10, 0, tzinfo=timezone.utc), None
    )
    assert finished, "an unavailable capability must produce a terminal report"
    key, report = finished[0]
    assert key == "occ-1"
    assert report.status == engine.END_FAILED
    assert report.code == "goal_unavailable"
    assert report.detail == "no_submit_provider"


def test_the_audit_accepts_the_fourth_dispatch_kind():
    """`occurrence_dispatched` 的 dispatch_kind 是封闭集合；漏一个就是每次派发都炸审计。"""
    from pet.scheduler import audit

    assert engine.DECISION_DISPATCH_GOAL in audit.DISPATCH_KINDS


def test_every_goal_failure_report_is_a_valid_audit_terminal():
    """动作层真实产出的每种目标失败结局都必须能落 `occurrence_end` 审计。"""
    from pet.scheduler import audit

    seen = {}

    def run(submit=None, task=None):
        action = harness_action.HarnessGoalAction(
            submit or (lambda goal_id, window, timeout_s: (True, "ok", "")),
            spawn=lambda name, target: target(),
        )
        action.dispatch(
            task if task is not None else {"goal_id": "goal-abc123"},
            _decision(),
            on_done=lambda report: seen.setdefault("report", report),
        )
        return seen.pop("report")

    from pet.harness_client.errors import HarnessRpcError, HarnessTimeout, HarnessTransportClosed

    def reject(goal_id, window, timeout_s):
        raise HarnessRpcError(-32602, "invalid_params", "goal is not active")

    def timeout(goal_id, window, timeout_s):
        raise HarnessTimeout("goal.submitWindow did not answer in time")

    def closed(goal_id, window, timeout_s):
        raise HarnessTransportClosed("the harness closed the connection")

    reports = [
        run(task={}),
        run(submit=lambda goal_id, window, timeout_s: (False, "goal_not_active", "")),
        run(submit=reject),
        run(submit=timeout),
        run(submit=closed),
        run(),
    ]
    assert {(report.status, report.code) for report in reports} == {
        (engine.END_FAILED, "goal_unavailable"),
        (engine.END_FAILED, "goal_submit_failed"),
        (engine.END_FAILED, "goal_submit_error"),
        (engine.END_UNKNOWN, "goal_outcome_unknown"),
        (engine.END_DELIVERED, "ok"),
    }
    for report in reports:
        assert engine.is_valid_terminal(report.status, report.code)
        record = audit.build_event(
            audit.EVENT_OCCURRENCE_END,
            occurrence_key="occ-1",
            status=report.status,
            code=report.code,
            detail=report.detail or None,
        )
        assert (record["status"], record["code"]) == (report.status, report.code)
