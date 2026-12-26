# -*- coding: utf-8 -*-
"""后台目标的调度器触发面：窗口键规则、错过后只投一次、投递适配器不阻塞 tick。"""

from __future__ import annotations

import threading
from datetime import datetime, timedelta, timezone

import pytest

from pet.scheduler import engine, harness_action


PLANNED = "2026-11-16T10:00:00+00:00"


class Spawn:
    """同步 spawn：用例要确定性地看到"投递完成"这件事。"""

    def __init__(self) -> None:
        self.names: list[str] = []

    def __call__(self, name, target) -> None:
        self.names.append(name)
        target()


class Decision:
    def __init__(self, planned_utc: str) -> None:
        self.task_id = "task:1"
        self.key = "occ:1"
        self.planned_utc = planned_utc
        self.dispatch = "goal"
        self.late_s = 0


def report_of(action, task, decision):
    seen = {}
    action.dispatch(task, decision, on_done=lambda report: seen.setdefault("report", report))
    return seen["report"]


def test_window_key_is_stable_and_has_no_colon():
    key = harness_action.window_key(PLANNED)
    assert key == "2026-11-16T10-00"
    # 同一计划时刻，随便怎么重算都是同一个键
    assert harness_action.window_key(datetime(2026, 11, 16, 10, 0, tzinfo=timezone.utc)) == key
    assert ":" not in key, "key 会进 submissionId，第二个冒号就是第二个 id"


def test_window_key_follows_the_plan_not_the_delivery_time():
    late = datetime(2026, 11, 16, 13, 30, tzinfo=timezone.utc)
    assert harness_action.window_key(PLANNED) == "2026-11-16T10-00"
    assert harness_action.window_key(late) != "2026-11-16T10-00"


def test_missed_windows_collapse_to_the_latest_one():
    planned = [
        "2026-11-16T08:00:00+00:00",
        "2026-11-16T09:00:00+00:00",
        "2026-11-16T10:00:00+00:00",
    ]
    now = datetime(2026, 11, 16, 12, 0, tzinfo=timezone.utc)
    assert harness_action.latest_window(planned, now=now) == "2026-11-16T10-00"
    # 未来的窗口不算错过
    assert (
        harness_action.latest_window(
            planned + ["2026-11-16T13:00:00+00:00"], now=now
        )
        == "2026-11-16T10-00"
    )
    assert harness_action.latest_window([], now=now) == ""


def test_dispatch_delivers_the_planned_window_once():
    calls = []
    action = harness_action.HarnessGoalAction(
        lambda goal_id, window, timeout_s: calls.append((goal_id, window, timeout_s))
        or (True, "ok", "accepted"),
        spawn=Spawn(),
    )
    report = report_of(action, {"goal_id": "goal:one"}, Decision(PLANNED))
    assert calls == [("goal:one", "2026-11-16T10-00", harness_action.SUBMIT_WAIT_S)]
    assert report.status == engine.END_DELIVERED
    assert report.code == "ok"


def test_a_refused_delivery_is_a_failure_not_a_silent_success():
    action = harness_action.HarnessGoalAction(
        lambda goal_id, window, timeout_s: (False, "goal_paused", "the goal is not active"),
        spawn=Spawn(),
    )
    report = report_of(action, {"goal_id": "goal:one"}, Decision(PLANNED))
    assert report.status == engine.END_FAILED
    assert report.code == "goal_submit_failed"
    assert report.detail == "goal_paused"


def test_a_submit_that_raises_without_write_evidence_is_conservative_unknown():
    def boom(goal_id, window, timeout_s):
        raise RuntimeError("the pipe closed")

    action = harness_action.HarnessGoalAction(boom, spawn=Spawn())
    report = report_of(action, {"goal_id": "goal:one"}, Decision(PLANNED))
    assert report.status == engine.END_UNKNOWN
    assert report.code == engine.GOAL_OUTCOME_UNKNOWN
    assert report.detail == "RuntimeError"


