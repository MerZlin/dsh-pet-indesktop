# -*- coding: utf-8 -*-
"""定时任务调度内核：`replan(tasks, state, now, presence)` —— **纯函数**（SPEC v3 §3.1）。

引擎只回答两件事：**这次 replan 要处置哪些 occurrence、各自的结局是什么**，以及
**处置后的 state 长什么样**。它不做 I/O、不调 Qt、不看真实时钟、不调模型（INV-5）：
`now`、`Presence`、`tasks`、`state` 全部是入参，因此 §4.2 里绝大多数用例都能在无窗口、
无真实时间的进程里确定性复算。

三条不变量在这里落地：

- **INV-2（一个 occurrence 恰一条终态）**：一个 key 一旦进了 `fired[]` 就不会再产出
  决策；重入只由 :func:`replan` 返回 `scheduler_anomaly/already_terminal`。
- **INV-3（不算不落盘）**：引擎产出的"派发"决策必须由调用方**先落盘盖戳再执行**；
  引擎在这里已经盖好戳（`fired[]` + `last_planned_utc`），落盘失败时调用方丢弃整份
  state 并把该 occurrence 记成 `failed/state_write_failed`（零执行）。
- **INV-4（静默只给只读）**：A3/A4 在"人不在场"或"没有呈现面"时**根本不派发**——
  不是"提交后靠 v2 的 denied 拒掉"（那会白占应用级槽位并污染归因）。
"""

from __future__ import annotations

import copy
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from . import model, policy, timeline

__all__ = [
    "DECISION_DISPATCH_EXEC",
    "DECISION_DISPATCH_GOAL",
    "DECISION_DISPATCH_NOTIFY",
    "DECISION_DISPATCH_TOOL",
    "Decision",
    "END_DELIVERED",
    "END_DENIED",
    "END_EXECUTED",
    "END_FAILED",
    "END_MISSED",
    "END_SKIPPED",
    "END_UNKNOWN",
    "GOAL_FAILURE_CODES",
    "GOAL_OUTCOME_UNKNOWN",
    "GOAL_SUBMIT_ERROR",
    "GOAL_SUBMIT_FAILED",
    "GOAL_UNAVAILABLE",
    "GOAL_UNKNOWN_CODES",
    "Presence",
    "ReplanResult",
    "TERMINAL_COMBOS",
    "apply_end",
    "condition_passes",
    "is_valid_terminal",
    "merge_exec_terminal",
    "presence_snapshot",
    "replan",
]

# occurrence 结局的状态词表（§2.8.2.1 的封闭集合）。
END_DELIVERED = "delivered"
END_DEFERRED = "deferred"
END_EXECUTED = "executed"
END_SKIPPED = "skipped"
END_DENIED = "denied"
END_FAILED = "failed"
END_MISSED = "missed"
END_UNKNOWN = "outcome_unknown"

DECISION_DISPATCH_NOTIFY = "notify"
DECISION_DISPATCH_TOOL = "tool"
DECISION_DISPATCH_EXEC = "exec"
#: 第四种派发：把一个到点变成一次 `submit_goal_window` 投递（后台目标的推进）。
DECISION_DISPATCH_GOAL = "goal"

#: 目标推进的失败终态码（动作层产出，审计封闭集从这里取同一份定义）。
GOAL_UNAVAILABLE = "goal_unavailable"
GOAL_SUBMIT_FAILED = "goal_submit_failed"
GOAL_SUBMIT_ERROR = "goal_submit_error"
GOAL_FAILURE_CODES = frozenset({GOAL_UNAVAILABLE, GOAL_SUBMIT_FAILED, GOAL_SUBMIT_ERROR})
#: 目标推进写后回执未确认的封闭终态码（`outcome_unknown` 专用，不属于明确失败）。
GOAL_OUTCOME_UNKNOWN = "goal_outcome_unknown"
GOAL_UNKNOWN_CODES = frozenset({GOAL_OUTCOME_UNKNOWN})

