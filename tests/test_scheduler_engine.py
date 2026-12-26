# -*- coding: utf-8 -*-
"""v3 调度内核（纯函数）用例：S1 / S2 / S4 / S5 / S7 / S9 / S17 的判定面。

全部注入 `now` 与 `Presence`（§4.1：禁止赌墙钟、禁止固定 sleep）。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from pet.scheduler import engine, model, policy, timeline

UTC = timezone.utc
BASE = datetime(2026, 10, 23, 12, 0, 0, tzinfo=UTC)


def _period_task(*, period=300, action=None, task_id="t1", catchup=None,
                 allow_absent_egress=False, anchor=None) -> dict:
    anchor = anchor or BASE
    task = {
        "v": 1,
        "task_id": task_id,
        "title": "周期任务",
        "kind": "every",
        "schedule": {"period_s": period, "anchor_utc": timeline.format_iso_utc(anchor)},
        "action": action or {"class": "notify", "text": "喝水"},
        "condition": {"type": "always", "params": {}},
        "allow_absent_egress": bool(allow_absent_egress),
        "character": "0",
        "created_at_utc": timeline.format_iso_utc(anchor),
        "state": model.STATE_ENABLED,
    }
    task["catchup"] = catchup or policy.catchup_default(task["action"])
    return task


def _at_task(planned: datetime, *, action=None, task_id="a1") -> dict:
    task = {
        "v": 1,
        "task_id": task_id,
        "title": "一次性任务",
        "kind": "at",
        "schedule": {"at_utc": timeline.format_iso_utc(planned)},
        "action": action or {"class": "notify", "text": "开会"},
        "condition": {"type": "always", "params": {}},
        "allow_absent_egress": False,
        "character": "0",
        "created_at_utc": timeline.format_iso_utc(BASE),
        "state": model.STATE_ENABLED,
    }
    task["catchup"] = policy.catchup_default(task["action"])
    return task


def _present() -> engine.Presence:
    return engine.presence_snapshot()


def _run(tasks, state, now, presence=None, **kwargs):
    return engine.replan(tasks, state, now, presence or _present(), tz=UTC, **kwargs)


# ---------------------------------------------------------------- S1 幂等

def test_s1_occurrence_is_stamped_into_state_not_into_memory():
    """S1：盖戳落在 `state.fired[]`——重启（新 state 对象）后同一 key 不再派发。"""
    task = _period_task()
    first = _run([task], model.empty_state(), BASE + timedelta(seconds=300))
    assert len(first.dispatches) == 1
    key = first.dispatches[0].key
    runtime = first.state["tasks"][task["task_id"]]
    assert runtime["fired"] == [key]

    # 用**落盘再读回**的 state 复算（模拟重启）：同一时刻不再派发
    round_tripped = model.clean_state(first.state)
    again = _run([task], round_tripped, BASE + timedelta(seconds=300))
    assert again.dispatches == []

    # 把那条 key 手工删掉 → 重发一次（证明盖戳确实是防重发的机制）
    trimmed = model.clean_state(first.state)
    trimmed["tasks"][task["task_id"]]["fired"] = []
    trimmed["tasks"][task["task_id"]]["last_planned_utc"] = ""
    replay = _run([task], trimmed, BASE + timedelta(seconds=300))
    assert len(replay.dispatches) == 1
    assert replay.dispatches[0].key == key


# ---------------------------------------------------------------- S2 错过补偿

def test_s2_only_newest_of_many_missed_is_dispatched():
    """S2：睡 25 分钟（5 个到期点）→ 只补最新一次，其余 4 个记 superseded_by_newer。"""
    task = _period_task(period=300)
    now = BASE + timedelta(seconds=300 * 5)
    result = _run([task], model.empty_state(), now)
    assert len(result.dispatches) == 1
    assert result.dispatches[0].planned_utc == timeline.format_iso_utc(now)
    missed = [item for item in result.decisions if item.status == engine.END_MISSED]
    assert len(missed) == 4
    assert {item.code for item in missed} == {"superseded_by_newer"}
    # 每个到期点恰一条决策（一条终态，INV-2）
    assert len(result.decisions) == 5


def test_s2_within_grace_is_caught_up_with_late_marker():
    task = _period_task(period=300)
    now = BASE + timedelta(seconds=300 + 60)  # 迟到 60s（窗外的一个 tick 之外）
    result = _run([task], model.empty_state(), now)
    assert len(result.dispatches) == 1
    assert result.dispatches[0].late_s == 60


def test_s2_beyond_grace_is_not_caught_up():
    task = _at_task(BASE + timedelta(seconds=30))
    now = BASE + timedelta(seconds=30 + model.MISSED_GRACE_S + 60)
    result = _run([task], model.empty_state(), now)
    assert result.dispatches == []
    assert [item.code for item in result.decisions] == ["beyond_grace"]
    assert task["task_id"] in result.finished


def test_s2_exec_action_is_never_caught_up():
    """S2 反向：副作用类（A4）的 catchup 被强制成 none → 同一个构造 0 次补发。"""
    task = _period_task(action={"class": "exec", "recipe_id": "py_version", "params": {}})
    assert task["catchup"] == policy.CATCHUP_NONE
    now = BASE + timedelta(seconds=300 + 60)
    result = _run([task], model.empty_state(), now, catchup_slack_s=0)
    assert result.dispatches == []
    assert [item.code for item in result.decisions] == ["beyond_grace"]


def test_s2_on_time_tick_still_dispatches_for_exec():
    """准时（落在重排窗口内）的那一次照常派发——否则 A3/A4 永远等不到"准时"。"""
    task = _period_task(action={"class": "exec", "recipe_id": "py_version", "params": {}})
    now = BASE + timedelta(seconds=300 + 3)
    result = _run([task], model.empty_state(), now, catchup_slack_s=60)
    assert len(result.dispatches) == 1


# ---------------------------------------------------------------- S4 时钟回拨/跳变

def test_s4_clock_backward_does_not_refire_stamped_occurrence():
    task = _period_task(period=3600)
    state = model.empty_state()
    forward = _run([task], state, BASE + timedelta(hours=1))
    assert len(forward.dispatches) == 1
    stamped = model.clean_state(forward.state)

    back = _run([task], stamped, BASE + timedelta(minutes=30))
    assert back.dispatches == [], "回拨后不许重发已盖戳的 occurrence"
    assert ("clock_backward", "") in back.anomalies
    # 只重排下一个未来时刻（12:00 之后的 13:00）
    nxt = timeline.next_planned_after(
        task,
        BASE + timedelta(minutes=30),
        last_planned_utc=stamped["tasks"][task["task_id"]]["last_planned_utc"],
        tz=UTC,
    )
    assert nxt == BASE + timedelta(hours=2)


def test_s4_forward_jump_does_not_replay_42_times():
    """跳变 21h（每 30 分钟一次）：只补最新一次，其余按 §2.4 记 missed，不补 42 次。"""
    task = _period_task(period=1800)
    now = BASE + timedelta(hours=21) + timedelta(seconds=90)
    result = _run([task], model.empty_state(), now)
    assert len(result.dispatches) == 1
    missed = [item for item in result.decisions if item.status == engine.END_MISSED]
    assert len(missed) == 41
    assert {item.code for item in missed} == {"superseded_by_newer"}


def test_s4_forward_jump_beyond_grace_is_missed_and_flagged():
    task = _period_task(period=86400)  # 每天一次
    now = BASE + timedelta(days=1, hours=3)
    result = _run([task], model.empty_state(), now)
    assert result.dispatches == []
    assert [item.code for item in result.decisions] == ["beyond_grace"]
    assert ("clock_jump_forward", "") in result.anomalies


# ---------------------------------------------------------------- S5 在场矩阵

@pytest.mark.parametrize("presence", [
    engine.presence_snapshot(quiet=True),
    engine.presence_snapshot(suspended=True),
    engine.presence_snapshot(idle_s=600),
])
def test_s5_notify_is_dispatched_even_when_absent(presence):
    """A1 + 三源任一 → 仍然派发（呈现层负责暂存，不进确认）。"""
    task = _at_task(BASE + timedelta(seconds=30))
    result = _run([task], model.empty_state(), BASE + timedelta(seconds=40), presence)
    assert len(result.dispatches) == 1
    assert result.dispatches[0].dispatch == engine.DECISION_DISPATCH_NOTIFY


def test_s5_l0_tool_runs_without_presence():
    task = _at_task(
        BASE + timedelta(seconds=30),
        action={"class": "tool", "tool": "fs_read", "args": {"path": "a.txt"}},
    )
    result = _run([task], model.empty_state(), BASE + timedelta(seconds=40),
                  engine.presence_snapshot(idle_s=9999))
    assert len(result.dispatches) == 1
    assert result.dispatches[0].dispatch == engine.DECISION_DISPATCH_TOOL


def test_s5_egress_tool_is_blocked_when_absent_and_not_allowed():
    task = _at_task(
        BASE + timedelta(seconds=30),
        action={"class": "tool", "tool": "web_search", "args": {"query": "天气"}},
    )
    result = _run([task], model.empty_state(), BASE + timedelta(seconds=40),
                  engine.presence_snapshot(idle_s=9999))
    assert result.dispatches == []
    assert [item.code for item in result.decisions] == ["egress_not_allowed"]


def test_s5_egress_tool_runs_when_explicitly_allowed():
    task = _at_task(
        BASE + timedelta(seconds=30),
        action={"class": "tool", "tool": "web_search", "args": {"query": "天气"}},
    )
    task["allow_absent_egress"] = True
    result = _run([task], model.empty_state(), BASE + timedelta(seconds=40),
                  engine.presence_snapshot(idle_s=9999))
    assert len(result.dispatches) == 1


def test_s5_l1_tool_needs_presence():
    task = _at_task(
        BASE + timedelta(seconds=30),
        action={"class": "tool", "tool": "fs_write",
                "args": {"path": "a.txt", "text": "x"}},
    )
    absent = _run([task], model.empty_state(), BASE + timedelta(seconds=40),
                  engine.presence_snapshot(quiet=True), catchup_slack_s=60)
    assert absent.dispatches == []
    assert [item.code for item in absent.decisions] == ["absent"]

    present = _run([task], model.empty_state(), BASE + timedelta(seconds=40),
                   catchup_slack_s=60)
    assert len(present.dispatches) == 1
    assert present.dispatches[0].dispatch == engine.DECISION_DISPATCH_TOOL


def test_one_shot_memory_waits_then_dispatches_once_on_return():
    task = _at_task(BASE + timedelta(seconds=30),
                    action={"class": model.ACTION_HARNESS_MEMORY, "scope": "workspace",
                            "kind": "fact", "text": "项目用橄榄色"})
    due = _run([task], model.empty_state(), BASE + timedelta(seconds=40),
               engine.presence_snapshot(quiet=True), catchup_slack_s=60)
    assert due.dispatches == []
    assert [item.code for item in due.decisions] == ["waiting_return"]
    assert task["task_id"] not in due.finished

    waiting = model.task_runtime(due.state, task["task_id"])
    assert waiting["waiting_return"] == timeline.format_iso_utc(BASE + timedelta(seconds=30))
    round_trip = model.clean_state(due.state)
    assert model.task_runtime(round_trip, task["task_id"])["waiting_return"] == waiting["waiting_return"]

    returned = _run([task], round_trip, BASE + timedelta(seconds=50),
                    engine.presence_snapshot(), catchup_slack_s=60)
    assert len(returned.dispatches) == 1
    assert returned.dispatches[0].dispatch == engine.DECISION_DISPATCH_TOOL
    assert returned.state["tasks"][task["task_id"]]["waiting_return"] == ""

    replay = _run([task], returned.state, BASE + timedelta(seconds=50),
                  engine.presence_snapshot(), catchup_slack_s=60)
    assert replay.dispatches == []


def test_disabling_scheduler_does_not_replay_a_waiting_memory_after_reenable():
    task = _at_task(BASE + timedelta(seconds=30),
                    action={"class": model.ACTION_HARNESS_MEMORY, "scope": "workspace",
                            "kind": "fact", "text": "项目用橄榄色"})
    due = _run([task], model.empty_state(), BASE + timedelta(seconds=40),
               engine.presence_snapshot(quiet=True), catchup_slack_s=60)
    stopped = _run([task], due.state, BASE + timedelta(seconds=50),
                   engine.presence_snapshot(), enabled=False, catchup_slack_s=60)
    assert stopped.dispatches == []
    assert stopped.state["tasks"][task["task_id"]]["waiting_return"] == ""
    assert timeline.occurrence_key(task["task_id"], task["schedule"]["at_utc"]) in (
        stopped.state["tasks"][task["task_id"]]["fired"]
    )
    resumed = _run([task], stopped.state, BASE + timedelta(seconds=60),
                   engine.presence_snapshot(), enabled=True, catchup_slack_s=60)
    assert resumed.dispatches == []


def test_s5_exec_needs_presence_and_never_submits_when_absent():
    """S5 的证伪条件：把"无人不提交"写成"提交后靠 denied_no_surface 拒"会在这里红。"""
    task = _at_task(BASE + timedelta(seconds=30),
                    action={"class": "exec", "recipe_id": "py_version", "params": {}})
    result = _run([task], model.empty_state(), BASE + timedelta(seconds=40),
                  engine.presence_snapshot(suspended=True), catchup_slack_s=60)
    assert result.dispatches == []
    assert [item.code for item in result.decisions] == ["absent"]


def test_s5_no_surface_skips_but_present_skips_with_distinct_code():
    task = _at_task(BASE + timedelta(seconds=30),
                    action={"class": "exec", "recipe_id": "py_version", "params": {}})
    result = _run([task], model.empty_state(), BASE + timedelta(seconds=40),
                  engine.presence_snapshot(surface=False), catchup_slack_s=60)
    assert result.dispatches == []
    assert [item.code for item in result.decisions] == ["no_surface"]


def test_s5_presence_rows_are_derived_from_policy_not_from_ui():
    assert policy.presence_present(engine.presence_snapshot(idle_s=299)) is True
    assert policy.presence_present(engine.presence_snapshot(idle_s=300)) is False


# ---------------------------------------------------------------- S7 无预授权 + 连拒暂停

def test_s7_deny_streak_pauses_task_and_resets_counter():
    task = _period_task(action={"class": "exec", "recipe_id": "py_version", "params": {}})
    state = model.empty_state()
    key = timeline.occurrence_key(task["task_id"], "2026-10-23T12:05:00Z")
    state, paused = engine.apply_end(
        state, task_id=task["task_id"], key=key,
        status=engine.END_DENIED, code="denied_by_user", now=BASE,
    )
    assert paused == "" and state["tasks"][task["task_id"]]["deny_streak"] == 1
    state, paused = engine.apply_end(
        state, task_id=task["task_id"], key=key + "b",
        status=engine.END_DENIED, code="denied_by_user", now=BASE,
    )
    assert paused == "deny_streak"
    assert state["tasks"][task["task_id"]]["deny_streak"] == 0


def test_s7_expired_does_not_count_as_denial():
    task = _period_task()
    state = model.empty_state()
    state, paused = engine.apply_end(
        state, task_id=task["task_id"], key="k",
        status=engine.END_DENIED, code="expired", now=BASE,
    )
    assert paused == ""
    assert state["tasks"][task["task_id"]]["deny_streak"] == 0


def test_s7_fail_streak_pauses_after_five():
    task = _period_task()
    state = model.empty_state()
    for index in range(5):
        state, paused = engine.apply_end(
            state, task_id=task["task_id"], key=f"k{index}",
            status=engine.END_FAILED, code="tool_error", now=BASE,
        )
        if index < 4:
            assert paused == "", f"第 {index + 1} 次失败不该暂停"
    assert paused == "fail_streak"


def test_s7_success_resets_both_streaks():
    task = _period_task()
    state = model.empty_state()
    state, _ = engine.apply_end(state, task_id=task["task_id"], key="a",
                                status=engine.END_FAILED, code="tool_error", now=BASE)
    state, _ = engine.apply_end(state, task_id=task["task_id"], key="b",
                                status=engine.END_DENIED, code="denied_by_user", now=BASE)
    state, _ = engine.apply_end(state, task_id=task["task_id"], key="c",
                                status=engine.END_EXECUTED, code="ok", now=BASE)
    runtime = state["tasks"][task["task_id"]]
    assert runtime["fail_streak"] == 0 and runtime["deny_streak"] == 0


# ---------------------------------------------------------------- S17 归并表

@pytest.mark.parametrize(("v2_status", "v2_code", "expected"), [
    ("completed", "ok", (engine.END_EXECUTED, "ok")),
    ("non_zero_exit", "non_zero_exit", (engine.END_FAILED, "exec_failed")),
    ("timeout", "timeout", (engine.END_FAILED, "exec_failed")),
    ("output_limit", "output_limit", (engine.END_FAILED, "exec_failed")),
    ("cleanup_failed", "cleanup_failed", (engine.END_FAILED, "exec_failed")),
    ("result_unknown", "result_unknown", (engine.END_FAILED, "exec_failed")),
    ("failed_to_start", "cwd_missing", (engine.END_FAILED, "exec_failed")),
    ("denied", "denied_by_user", (engine.END_DENIED, "denied_by_user")),
    ("denied", "expired", (engine.END_DENIED, "expired")),
    ("denied", "cancelled_before_start", (engine.END_DENIED, "withdrawn_absent")),
    ("denied", "denied_busy", (engine.END_SKIPPED, "busy")),
    ("denied", "denied_exec_disabled", (engine.END_DENIED, "denied_exec_disabled")),
    ("denied", "denied_no_surface", (engine.END_SKIPPED, "no_surface")),
    ("denied", "schema_invalid", (engine.END_FAILED, "exec_failed")),
    ("denied", "unknown_recipe", (engine.END_FAILED, "exec_failed")),
    ("cancelled", "cancelled_running", (engine.END_FAILED, "exec_failed")),
])
def test_s17_merge_table_rows(v2_status, v2_code, expected):
    status, code, _hard = engine.merge_exec_terminal(v2_status, v2_code)
    assert (status, code) == expected


def test_s17_hard_denials_are_flagged_for_auto_pause():
    assert engine.merge_exec_terminal("denied", "schema_invalid")[2] is True
    assert engine.merge_exec_terminal("denied", "protected_path")[2] is True
    assert engine.merge_exec_terminal("denied", "denied_by_user")[2] is False
    assert engine.merge_exec_terminal("denied", "denied_no_surface")[2] is False


def test_s17_condition_false_overrides_completed():
    status, code, _hard = engine.merge_exec_terminal("completed", "ok", condition_ok=False)
    assert (status, code) == (engine.END_SKIPPED, "condition_false")


# ---------------------------------------------------------------- 条件求值

def test_condition_evaluation_is_deterministic():
    view = {"status": "completed", "exit_code": 2, "text": "line\nERROR: boom"}
    assert engine.condition_passes({"type": "always", "params": {}}, view) is True
    assert engine.condition_passes(
        {"type": "status_in", "params": {"status": ["completed"]}}, view
    ) is True
    assert engine.condition_passes(
        {"type": "status_in", "params": {"status": ["non_zero_exit"]}}, view
    ) is False
    assert engine.condition_passes(
        {"type": "output_contains", "params": {"text": "error", "case_sensitive": False}}, view
    ) is True
    assert engine.condition_passes(
        {"type": "output_contains", "params": {"text": "error", "case_sensitive": True}}, view
    ) is False
    assert engine.condition_passes(
        {"type": "value_threshold", "params": {"field": "exit_code", "op": ">", "value": 1}}, view
    ) is True
    assert engine.condition_passes(
        {"type": "value_threshold", "params": {"field": "exit_code", "op": "<", "value": 1}}, view
    ) is False


# ---------------------------------------------------------------- 封闭集合

def test_terminal_codes_are_a_closed_set():
    assert engine.is_valid_terminal("delivered", "ok")
    assert engine.is_valid_terminal("outcome_unknown", "crash_after_dispatch")
    assert engine.is_valid_terminal("outcome_unknown", "goal_outcome_unknown")
    assert not engine.is_valid_terminal("failed", "goal_outcome_unknown")
    assert not engine.is_valid_terminal("outcome_unknown", "goal_submit_error")
    assert not engine.is_valid_terminal("delivered", "failed")
    assert not engine.is_valid_terminal("denied", "no_surface")


def test_outcome_unknown_does_not_accumulate_fail_streak():
    task = _period_task()
    state = model.empty_state()
    state, paused = engine.apply_end(
        state, task_id=task["task_id"], key="k0",
        status=engine.END_FAILED, code="goal_submit_failed", now=BASE,
    )
    assert paused == ""
    assert state["tasks"][task["task_id"]]["fail_streak"] == 1
    for index in range(5):
        state, paused = engine.apply_end(
            state, task_id=task["task_id"], key=f"u{index}",
            status=engine.END_UNKNOWN, code="goal_outcome_unknown", now=BASE,
        )
        assert paused == ""
        assert state["tasks"][task["task_id"]]["fail_streak"] == 1


def test_disabled_scheduler_marks_occurrence_skipped():
    task = _at_task(BASE + timedelta(seconds=30))
    result = _run([task], model.empty_state(), BASE + timedelta(seconds=40), enabled=False)
    assert result.dispatches == []
    assert [item.code for item in result.decisions] == ["scheduler_disabled"]


# ---------------------------------------------------------------- 终态原因持久化（第四轮复审）

def test_apply_end_persists_the_reason_code_of_a_failure():
    """`last_end` 要留住**具体原因码**：气泡错过之后，面板与重启后的界面只剩状态码。

    旧实现只存 `status`/`code`，而参数契约那类失败的状态码统一是 `tool_error`，
    具体原因（`tool_args_type` / `tool_args_mismatch`）只在 `ActionReport.detail`
    里活到气泡为止 —— 用户关掉气泡或重启应用后，面板永远只说「工具报错」，
    还劝他「点此恢复」（恢复没有用，参数定义没变）。
    """
    task = _period_task()
    state = model.empty_state()
    state, _paused = engine.apply_end(
        state, task_id=task["task_id"], key="k",
        status=engine.END_FAILED, code="tool_error", now=BASE,
        detail="tool_args_type",
    )
    last_end = state["tasks"][task["task_id"]]["last_end"]
    assert last_end["status"] == engine.END_FAILED
    assert last_end["code"] == "tool_error"
    assert last_end["detail"] == "tool_args_type"


def test_apply_end_without_detail_still_records_an_empty_one():
    """没给原因也照样写出这个字段（旧调用点不需要改），只是空串。"""
    task = _period_task()
    state = model.empty_state()
    state, _ = engine.apply_end(
        state, task_id=task["task_id"], key="k",
        status=engine.END_EXECUTED, code="ok", now=BASE,
    )
    assert state["tasks"][task["task_id"]]["last_end"]["detail"] == ""
