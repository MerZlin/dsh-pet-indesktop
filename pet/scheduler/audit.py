# -*- coding: utf-8 -*-
"""定时任务审计：单一 schema + 允许列表 + 表外键拒写（SPEC v3 §2.8.2）。

与 v2 的 `pet/agent_exec/audit.py` 同一纪律：**信封键固定，专属字段按事件白名单**，
多一个键就拒写。不同的是落点——v3 有自己的 `scheduler-audit.jsonl`，**不改 v2 信封**
（§2.8.3：两文件 join 才是完整故事，v2 说"执行事实"，v3 说"触发事实"）。

三条禁令（schema 层就拒）：动作参数的绝对路径、`stdout/stderr` 正文、完整 `env`、
任何 `*_KEY`/`*_TOKEN` 形态的值、模型给的原始 draft 全文。

本模块零 Qt：校验是纯函数，追加由 :class:`pet.scheduler.store.SchedulerStore` 做。
"""

from __future__ import annotations

import json

from . import engine, timeline

__all__ = [
    "ENVELOPE_KEYS",
    "EVENT_FIELDS",
    "EVENTS",
    "AuditSchemaError",
    "build_event",
    "encode",
]

#: 信封键（每个事件都有，缺失写 `null`，**键不得增减**）。
ENVELOPE_KEYS = (
    "v",
    "event",
    "ts_wall",
    "ts_mono",
    "task_id",
    "occurrence_key",
    "occurrence_utc_iso",
    "character",
    "status",
    "code",
)

EVENT_TASK_CREATED = "task_created"
EVENT_TASK_CANCELLED = "task_cancelled"
EVENT_TASK_PAUSED = "task_paused"
EVENT_TASK_RESUMED = "task_resumed"
EVENT_OCCURRENCE_DUE = "occurrence_due"
EVENT_OCCURRENCE_DISPATCHED = "occurrence_dispatched"
EVENT_OCCURRENCE_END = "occurrence_end"
EVENT_OCCURRENCE_WITHDRAWN = "occurrence_withdrawn"
EVENT_ANOMALY = "scheduler_anomaly"

#: 事件的专属字段**允许列表**（严格：表外键一律拒写）。
EVENT_FIELDS = {
    EVENT_TASK_CREATED: frozenset(
        {
            "kind",
            "action_class",
            "effective_tier",
            "silent_eligible",
            "catchup",
            "human_schedule",
            "next3_utc",
            "confirmed_by",
        }
    ),
    EVENT_TASK_CANCELLED: frozenset({"state_from"}),
    EVENT_TASK_PAUSED: frozenset({"reason"}),
    EVENT_TASK_RESUMED: frozenset({"reason"}),
    EVENT_OCCURRENCE_DUE: frozenset({"planned_utc", "late_s"}),
    EVENT_OCCURRENCE_DISPATCHED: frozenset({"dispatch_kind", "request_id"}),
    EVENT_OCCURRENCE_END: frozenset(
        {
            "duration_ms",
            "request_id",
            "exec_status",
            "exec_code",
            "condition_result",
            "planned_utc",
            "late_s",
            "detail",
        }
    ),
    EVENT_OCCURRENCE_WITHDRAWN: frozenset({"cause"}),
    EVENT_ANOMALY: frozenset({"detail"}),
}
EVENTS = frozenset(EVENT_FIELDS)

#: `task_paused` / `task_resumed` 的 reason 封闭集合（§2.8.2 表）。
PAUSE_REASONS = frozenset({"user", "deny_streak", "fail_streak", "exec_disabled", "state_corrupt"})
#: `occurrence_withdrawn` 的 cause 封闭集合。
WITHDRAW_CAUSES = frozenset({"absent", "task_cancelled", "app_exit"})
#: `occurrence_dispatched` 的 dispatch_kind 封闭集合。
DISPATCH_KINDS = frozenset({engine.DECISION_DISPATCH_NOTIFY, engine.DECISION_DISPATCH_TOOL,
                            engine.DECISION_DISPATCH_EXEC, engine.DECISION_DISPATCH_GOAL})

#: 禁止落盘的字段名形态（不分大小写）：密钥类。
_FORBIDDEN_NAME_MARKERS = ("key", "token", "password", "secret", "credential")


class AuditSchemaError(ValueError):
    """事件不符合允许列表 / 表外终态组合。"""


def _check_forbidden(name: str, value) -> None:
    lowered = str(name).lower()
    if any(marker in lowered for marker in _FORBIDDEN_NAME_MARKERS):
        raise AuditSchemaError(f"事件字段 {name!r} 命中密钥类禁写名单")
    if name in ("stdout", "stderr", "env", "draft", "raw_draft", "argv"):
        raise AuditSchemaError(f"事件字段 {name!r} 属禁止落盘内容")
    if isinstance(value, str) and len(value) > 400:
        raise AuditSchemaError(f"事件字段 {name!r} 超长（>400 字符），疑似正文")


def build_event(
    event: str,
    *,
    task_id: str = "",
    occurrence_key: str = "",
    occurrence_utc_iso: str = "",
    character: str = "",
    status: str = "",
    code: str = "",
    ts_wall=None,
    ts_mono: float | None = None,
    **fields,
) -> dict:
    """构造一条合规事件；任何违约都抛 :class:`AuditSchemaError`（**不静默降级**）。"""
    if event not in EVENTS:
        raise AuditSchemaError(f"未知事件：{event!r}")
    allowed = EVENT_FIELDS[event]
    extra = set(fields)
    if extra - allowed:
        raise AuditSchemaError(f"{event} 不允许的字段：{sorted(extra - allowed)}")
    for name, value in fields.items():
        _check_forbidden(name, value)
    if event == EVENT_OCCURRENCE_END:
        if not engine.is_valid_terminal(status, code):
            raise AuditSchemaError(f"{event} 的终态组合不在表内：{(status, code)!r}")
    if event == EVENT_OCCURRENCE_DISPATCHED:
        if fields.get("dispatch_kind") not in DISPATCH_KINDS:
            raise AuditSchemaError(f"dispatch_kind 非法：{fields.get('dispatch_kind')!r}")
    if event in (EVENT_TASK_PAUSED, EVENT_TASK_RESUMED):
        if fields.get("reason") not in PAUSE_REASONS:
            raise AuditSchemaError(f"reason 非法：{fields.get('reason')!r}")
    if event == EVENT_OCCURRENCE_WITHDRAWN:
        if fields.get("cause") not in WITHDRAW_CAUSES:
            raise AuditSchemaError(f"cause 非法：{fields.get('cause')!r}")
    record = {
        "v": 1,
        "event": event,
        "ts_wall": timeline.format_iso_utc(ts_wall) if ts_wall is not None else None,
        "ts_mono": None if ts_mono is None else round(float(ts_mono), 3),
        "task_id": str(task_id or "") or None,
        "occurrence_key": str(occurrence_key or "") or None,
        "occurrence_utc_iso": str(occurrence_utc_iso or "") or None,
        "character": str(character or "") or None,
        "status": str(status or "") or None,
        "code": str(code or "") or None,
    }
    for name in allowed:
        record[name] = fields.get(name)
    return record


def encode(record: dict) -> str:
    return json.dumps(record, ensure_ascii=False, sort_keys=False)