#: §2.8.2.1 的**(status, code) 封闭集合**。表外组合一律 audit 拒写。
TERMINAL_COMBOS = frozenset(
    {
        (END_DELIVERED, "ok"),
        (END_EXECUTED, "ok"),
        (END_SKIPPED, "absent"),
        (END_SKIPPED, "no_surface"),
        (END_SKIPPED, "condition_false"),
        (END_SKIPPED, "egress_not_allowed"),
        (END_SKIPPED, "busy"),
        (END_SKIPPED, "paused"),
        (END_SKIPPED, "scheduler_disabled"),
        (END_DENIED, "denied_by_user"),
        (END_DENIED, "expired"),
        (END_DENIED, "withdrawn_absent"),
        (END_DENIED, "withdrawn_task_cancelled"),
        (END_DENIED, "denied_exec_disabled"),
        (END_FAILED, "tool_error"),
        (END_FAILED, "exec_failed"),
        (END_FAILED, "state_write_failed"),
        (END_FAILED, "presentation_failed"),
        (END_FAILED, "internal_error"),
        (END_MISSED, "beyond_grace"),
        (END_MISSED, "superseded_by_newer"),
        (END_DELIVERED, "notification_deferred"),
        (END_DEFERRED, "notification_deferred"),
        (END_UNKNOWN, "notification_outcome_unknown"),
        ("waiting", "waiting_return"),
        (END_SKIPPED, "memory_dispatch_revoked"),
        (END_SKIPPED, "receipt_backpressure"),
        (END_FAILED, "memory_binding_invalid"),
        (END_FAILED, "memory_authority_unavailable"),
        (END_FAILED, "memory_conflict"),
        (END_FAILED, "memory_refused"),
        (END_UNKNOWN, "memory_authority_unavailable"),
        (END_UNKNOWN, "memory_outcome_unknown"),
        (END_UNKNOWN, "crash_after_dispatch"),
    }
    | {(END_FAILED, code) for code in GOAL_FAILURE_CODES}
    | {(END_UNKNOWN, code) for code in GOAL_UNKNOWN_CODES}
)


def is_valid_terminal(status: str, code: str) -> bool:
    return (str(status), str(code)) in TERMINAL_COMBOS


@dataclass(frozen=True, slots=True)
class Presence:
    """在场快照（§2.6.1）：fire 时算一次，不做常驻状态、不广播"用户回来了"。

    `surface` 是**呈现面**（有可见窗），它与 `present` 是两个不同的问题：
    没人 → A3/A4 记 `skipped/absent`；人在但窗口全藏起来 → 记 `skipped/no_surface`。
    """

    quiet: bool = False
    suspended: bool = False
    idle_s: float = 0.0
    surface: bool = True
    idle_cap_s: int = model.PRESENCE_IDLE_S

    def as_dict(self) -> dict:
        return {
            "quiet": bool(self.quiet),
            "suspended": bool(self.suspended),
            "idle_s": float(self.idle_s),
            "surface": bool(self.surface),
        }


def presence_snapshot(*, quiet=False, suspended=False, idle_s=0.0, surface=True,
                      idle_cap_s: int = model.PRESENCE_IDLE_S) -> Presence:
    """构造在场快照（值归一，测试与产品共用同一条路径）。"""
    try:
        idle = float(idle_s or 0.0)
    except (TypeError, ValueError):
        idle = 0.0
    return Presence(
        quiet=bool(quiet),
        suspended=bool(suspended),
        idle_s=max(0.0, idle),
        surface=bool(surface),
        idle_cap_s=int(idle_cap_s),
    )


@dataclass(frozen=True, slots=True)
class Decision:
    """一条 occurrence 的处置决定。

    `dispatch` 非空 = 该 occurrence **要派发**（`status`/`code` 由动作层收尾时填）；
    为空 = 结局已定（`status`/`code` 即刻有效，例如 `missed/beyond_grace`）。
    """

    task_id: str
    key: str
    planned_utc: str
    status: str = ""
    code: str = ""
    dispatch: str = ""
    late_s: int = 0
    detail: str = ""

    @property
    def is_dispatch(self) -> bool:
        return bool(self.dispatch)


@dataclass
class ReplanResult:
    decisions: list[Decision] = field(default_factory=list)
    state: dict = field(default_factory=dict)
    anomalies: list[tuple[str, str]] = field(default_factory=list)
    finished: list[str] = field(default_factory=list)
    paused: list[tuple[str, str]] = field(default_factory=list)

    @property
    def dispatches(self) -> list[Decision]:
        return [item for item in self.decisions if item.is_dispatch]

    @property
    def missed(self) -> list[Decision]:
        return [item for item in self.decisions if item.status == END_MISSED]