def test_a_structured_prewrite_failure_is_failed_not_unknown():
    from pet.harness_client.client import SubmitNotSent

    def not_sent(goal_id, window, timeout_s):
        raise SubmitNotSent("client is closed before transport.write")

    action = harness_action.HarnessGoalAction(not_sent, spawn=Spawn())
    report = report_of(action, {"goal_id": "goal:one"}, Decision(PLANNED))
    assert report.status == engine.END_FAILED
    assert report.code == "goal_submit_error"
    assert report.detail == "SubmitNotSent"


def test_an_explicit_rpc_rejection_is_failed_not_unknown():
    from pet.harness_client.errors import HarnessRpcError

    def rejected(goal_id, window, timeout_s):
        raise HarnessRpcError(-32602, "invalid_params", "goal is not active")

    action = harness_action.HarnessGoalAction(rejected, spawn=Spawn())
    report = report_of(action, {"goal_id": "goal:one"}, Decision(PLANNED))
    assert report.status == engine.END_FAILED
    assert report.code == "goal_submit_error"
    assert report.detail == "HarnessRpcError"


def test_a_post_write_timeout_is_outcome_unknown_with_a_goal_only_code():
    from pet.harness_client.errors import HarnessTimeout

    def timeout(goal_id, window, timeout_s):
        raise HarnessTimeout("goal.submitWindow did not answer in time")

    action = harness_action.HarnessGoalAction(timeout, spawn=Spawn())
    report = report_of(action, {"goal_id": "goal:one"}, Decision(PLANNED))
    assert report.status == engine.END_UNKNOWN
    assert report.code == engine.GOAL_OUTCOME_UNKNOWN
    assert report.detail == "HarnessTimeout"


def test_a_post_write_transport_close_is_outcome_unknown_with_a_goal_only_code():
    from pet.harness_client.errors import HarnessTransportClosed

    def closed(goal_id, window, timeout_s):
        raise HarnessTransportClosed("the harness closed the connection")

    action = harness_action.HarnessGoalAction(closed, spawn=Spawn())
    report = report_of(action, {"goal_id": "goal:one"}, Decision(PLANNED))
    assert report.status == engine.END_UNKNOWN
    assert report.code == engine.GOAL_OUTCOME_UNKNOWN
    assert report.detail == "HarnessTransportClosed"


def test_a_task_without_a_goal_is_refused_before_any_rpc():
    called = []
    action = harness_action.HarnessGoalAction(
        lambda *args, **kwargs: called.append(args) or (True, "ok", ""),
        spawn=Spawn(),
    )
    report = report_of(action, {}, Decision(PLANNED))
    assert report.status == engine.END_FAILED
    assert report.code == "goal_unavailable"
    assert called == [], "没有目标就不该发一次 RPC"


def test_dispatch_returns_before_the_submit_finishes():
    """调度器线程不许等 RPC：dispatch 必须立刻返回，结局经 on_done 回来。"""
    gate = threading.Event()
    done = threading.Event()
    seen = {}

    def spawn(name, target):
        assert name == "scheduler-goal"
        threading.Thread(target=target, name=name, daemon=True).start()

    def submit(goal_id, window, timeout_s):
        gate.wait(5)
        return True, "ok", ""

    action = harness_action.HarnessGoalAction(submit, spawn=spawn)

    def on_done(report):
        seen["report"] = report
        done.set()

    action.dispatch({"goal_id": "goal:one"}, Decision(PLANNED), on_done=on_done)
    assert "report" not in seen, "dispatch 不许在调用线程里等投递"
    gate.set()
    assert done.wait(5)
    assert seen["report"].status == engine.END_DELIVERED


def test_windows_since_lists_missed_windows_without_the_future():
    now = datetime(2026, 11, 16, 12, 0, tzinfo=timezone.utc)
    missed = harness_action.windows_since(
        "2026-11-16T10-00", now=now, period_s=60 * 60
    )
    assert missed == ["2026-11-16T11-00", "2026-11-16T12-00"]
    assert (
        harness_action.windows_since("2026-11-16T12-00", now=now, period_s=60 * 60) == []
    )