def _due_decision_hint(task, action, presence, *, late_s: int, catchup: str, grace_s: int,
                       catchup_slack_s: int):
    """"补不补"与"怎么派发"的完整判定（顺序固定，任一步命中即返回结局）。

    返回 `(status, code, dispatch, detail)`；`dispatch` 非空 = 要派发。

    **"迟到"与"错过"的分界**：`catchup` 管的是**补偿**（应用不在/睡醒/时钟跳变之后
    才发现的那个到期点），不是"准时的那一次"。分界由 `catchup_slack_s` 给出——正常
    tick 传本次重排窗口（`MAX_REARM_MS/1000`），启动/恢复的补偿 replan 传 0。
    落在 slack 内的到期点按正常派发处理（否则 A3/A4 类动作永远等不到"准时"那一次：
    Qt 定时器永远不会零误差回调）；超出 slack 的按 `catchup` 决定补不补。
    """
    row = policy.action_row(action)
    present = policy.presence_present(presence)
    surface = bool(presence.surface) if presence is not None else True
    on_time = int(late_s) <= max(0, int(catchup_slack_s))
    if not on_time:
        within_grace = catchup == policy.CATCHUP_ONCE_WITHIN_GRACE and int(late_s) <= int(grace_s)
        if not within_grace:
            return END_MISSED, "beyond_grace", "", ""
    if row in (policy.ROW_NOTIFY, policy.ROW_TOOL_READ):
        if row == policy.ROW_NOTIFY:
            return END_DELIVERED, "", DECISION_DISPATCH_NOTIFY, ""
        if policy.egress_blocked(
            action, present=present, allow_absent_egress=bool(task.get("allow_absent_egress"))
        ):
            return END_SKIPPED, "egress_not_allowed", "", ""
        return END_EXECUTED, "", DECISION_DISPATCH_TOOL, ""
    # A3/A4：必须有"人当场在"，其次要有呈现面。
    if not present:
        if (isinstance(action, dict) and action.get("class") == model.ACTION_HARNESS_MEMORY
                and task.get("kind") in (timeline.KIND_AT, timeline.KIND_AFTER)):
            return "waiting", "waiting_return", "", ""
        return END_SKIPPED, "absent", "", ""
    if not surface:
        return END_SKIPPED, "no_surface", "", ""
    if row == policy.ROW_EXEC:
        return END_EXECUTED, "", DECISION_DISPATCH_EXEC, ""
    if isinstance(action, dict) and action.get("class") == policy.ACTION_GOAL:
        # 同一行（A3）、不同的派发器：一个到点要交给"推进目标"而不是"跑工具"。
        return END_EXECUTED, "", DECISION_DISPATCH_GOAL, ""
    return END_EXECUTED, "", DECISION_DISPATCH_TOOL, ""


def replan(
    tasks,
    state,
    now: datetime,
    presence: Presence | None = None,
    *,
    grace_s: int = model.MISSED_GRACE_S,
    tz=None,
    enabled: bool = True,
    cap: int = timeline.MAX_DUE_SCAN,
    catchup_slack_s: int = 0,
) -> ReplanResult:
    """一次完整的到期复算（**纯函数**：输入不被修改，返回新 state）。

    - `tasks` 是任务定义列表（`state` 字段为 `enabled` 的才参与）；
    - `state` 是运行态（`fired[]` / `last_planned_utc` / 计数 / 在途表）；
    - `presence` 是 fire 时算一次的在场快照，`None` 按"有人且可呈现"处理
      （只在被测函数直接调用时发生；产品侧永远给真实快照）；
    - `catchup_slack_s` 是"准时"的容差（见 :func:`_due_decision_hint`）：正常 tick
      传本次重排窗口，启动/恢复的补偿 replan 传 0。
    """
    tz = tz or timeline.local_zone()
    moment = timeline.as_utc(now)
    new_state = copy.deepcopy(state) if isinstance(state, dict) else model.empty_state()
    new_state.setdefault("version", model.STATE_SCHEMA_VERSION)
    new_state.setdefault("tasks", {})
    new_state.setdefault("last_seen_wall", "")
    result = ReplanResult(state=new_state)
    # 回拨处理（§2.2.2-3）：只诊断、不重算历史。已盖戳的 occurrence 由 `fired[]` 挡住，
    # 回拨后同一个 key 也不会再命中（key 由计划的 UTC 瞬时派生）。
    seen_wall = timeline.parse_iso_utc(new_state.get("last_seen_wall") or "")
    backward = False
    if seen_wall is not None:
        tolerance = timedelta(seconds=model.CLOCK_BACKWARD_TOLERANCE_S)
        if moment < seen_wall - tolerance:
            backward = True
            result.anomalies.append(("clock_backward", ""))
    new_state["last_seen_wall"] = timeline.format_iso_utc(
        seen_wall if (backward and seen_wall is not None) else moment
    )

    for task in tasks or ():
        if not isinstance(task, dict):
            continue
        if task.get("state") != model.STATE_ENABLED:
            continue
        task_id = str(task.get("task_id") or "")
        if not task_id:
            continue
        runtime = model.task_runtime(new_state, task_id)
        waiting_memory = (
            runtime.get("waiting_return")
            if isinstance(task.get("action"), dict)
            and task["action"].get("class") == model.ACTION_HARNESS_MEMORY
            and task.get("kind") in (timeline.KIND_AT, timeline.KIND_AFTER)
            else ""
        )
        scan = timeline.due_points(
            task,
            runtime.get("fired") or (),
            moment,
            last_planned_utc="" if waiting_memory else runtime.get("last_planned_utc") or "",
            tz=tz,
            cap=cap,
        )
        if waiting_memory and not scan.points:
            waiting_at = timeline.parse_iso_utc(waiting_memory)
            if waiting_at is not None and waiting_at <= moment:
                scan = timeline.DueScan(points=(waiting_at,), newest=waiting_at)
        if scan.dst_adjusted:
            result.anomalies.append(("clock_jump_forward", task_id))
        if not scan.points:
            continue
        action = task.get("action")
        newest = scan.newest
        older = [point for point in scan.points if point != newest]
        catchup = str(task.get("catchup") or policy.catchup_default(action))
        for point in older:
            planned_iso = timeline.format_iso_utc(point)
            key = timeline.occurrence_key(task_id, planned_iso)
            if key in (runtime.get("fired") or ()):
                result.anomalies.append(("already_terminal", task_id))
                continue
            model.remember_fired(runtime, key)
            result.decisions.append(
                Decision(
                    task_id=task_id,
                    key=key,
                    planned_utc=planned_iso,
                    status=END_MISSED,
                    code="superseded_by_newer",
                )
            )
        if scan.truncated and newest is not None:
            result.anomalies.append(("catchup_truncated", task_id))
        if newest is not None:
            planned_iso = timeline.format_iso_utc(newest)
            key = timeline.occurrence_key(task_id, planned_iso)
            late_s = int(max(0.0, (moment - newest).total_seconds()))
            waiting = runtime.get("waiting_return") == planned_iso
            if key in (runtime.get("fired") or ()) and not waiting:
                result.anomalies.append(("already_terminal", task_id))
            else:
                if not enabled:
                    status, code, dispatch, detail = (
                        END_SKIPPED, "scheduler_disabled", "", "",
                    )
                    if waiting:
                        runtime["waiting_return"] = ""
                        model.remember_fired(runtime, key)
                elif waiting and policy.presence_present(presence):
                    status, code, dispatch, detail = (
                        END_EXECUTED, "", DECISION_DISPATCH_TOOL, ""
                    )
                elif waiting:
                    status, code, dispatch, detail = "waiting", "waiting_return", "", ""
                else:
                    status, code, dispatch, detail = _due_decision_hint(
                        task, action, presence, late_s=late_s, catchup=catchup,
                        grace_s=int(grace_s), catchup_slack_s=int(catchup_slack_s),
                    )
                if status == "waiting" and code == "waiting_return":
                    runtime["waiting_return"] = planned_iso
                elif waiting and dispatch:
                    runtime["waiting_return"] = ""
                elif not waiting:
                    model.remember_fired(runtime, key)
                if scan.truncated:
                    detail = (detail + f" truncated:{scan.truncated}").strip()
                if dispatch:
                    # 派发出去的 occurrence 此刻**还没有**结局：status/code 由动作层收尾时填
                    # （`apply_end`）。先写一个"已执行"会让崩溃恢复把没做的事记成做完了。
                    status, code = "", ""
                result.decisions.append(
                    Decision(
                        task_id=task_id,
                        key=key,
                        planned_utc=planned_iso,
                        status=status,
                        code=code,
                        dispatch=dispatch,
                        late_s=late_s,
                        detail=detail,
                    )
                )
            if not runtime.get("waiting_return"):
                runtime["last_planned_utc"] = planned_iso or runtime.get("last_planned_utc", "")
        # `at`/`after` 是一次性任务；等待返回的记忆仍是待办。
        if (task.get("kind") in (timeline.KIND_AT, timeline.KIND_AFTER) and scan.newest is not None
                and not runtime.get("waiting_return")):
            result.finished.append(task_id)
    if any(item.status == END_MISSED and item.code == "beyond_grace" for item in result.decisions):
        # 前跳（NTP 校正/休眠恢复/手动改时间）导致越过了多个到期点：按 §2.4 只补最新一次，
        # 这里补一条诊断，让"为什么只响了一次"在时间线上可解释。
        result.anomalies.append(("clock_jump_forward", ""))
    return result


# ---------------------------------------------------------------- 结局归并与计数

#: v2 终态 → occurrence 结局（§2.8.2.1 的归并表）。第二项 `hard` 表示"定义级问题"，
#: 需要把任务自动暂停（参数非法是**定义**的问题，继续每周期重试只会重复失败）。
_MERGE_EXACT = {
    ("completed", "ok"): (END_EXECUTED, "ok", False),
    ("non_zero_exit", "non_zero_exit"): (END_FAILED, "exec_failed", False),
    ("non_zero_exit", ""): (END_FAILED, "exec_failed", False),
    ("timeout", "timeout"): (END_FAILED, "exec_failed", False),
    ("output_limit", "output_limit"): (END_FAILED, "exec_failed", False),
    ("cleanup_failed", "cleanup_failed"): (END_FAILED, "exec_failed", False),
    ("result_unknown", "result_unknown"): (END_FAILED, "exec_failed", False),
    ("denied", "denied_by_user"): (END_DENIED, "denied_by_user", False),
    ("denied", "expired"): (END_DENIED, "expired", False),
    ("denied", "cancelled_before_start"): (END_DENIED, "withdrawn_absent", False),
    ("denied", "denied_busy"): (END_SKIPPED, "busy", False),
    ("denied", "denied_exec_disabled"): (END_DENIED, "denied_exec_disabled", False),
    ("denied", "denied_no_surface"): (END_SKIPPED, "no_surface", False),
    ("cancelled", "cancelled_before_launch"): (END_FAILED, "exec_failed", False),
    ("cancelled", "cancelled_running"): (END_FAILED, "exec_failed", False),
}
#: 其余 `denied/*` 硬拒绝（schema_invalid / unknown_recipe / protected_path …）与
#: `failed_to_start/*` 的归并结论。
_HARD_DENY = (END_FAILED, "exec_failed", True)
_FAILED_TO_START = (END_FAILED, "exec_failed", False)


def merge_exec_terminal(status: str, code: str, *, condition_ok: bool = True) -> tuple[str, str, bool]:
    """v2 终态 → occurrence 结局。返回 `(status, code, hard_definition_error)`。

    归并表里没有的组合按"最保守"处理：状态是 `denied` 就归 `failed/exec_failed`
    （**并把任务暂停**），其余归 `failed/exec_failed`（只计 `fail_streak`）。
    这条兜底不会放松任何东西：它只会让执行更少。
    """
    status = str(status or "")
    code = str(code or "")
    mapped = _MERGE_EXACT.get((status, code))
    if mapped is None and status == "denied":
        mapped = _HARD_DENY
    if mapped is None and status == "failed_to_start":
        mapped = _FAILED_TO_START
    if mapped is None:
        mapped = (END_FAILED, "exec_failed", False)
    out_status, out_code, hard = mapped
    if out_status == END_EXECUTED and not condition_ok:
        return END_SKIPPED, "condition_false", False
    return out_status, out_code, hard


def condition_passes(condition, result: dict) -> bool:
    """条件只在动作**已完成**后求值（§2.1.3）：不通过 → `skipped/condition_false`。

    `result` 是动作层给出的确定性视图：`{"status": str, "exit_code": int|None,
    "text": str}`。工具动作的 `status` 是 `ok`/`error`，执行动作的是 v2 的状态词。
    """
    if not isinstance(condition, dict):
        return True
    kind = condition.get("type") or model.CONDITION_ALWAYS
    params = condition.get("params") or {}
    view = result or {}
    if kind == model.CONDITION_ALWAYS:
        return True
    if kind == model.CONDITION_STATUS_IN:
        wanted = params.get("status") or ()
        return str(view.get("status") or "") in {str(item) for item in wanted}
    if kind == model.CONDITION_OUTPUT_CONTAINS:
        needle = str(params.get("text") or "")
        haystack = str(view.get("text") or "")
        if not needle:
            return True
        if bool(params.get("case_sensitive", False)):
            return needle in haystack
        return needle.lower() in haystack.lower()
    if kind == model.CONDITION_VALUE_THRESHOLD:
        field_name = params.get("field")
        raw = view.get(field_name)
        try:
            value = float(raw)
        except (TypeError, ValueError):
            return False
        threshold = float(params.get("value"))
        op = params.get("op")
        if op == ">":
            return value > threshold
        if op == ">=":
            return value >= threshold
        if op == "<":
            return value < threshold
        if op == "<=":
            return value <= threshold
        return False
    return True


def apply_end(
    state,
    *,
    task_id: str,
    key: str,
    status: str,
    code: str,
    now: datetime,
    planned_utc: str = "",
    hard: bool = False,
    ts_mono: float | None = None,
    detail: str = "",
) -> tuple[dict, str]:
    """把一条 occurrence 终态写进运行态：计数、自动暂停、清在途表。返回 `(state, paused_reason)`。

    `paused_reason` 非空表示这条终态让任务自动暂停（`deny_streak` / `fail_streak` /
    `exec_disabled`）——调用方据此写 `task_paused` 事件并把任务定义改成 paused。

    ``detail`` 是这次终态的**具体原因码**（`ActionReport.detail`：`tool_args_type` /
    `tool_args_mismatch` / 异常类型名 / `hard` …）。状态码 `tool_error` 把所有工具失败
    压成一个词，只留它的话，气泡错过之后（或重启之后）用户就只剩「工具报错」，而
    「参数定义过时」这类失败**恢复没有用**、必须取消后重建任务。所以原因码落进
    ``runtime["last_end"]["detail"]``，面板据此给可执行的文案。
    """
    new_state = copy.deepcopy(state) if isinstance(state, dict) else model.empty_state()
    runtime = model.task_runtime(new_state, task_id)
    runtime["dispatched"] = [
        item for item in runtime.get("dispatched") or [] if item.get("key") != key
    ]
    runtime["last_end"] = {
        "status": str(status),
        "code": str(code),
        "ts_wall": timeline.format_iso_utc(now),
        "planned_utc": str(planned_utc or ""),
        # 向后兼容：老调用方不传 → 空串；老 state 里没有这个键 → `clean_runtime`
        # 读侧补空串（见 `model.clean_runtime`）。
        "detail": str(detail or ""),
    }
    paused_reason = ""
    if status in (END_DELIVERED, END_DEFERRED, END_EXECUTED, "waiting"):
        runtime["deny_streak"] = 0
        runtime["fail_streak"] = 0
    elif status == END_DENIED and code == "denied_by_user":
        runtime["deny_streak"] = int(runtime.get("deny_streak") or 0) + 1
        if int(runtime["deny_streak"]) >= model.DENY_STREAK_PAUSE:
            runtime["deny_streak"] = 0
            paused_reason = "deny_streak"
    elif status == END_FAILED:
        runtime["fail_streak"] = int(runtime.get("fail_streak") or 0) + 1
        if int(runtime["fail_streak"]) >= model.FAIL_STREAK_PAUSE:
            runtime["fail_streak"] = 0
            paused_reason = "fail_streak"
        elif hard:
            paused_reason = "fail_streak"
            runtime["fail_streak"] = 0
    if code == "denied_exec_disabled":
        paused_reason = "exec_disabled"
    if paused_reason:
        runtime["paused_reason"] = paused_reason
    elif status in (END_DELIVERED, END_DEFERRED, END_EXECUTED, "waiting"):
        runtime["paused_reason"] = runtime.get("paused_reason") or ""
    return new_state, paused_reason
