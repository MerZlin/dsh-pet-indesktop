# -*- coding: utf-8 -*-
"""执行审计唯一收口 + 持久化阶段记录（SPEC §2.5.1–§2.5.5）。

三条硬口径，写在模块最前面，后面所有代码都按它实现：

1. **只有一条写路径**：执行事件只能由 :meth:`ExecutionAudit.append` 落盘。失败
   **抛** :class:`AuditWriteError`（与 ``pet/chat/agent_tools.AgentAuditLog.record``
   吞 ``OSError`` 的语义相反）。写 = ``write → flush → os.fsync``，只有 fsync 成功
   才算写入成功（§2.5.2）。
2. **单一事件 schema**：信封字段固定、每个事件的专属字段走**允许列表**，表外键、
   表外 ``(status, reason, code)`` 组合、``X{code:"y"}`` 这类嵌套写法一律
   :class:`AuditSchemaError` 拒写（§2.5.3 + §2.7.4 的唯一合法组合表）。
3. **阶段记录不参与轮转**：per-request 文件 ``<config.dir>/exec-inflight/<id>.json``，
   恢复**只读它**、不读审计（规则 0）。它自带最小终态凭据，因此「审计被轮转掉了」
   不影响任何恢复结论。

阶段记录的写方式：写临时文件 → ``fsync`` → 原子替换（``os.replace`` 在 Windows 上
就是 ``MoveFileEx(MOVEFILE_REPLACE_EXISTING)``，同卷原子；spec 写的 ``ReplaceFileW``
在 Python 标准库里没有直接绑定，``os.replace`` 是同一语义的跨平台入口）。

对账归并规则（§2.5.5 规则 5.2）落在 :func:`merge_terminal_rows`，**不是过滤器**：
真实行 > 凭据重放 > 阶段推断；把 ``source != "recovery"`` 当过滤条件会连最可信的
恢复行一起丢掉。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Iterable, Mapping

__all__ = [
    "ANOMALY_LABELS",
    "AUDIT_MAX_BYTES",
    "ENVELOPE_KEYS",
    "EVENT_FIELDS",
    "EVENT_NAMES",
    "ORIGINS",
    "ORIGIN_NONE",
    "ORIGIN_SCHEDULER",
    "ORIGIN_USER",
    "PHASES",
    "PHASE_ORDER",
    "SOURCES",
    "STOP_CODES",
    "STOP_REASONS",
    "TERMINAL_STATUSES",
    "AuditSchemaError",
    "AuditWriteError",
    "ExecutionAudit",
    "ExecutionPersistenceError",
    "PhaseOrderError",
    "PhaseRecord",
    "PhaseRecordCorrupt",
    "PhaseRecordError",
    "PhaseStore",
    "TerminalCredential",
    "audit_file_lock",
    "build_event",
    "is_terminal_triple",
    "merge_terminal_rows",
    "redact_argv_for_audit",
    "redact_pairs_for_audit",
    "redact_path_for_audit",
    "redact_secret_like",
    "relativize_path",
    "terminal_reason",
    "utf8_safe",
    "utf8_safe_value",
]

#: 与 ``AgentAuditLog`` 共用同一份文件与同一份单文件轮转口径（§2.5.1）。
AUDIT_MAX_BYTES = 2 * 1024 * 1024
AUDIT_FILENAME = "chat-agent-audit.jsonl"

#: **进程级唯一一把审计文件锁**（§2.5.1「写入串行化：进程级一把锁，轮转与追加在同一
#: 临界区」）。同一份 ``chat-agent-audit.jsonl`` 有两个写者：本模块的
#: :class:`ExecutionAudit`（执行事件）与 ``pet/chat/agent_tools.AgentAuditLog``
#: （通用工具行）。两个写者各持一把锁等于没有锁——轮转（``os.replace``）与追加会交错，
#: 一边刚把文件改名、另一边还在写旧句柄。所以锁放在这里（执行侧是审计口径的owner），
#: 由 ``agent_tools`` 引用同一个对象；依赖方向只有 chat → agent_exec 这一条。
audit_file_lock = threading.Lock()

ENVELOPE_KEYS = (
    "v",
    "event",
    "ts_wall",
    "ts_mono",
    "attempt_id",
    "request_id",
    "session_id",
    "turn_uid",
    "origin",
    "character",
    "source",
    "status",
    "reason",
    "code",
    "request_digest",
)

EVENT_NAMES = (
    "exec_request",
    "exec_approved",
    "exec_launch",
    "exec_stop",
    "exec_denied",
    "exec_end",
    "exec_anomaly",
)

SOURCES = frozenset({"coordinator", "launcher", "collector", "confirm", "recovery"})

#: 回合来源（v3 §2.11-V1）。它进信封而不是专属字段：来源是**回合**的属性，这条事件的
#: 每一行都该能回答「这个回合是谁发起的」——撤回/取消的审计因此天然能区分「用户取消」
#: 与「定时来源撤回」，终态三元组一个都不用动（§2.7.4 仍封闭）。
#: `ORIGIN_NONE` 是「本次事件不属于任何回合」（恢复期的无请求事件：`turn_uid` 也是空串）。
ORIGIN_USER = "user"
ORIGIN_SCHEDULER = "scheduler"
ORIGIN_NONE = ""
ORIGINS = (ORIGIN_USER, ORIGIN_SCHEDULER)
_AUDIT_ORIGINS = frozenset((ORIGIN_USER, ORIGIN_SCHEDULER, ORIGIN_NONE))

TERMINAL_STATUSES = (
    "completed",
    "non_zero_exit",
    "denied",
    "failed_to_start",
    "cancelled",
    "timeout",
    "output_limit",
    "cleanup_failed",
    "result_unknown",
)

#: 阶段记录的 phase 单调序（§2.5.5）：只许前进，不许回退。
PHASE_ORDER = {"approved": 0, "launched": 1, "collecting": 2, "cleaning": 3, "done": 4}
PHASES = tuple(PHASE_ORDER)

#: `exec_stop.reason`（停止原因族，9 项）→ 该族下的 `code`（§2.5.3 第一张表）。
STOP_CODES: dict[str, tuple[str, ...]] = {
    "exited": ("ok", "non_zero_exit"),
    "timeout": ("timeout",),
    "cancelled": ("cancelled_running",),
    "output_limit": ("output_limit",),
    "internal_error": ("internal_error",),
    "cancelled_before_launch": ("cancelled_before_launch",),
    "final_check_failed": ("turn_superseded", "stale_at_commit", "identity_changed", "cwd_missing"),
    "resume_failed": ("resume",),
    "launch_failed": (
        "job_create",
        "job_config",
        "spawn",
        "job_assign",
        "audit_blocked",
        "phase_record_failed",
        "internal_error",
    ),
}
STOP_REASONS = tuple(STOP_CODES)

#: `exec_anomaly` 的短标签全集（诊断事件，不改状态、不计终态）。
ANOMALY_LABELS = frozenset(
    {
        "already_consumed",
        "already_terminal",
        "cancel_duplicate",
        "turn_switched_while_running",
        "orphan_swept",
        "orphan_present",
        "terminal_lost",
        "phase_corrupt",
        "recovery_repeated",
        "write_failed_gen_bumped",
        "sandbox_cleanup_failed",
        # 批准回执与当前请求不一致（错 request_id / 错 digest）：broker 违约或串框。
        # §2.5.3 的标签表没列这一项（spec 没考虑「回执本身不可信」），本实现补一个
        # 封闭集合内的新标签，理由写在 `_apply_decision` 的 docstring 里。
        "decision_mismatch",
    }
)


class ExecutionPersistenceError(RuntimeError):
    """执行侧持久化的失败基类（审计行与阶段记录共用同一 latch 语义，§2.5.6）。"""


class AuditWriteError(ExecutionPersistenceError):
    """审计行写失败（含轮转失败）。调用方必须置 latch，**不许**静默吞掉。"""


class PhaseRecordError(ExecutionPersistenceError):
    """阶段记录写失败（J1/J5/J8c/收尾第 ③⑤ 步）。"""


class AuditSchemaError(ValueError):
    """事件不合 §2.5.3 / §2.7.4 的 schema：表外字段、表外三元组、嵌套写法。"""


class PhaseRecordCorrupt(ValueError):
    """阶段记录不可解析（恢复时把原文件移进 ``exec-inflight-corrupt/`` 留证）。"""


class PhaseOrderError(PhaseRecordError):
    """phase 回退（单调性被破坏）。当成写失败处理，不放宽。"""


# --------------------------------------------------------------------------
# §2.7.4：终态三元组的唯一合法组合表
# --------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _TerminalRow:
    status: str
    reason: str
    code: str
    consumes_authorization: bool = False
    revokes_turn: bool = False
    sets_latch: bool = False


def _rows(status: str, reason: str, codes: Iterable[str], **flags) -> tuple[_TerminalRow, ...]:
    return tuple(_TerminalRow(status, reason, code, **flags) for code in codes)


#: §2.7.4 的逐行落表。`reason` 由 `(status, code)` 反查——恢复期「凭据重放」正是靠
#: 这张表取原族（**不得**写 `recovered`，那会让 `(completed, recovered, ok)` 变成表外
#: 三元组而被拒写，U10-5 也就不可能通过）。
_TERMINAL_GROUPS: tuple[tuple[_TerminalRow, ...], ...] = (
    _rows("completed", "exited", ("ok",), consumes_authorization=True),
    _rows("non_zero_exit", "exited", ("non_zero_exit",), consumes_authorization=True),
    _rows("denied", "denied_by_user", ("denied_by_user",), revokes_turn=True),
    _rows(
        "denied",
        "denied_turn_revoked",
        ("turn_superseded", "session_closed", "policy_changed", "turn_revoked_after_denial"),
    ),
    _rows("denied", "app_exit", ("app_exit",)),
    _rows("denied", "expired", ("expired",)),
    _rows("denied", "cancelled_before_start", ("cancelled_before_start",)),
    _rows("denied", "denied_budget", ("denied_budget",)),
    _rows("denied", "denied_busy", ("denied_busy",)),
    _rows("denied", "denied_exec_disabled", ("denied_exec_disabled",)),
    _rows("denied", "denied_no_surface", ("denied_no_surface",)),
    _rows(
        "denied",
        "denied_policy",
        ("protected_path", "file_too_large_for_identity", "schema_invalid", "unknown_recipe", "path_invalid"),
    ),
    _rows("denied", "request_stale", ("request_stale",)),
    _rows("denied", "duplicate_request", ("duplicate_request",)),
    _rows("denied", "internal_error", ("internal_error",)),
    _rows("denied", "audit_blocked", ("audit_blocked",), sets_latch=True),
    _rows("denied", "recipe_unavailable", ("exe_changed", "layout_unsupported", "recipe_not_found")),
    _rows(
        "cancelled",
        "cancelled_before_launch",
        ("cancelled_before_launch",),
        consumes_authorization=True,
    ),
    _rows("cancelled", "cancelled", ("cancelled_running",), consumes_authorization=True),
    _rows(
        "failed_to_start",
        "launch_failed",
        ("job_create", "job_config", "spawn", "job_assign"),
        consumes_authorization=True,
    ),
    _rows(
        "failed_to_start",
        "launch_failed",
        ("phase_record_failed",),
        consumes_authorization=True,
        sets_latch=True,
    ),
    _rows(
        "failed_to_start",
        "launch_failed",
        ("audit_blocked",),
        consumes_authorization=True,
        sets_latch=True,
    ),
    _rows(
        "failed_to_start",
        "launch_failed",
        ("internal_error",),
        consumes_authorization=True,
    ),
    _rows(
        "failed_to_start",
        "final_check_failed",
        ("turn_superseded", "stale_at_commit", "identity_changed", "cwd_missing"),
        consumes_authorization=True,
    ),
    _rows("failed_to_start", "resume_failed", ("resume",), consumes_authorization=True),
    _rows("failed_to_start", "recovered", ("crash_before_resume",), consumes_authorization=True),
    _rows("timeout", "timeout", ("timeout",), consumes_authorization=True),
    _rows("output_limit", "output_limit", ("output_limit",), consumes_authorization=True),
    _rows("result_unknown", "internal_error", ("internal_error",), consumes_authorization=True),
    _rows(
        "result_unknown",
        "recovered",
        ("crash_during_run", "phase_corrupt"),
        consumes_authorization=True,
    ),
    _rows(
        "cleanup_failed",
        "cleanup_failed",
        ("job_not_empty", "terminate_failed", "wait_failed", "job_close_failed", "job_query_failed"),
        consumes_authorization=True,
        sets_latch=True,
    ),
)

TERMINAL_ROWS: tuple[_TerminalRow, ...] = tuple(row for group in _TERMINAL_GROUPS for row in group)

_TERMINAL_INDEX: dict[tuple[str, str], _TerminalRow] = {(row.status, row.code): row for row in TERMINAL_ROWS}

#: 清理失败的三个「必然已入组」码（§2.3.7 逐类表第一行）。恢复期只有这一行能用
#: 「内核已收尾」这条独立证据覆盖观察结果 3（§2.5.5 规则 1 第 2 步）。
KERNEL_COVERED_CLEANUP_CODES = frozenset({"job_not_empty", "job_query_failed", "job_close_failed"})


def terminal_row(status: str, code: str) -> _TerminalRow:
    """:raise AuditSchemaError: `(status, code)` 不在 §2.7.4 表内。"""
    row = _TERMINAL_INDEX.get((status, code))
    if row is None:
        raise AuditSchemaError(f"({status!r}, {code!r}) 不在 §2.7.4 的终态表内")
    return row


def terminal_reason(status: str, code: str) -> str:
    """`(status, code)` → 终态族 `reason`（§2.7.4 反查；恢复重放专用）。"""
    return terminal_row(status, code).reason


def is_terminal_triple(status: object, reason: object, code: object) -> bool:
    if not isinstance(status, str) or not isinstance(code, str) or not isinstance(reason, str):
        return False
    row = _TERMINAL_INDEX.get((status, code))
    return row is not None and row.reason == reason


# --------------------------------------------------------------------------
# 每个事件的专属字段（§2.5.3 的允许列表）
# --------------------------------------------------------------------------

_EVENT_FIELDS: dict[str, tuple[str, ...]] = {
    "exec_request": (
        "decision",
        "recipe_id",
        "recipe_version",
        "policy_version",
        "effective_tier",
        "tier_reasons",
        "argv_digest",
        "argv_display",
        "cwd",
        "cwd_role",
        "workspace_fingerprint",
        "workspace_gen",
        "env_fingerprint",
        "env_semantic_fingerprint",
        "content_digests",
        "dir_identity",
        "timeout_s",
        "output_budget",
        "fingerprint",
    ),
    "exec_approved": ("decision",),
    "exec_launch": ("exe_identity", "pid", "phase"),
    "exec_stop": ("phase",),
    "exec_denied": ("replayed_from", "fingerprint"),
    "exec_end": (
        "exit_code",
        "duration_ms",
        "out_bytes",
        "err_bytes",
        "truncated",
        "original_stop_reason",
        "original_exit_code",
        "phase",
    ),
    "exec_anomaly": (),
}
EVENT_FIELDS: Mapping[str, tuple[str, ...]] = _EVENT_FIELDS

#: 必填的专属字段（可空 ≠ 可缺：缺键与显式 `null` 是两件事）。
_REQUIRED_FIELDS: dict[str, frozenset[str]] = {
    "exec_request": frozenset(_EVENT_FIELDS["exec_request"]),
    "exec_approved": frozenset({"decision"}),
    "exec_launch": frozenset({"exe_identity", "pid", "phase"}),
    "exec_stop": frozenset({"phase"}),
    "exec_denied": frozenset(),
    "exec_end": frozenset(
        {"exit_code", "duration_ms", "out_bytes", "err_bytes", "truncated", "original_stop_reason", "original_exit_code", "phase"}
    ),
    "exec_anomaly": frozenset(),
}
# `exec_end` 的可选字段在 §2.5.3 里标了「可选」；这里让两个 `original_*` 允许缺省，
# 序列化时补 null，读侧看到的仍是完整信封。
_OPTIONAL_FIELDS: dict[str, frozenset[str]] = {
    "exec_end": frozenset({"original_stop_reason", "original_exit_code"}),
    "exec_denied": frozenset({"replayed_from", "fingerprint"}),
}

#: 直接拒写的名字（§2.5.3「禁止字段」）：出现即 `AuditSchemaError`，不做兼容。
_FORBIDDEN_KEYS = frozenset(
    {"detail", "detail_code", "sub_code", "stdout", "stderr", "body", "env_map", "args", "request_json", "request"}
)

#: `X{code:"y"}` 风格的嵌套写法（§2.5.3 明令禁止）。
_NESTED_CODE_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*\s*\{.*\}$")
#: 凭据值模式扫描（§2.5.4）：命中即替换为 `sha256:<前 8 位>`。**这是补漏，不是保证。**
_SECRET_PATTERNS = (
    re.compile(r"sk-[A-Za-z0-9]{16,}"),
    re.compile(r"://[^/\s]+:[^/\s]+@"),
    re.compile(r"AKIA[0-9A-Z]{16}"),
)
#: 用户名段（§2.5.3 禁止的「绝对路径中的用户名段」）：`…\Users\<名字>\…` 与
#: `…\Documents and Settings\<名字>\…`。它盖住「主目录被改到别的盘」这类根匹配不到的情况。
_USER_SEGMENT_RE = re.compile(r"(?i)(?:^|[\\/])(?:users|documents and settings)[\\/][^\\/]+")


def _redact_user_segment(path: str) -> str:
    """把 `…\\Users\\<名字>` 前缀换成 `<user>`（其余原样保留，分隔符统一成 `/`）。"""
    match = _USER_SEGMENT_RE.search(path)
    if match is None:
        return path
    return "<user>" + path[match.end():].replace(os.sep, "/")


def redact_secret_like(value: str) -> str:
    """§2.5.4 的凭据值扫描：命中已知形态 → `sha256:<前 8 位>`。"""
    text = str(value)
    for pattern in _SECRET_PATTERNS:
        if pattern.search(text):
            return "sha256:" + hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()[:8]
    return text


def relativize_path(value: str, roots: Iterable[tuple[str, str]]) -> str:
    """路径相对化（§2.5.3「禁止字段：绝对路径中的用户名段」/ §2.5.4「relpath 原文」）。

    `roots` 是 ``(占位符, 根路径)`` 序列，按顺序比较；命中就让路径以
    ``<占位符>/相对路径`` 的形式进审计，绝不落整条绝对路径（`C:\\Users\\<用户>\\…`
    这类盘结构与用户名段是最容易顺手写进日志的东西）。

    不在任何根之下的路径**不原样返回**：还要过一次用户名段脱敏（`…\\Users\\<名字>`
    → `<user>`，覆盖「主目录被改到别的盘」这种根匹配不到的情况），过完之后仍无变化才
    原样返回。这是如实边界：本函数不做模糊匹配，靠调用方把「工作区 / 配置目录 / 用户
    主目录」都传进来覆盖真实执行路径（§2.5.4 末句：这是补漏，不是保证）。
    """
    text = str(value)
    if not text or not os.path.isabs(text):
        return text
    target = os.path.abspath(text)
    target_norm = os.path.normcase(target)
    for placeholder, root in roots:
        if not root:
            continue
        base = os.path.abspath(str(root))
        base_norm = os.path.normcase(base)
        if target_norm == base_norm:
            return placeholder
        if target_norm.startswith(base_norm + os.sep) and len(target) > len(base) + 1:
            tail = target[len(base) + 1 :].replace(os.sep, "/")
            return f"{placeholder}/{tail}"
    return _redact_user_segment(text)


def redact_path_for_audit(value: str, roots: Iterable[tuple[str, str]]) -> str:
    """路径的审计写法：先做相对化、再做凭据值扫描（§2.5.3 + §2.5.4）。"""
    return redact_secret_like(relativize_path(value, roots))


def redact_argv_for_audit(argv, roots: Iterable[tuple[str, str]]) -> list[str]:
    """`argv_display` 的审计写法：路径类 token 相对化，其余只做凭据值扫描。"""
    return [redact_path_for_audit(token, roots) for token in argv]


def redact_pairs_for_audit(pairs, roots: Iterable[tuple[str, str]], *, path_keys=("path",)) -> list[list]:
    """`exe_identity` 这类 ``(名, 值)`` 对的审计写法：命名的路径项相对化。"""
    out: list[list] = []
    for key, value in pairs:
        if key in path_keys and isinstance(value, str):
            out.append([key, redact_path_for_audit(value, roots)])
        else:
            out.append([key, value])
    return out



def _check_no_nested(value: object, where: str) -> None:
    if isinstance(value, str):
        if _NESTED_CODE_RE.match(value.strip()):
            raise AuditSchemaError(f"{where} 是 `X{{code:...}}` 风格的嵌套写法：{value!r}")
    elif isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            _check_no_nested(item, f"{where}[{index}]")
    elif isinstance(value, Mapping):
        for key, item in value.items():
            _check_no_nested(item, f"{where}.{key}")


def _check_scalar(name: str, value: object) -> None:
    """专属字段只收 JSON 标量 / 标量数组 / 扁平的标量对象（不收任意嵌套）。"""
    if value is None or isinstance(value, (str, int, float, bool)):
        return
    if isinstance(value, Mapping):
        for key, item in value.items():
            if not isinstance(key, str):
                raise AuditSchemaError(f"{name} 的对象键必须是 str")
            if item is not None and not isinstance(item, (str, int, float, bool)):
                raise AuditSchemaError(f"{name}.{key} 只收标量，实际 {type(item).__name__}")
        return
    if isinstance(value, (list, tuple)):
        for item in value:
            if item is None or isinstance(item, (str, int, float, bool)):
                continue
            if isinstance(item, (list, tuple, Mapping)) and all(
                (part is None or isinstance(part, (str, int, float, bool)))
                for part in (item.values() if isinstance(item, Mapping) else item)
            ):
                continue
            raise AuditSchemaError(f"{name} 的数组元素只收标量/标量数组/扁平对象，实际 {type(item).__name__}")
        return
    raise AuditSchemaError(f"{name} 只收标量/标量数组/扁平对象，实际 {type(value).__name__}")


def build_event(
    event: str,
    *,
    attempt_id: str = "",
    request_id: str | None = None,
    session_id: str = "",
    turn_uid: str = "",
    origin: str = ORIGIN_NONE,
    character: str = "",
    source: str = "coordinator",
    status: str | None = None,
    reason: str | None = None,
    code: str | None = None,
    request_digest: str | None = None,
    ts_wall: str | None = None,
    ts_mono: float | None = None,
    **extras: object,
) -> dict:
    """构造一条事件（信封 + 专属字段）。校验在 :meth:`ExecutionAudit.append` 里统一做。

    ``origin`` 缺省 ``""``（= 不属于任何回合）：它对「这条事件属于谁的回合」是必有信息的，
    所以协调器**每个**调用点都显式给值；缺省值只服务恢复期的无请求事件，以及旧调用点
    的向下兼容。
    """
    if event not in _EVENT_FIELDS:
        raise AuditSchemaError(f"未知事件类型：{event!r}")
    allowed = _EVENT_FIELDS[event]
    unknown = sorted(set(extras) - set(allowed))
    if unknown:
        raise AuditSchemaError(f"{event} 不接受专属字段 {unknown}（§2.5.3 允许列表）")
    payload: dict[str, object] = {
        "v": 1,
        "event": event,
        "ts_wall": ts_wall if ts_wall is not None else datetime.now().astimezone().isoformat(timespec="milliseconds"),
        "ts_mono": round(time.monotonic(), 3) if ts_mono is None else round(float(ts_mono), 3),
        "attempt_id": attempt_id,
        "request_id": request_id,
        "session_id": session_id,
        "turn_uid": turn_uid,
        "origin": origin,
        "character": character,
        "source": source,
        "status": status,
        "reason": reason,
        "code": code,
        "request_digest": request_digest,
    }
    for key in allowed:
        payload[key] = extras.get(key)
    return payload


def validate_event(payload: Mapping) -> dict:
    """校验并按固定键序规整一条事件；任何不合 schema 的地方抛 :class:`AuditSchemaError`。"""
    event = payload.get("event")
    if event not in _EVENT_FIELDS:
        raise AuditSchemaError(f"未知事件类型：{event!r}")
    allowed = _EVENT_FIELDS[event]
    envelope = set(ENVELOPE_KEYS)
    unexpected = [key for key in payload if key not in envelope and key not in allowed]
    if unexpected:
        raise AuditSchemaError(f"{event} 出现表外字段 {sorted(unexpected)}")
    for key in payload:
        if key in _FORBIDDEN_KEYS:
            raise AuditSchemaError(f"字段 {key!r} 是 §2.5.3 明令禁止的写法")

    missing_envelope = [key for key in ENVELOPE_KEYS if key not in payload]
    if missing_envelope:
        raise AuditSchemaError(f"{event} 缺少信封字段 {missing_envelope}（缺失也要显式写 null）")
    required = _REQUIRED_FIELDS[event] - _OPTIONAL_FIELDS.get(event, frozenset())
    missing = sorted(name for name in required if name not in payload)
    if missing:
        raise AuditSchemaError(f"{event} 缺少必填专属字段 {missing}")

    if payload["v"] != 1:
        raise AuditSchemaError(f"v 必须是 1，实际 {payload['v']!r}")
    if payload["source"] not in SOURCES:
        raise AuditSchemaError(f"source 不在 {sorted(SOURCES)} 内：{payload['source']!r}")
    if payload["origin"] not in _AUDIT_ORIGINS:
        raise AuditSchemaError(f"origin 不在 {sorted(_AUDIT_ORIGINS)} 内：{payload['origin']!r}")
    for name in ("attempt_id", "session_id", "turn_uid", "origin", "character"):
        if not isinstance(payload[name], str):
            raise AuditSchemaError(f"{name} 必须是 str")
    for name in ("request_id", "status", "reason", "code", "request_digest"):
        value = payload[name]
        if value is not None and not isinstance(value, str):
            raise AuditSchemaError(f"{name} 必须是 str 或 null")
    for name in ("ts_wall", "ts_mono"):
        if payload[name] is None:
            raise AuditSchemaError(f"{name} 不得为空")
    _check_no_nested(payload.get("status"), "status")
    _check_no_nested(payload.get("reason"), "reason")
    _check_no_nested(payload.get("code"), "code")

    status, reason, code = payload["status"], payload["reason"], payload["code"]
    if event in ("exec_end", "exec_denied"):
        if status is None or code is None:
            raise AuditSchemaError(f"{event} 的 status / code 必填")
        row = terminal_row(status, code)
        if reason != row.reason:
            raise AuditSchemaError(
                f"{event} 的 reason 必须是 §2.7.4 反查值 {row.reason!r}，实际 {reason!r}"
            )
    elif event == "exec_stop":
        if status is not None:
            raise AuditSchemaError("exec_stop 不是终态事件，status 必须为 null")
        if reason not in STOP_CODES:
            raise AuditSchemaError(f"exec_stop 的 reason 不在停止原因族内：{reason!r}")
        if code not in STOP_CODES[reason]:
            raise AuditSchemaError(f"exec_stop 的 code {code!r} 不属于 reason {reason!r} 的码表")
    elif event == "exec_anomaly":
        if status is not None or reason is not None:
            raise AuditSchemaError("exec_anomaly 不是终态事件，status / reason 必须为 null")
        if code not in ANOMALY_LABELS:
            raise AuditSchemaError(f"exec_anomaly 的 code 不在标签清单内：{code!r}")
        if payload["request_digest"] is not None:
            pass  # 诊断事件允许带 digest（对账用），不额外限制
    else:
        if status is not None or reason is not None or code is not None:
            raise AuditSchemaError(f"{event} 是过程事件，status / reason / code 必须为 null")

    if event == "exec_request":
        decision = payload["decision"]
        if decision not in ("pending", "shown"):
            raise AuditSchemaError(f"exec_request.decision 只能是 pending|shown，实际 {decision!r}")
    if event == "exec_approved":
        decision = payload["decision"]
        if decision not in ("allow", "consumed"):
            raise AuditSchemaError(f"exec_approved.decision 只能是 allow|consumed，实际 {decision!r}")
    if event in ("exec_launch", "exec_stop", "exec_end"):
        phase = payload.get("phase")
        if phase is not None and phase not in PHASES:
            raise AuditSchemaError(f"{event}.phase 不在 {list(PHASES)} 内：{phase!r}")
    if event == "exec_end" and payload.get("phase") is None:
        raise AuditSchemaError("exec_end.phase 必填（重放时不得凭空填）")

    for key in allowed:
        value = payload.get(key)
        _check_no_nested(value, f"{event}.{key}")
        _check_scalar(key, value)

    ordered = {key: payload[key] for key in ENVELOPE_KEYS}
    for key in allowed:
        if key in payload:
            ordered[key] = payload[key]
    return ordered


# --------------------------------------------------------------------------
# 审计写入（唯一路径）
# --------------------------------------------------------------------------


#: 孤立代理字符的替代字符（U+FFFD，Unicode 的「这块不可表示」标记）。
REPLACEMENT_CHAR = "\ufffd"


def _is_utf8(text: str) -> bool:
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def utf8_safe(text: str) -> str:
    """把无法编码成 UTF-8 的字符（孤立代理，如 ``"\\ud800"``）换成 U+FFFD。

    为什么必须在落盘前做：``json.dumps(..., ensure_ascii=False)`` 会**原样保留**孤立
    代理，随后的 ``.encode("utf-8")`` 抛 ``UnicodeEncodeError``——那不是
    :class:`AuditWriteError`（它不是 ``OSError``），所以协调器的 fail-closed 兜不住它：
    异常会穿透 ``_append_denied`` / ``_append_end``，把「审计写不出去」变成「提交路径
    自己炸了」。信封字段（``session_id`` / ``character`` / ``turn_uid``）来自上层标识，
    其中一个字符不合 UTF-8 不能让整条执行路径失控，所以在**编码面**规范化一次。
    """
    if _is_utf8(text):
        return text
    return "".join(char if _is_utf8(char) else REPLACEMENT_CHAR for char in text)


def utf8_safe_value(value):
    """递归地对一条待落盘负载做 :func:`utf8_safe`（dict / list / tuple / str）。"""
    if isinstance(value, str):
        return utf8_safe(value)
    if isinstance(value, Mapping):
        return {key: utf8_safe_value(item) for key, item in value.items()}
    if isinstance(value, tuple):
        return tuple(utf8_safe_value(item) for item in value)
    if isinstance(value, list):
        return [utf8_safe_value(item) for item in value]
    return value


class ExecutionAudit:
    """执行事件的唯一写入口（§2.5.1）：进程级一把锁，轮转与追加同一临界区。"""

    #: 兼容旧引用；真正的锁是模块级 :data:`audit_file_lock`（与通用工具审计共用）。
    _write_lock = audit_file_lock

    def __init__(self, config_dir: str, *, max_bytes: int = AUDIT_MAX_BYTES, filename: str = AUDIT_FILENAME) -> None:
        if not os.path.isabs(str(config_dir)):
            raise ValueError("config_dir 必须是绝对路径")
        self.config_dir = str(config_dir)
        self.path = os.path.join(self.config_dir, filename)
        self.max_bytes = max(1, int(max_bytes))

    # ---- 写 --------------------------------------------------------------

    def append(self, event: Mapping) -> None:
        """:raise AuditSchemaError: schema 不合。:raise AuditWriteError: 落盘失败（含轮转）。"""
        normalized = validate_event(event)
        text = json.dumps(utf8_safe_value(normalized), ensure_ascii=False, sort_keys=False)
        payload = (text + "\n").encode("utf-8")
        with audit_file_lock:
            try:
                self._rotate_if_needed(len(payload))
            except OSError as exc:
                raise AuditWriteError(f"审计轮转失败：{self.path}（{exc}）") from exc
            try:
                os.makedirs(self.config_dir, exist_ok=True)
                with open(self.path, "ab") as handle:
                    handle.write(payload)
                    handle.flush()
                    os.fsync(handle.fileno())
            except OSError as exc:
                raise AuditWriteError(f"审计写入失败：{self.path}（{exc}）") from exc

    def _rotate_if_needed(self, incoming: int) -> None:
        """单份轮转（与 ``AgentAuditLog`` 同口径）：超限就把当前文件换成 `.1`。"""
        try:
            size = os.stat(self.path).st_size
        except OSError:
            return
        if size + incoming <= self.max_bytes:
            return
        os.replace(self.path, self.path + ".1")

    # ---- 读（只给对账/测试用；恢复流程绝不读审计，§2.5.5 规则 0） ---------

    def read_events(self) -> tuple[dict, ...]:
        try:
            with open(self.path, "rb") as handle:
                raw = handle.read()
        except FileNotFoundError:
            return ()
        events = []
        for line in raw.splitlines():
            text = line.strip()
            if not text:
                continue
            try:
                events.append(json.loads(text))
            except ValueError:
                continue
        return tuple(events)


def merge_terminal_rows(events: Iterable[Mapping]) -> list[tuple[str, dict]]:
    """§2.5.5 规则 5.2 的对账归并（**不是过滤器**）。

    返回 ``[(request_id, 采用的那一条), ...]``，按 `request_id` 首次出现顺序。优先级：
    真实行（`source != "recovery"`）> 凭据重放（`source == "recovery"` 且
    `reason != "recovered"`）> 阶段推断（`reason == "recovered"`）；同层多条取最新。
    """
    order: list[str] = []
    chosen: dict[str, tuple[int, float, dict]] = {}
    for event in events:
        if event.get("event") not in ("exec_end", "exec_denied"):
            continue
        request_id = event.get("request_id")
        if not request_id:
            continue
        if event.get("source") == "recovery":
            tier = 2 if event.get("reason") == "recovered" else 1
        else:
            tier = 0
        stamp = float(event.get("ts_mono") or 0.0)
        if request_id not in chosen:
            order.append(request_id)
            chosen[request_id] = (tier, stamp, dict(event))
            continue
        best_tier, best_stamp, _ = chosen[request_id]
        if tier < best_tier or (tier == best_tier and stamp >= best_stamp):
            chosen[request_id] = (tier, stamp, dict(event))
    return [(request_id, chosen[request_id][2]) for request_id in order]


# --------------------------------------------------------------------------
# §2.5.5：持久化阶段记录 + 最小终态凭据
# --------------------------------------------------------------------------

INFLIGHT_DIRNAME = "exec-inflight"
INFLIGHT_CORRUPT_DIRNAME = "exec-inflight-corrupt"


@dataclass(frozen=True, slots=True)
class TerminalCredential:
    """终态最小凭据（§2.5.5 的字段表，逐项都是恢复期无法重算的东西）。"""

    status: str
    code: str
    exit_code: int | None
    duration_ms: int
    out_bytes: int
    err_bytes: int
    truncated: bool
    phase: str
    audit_written: bool
    original_stop_reason: str | None = None
    original_exit_code: int | None = None

    def __post_init__(self) -> None:
        terminal_row(self.status, self.code)  # 凭据也只收 §2.7.4 的表内组合
        if self.phase not in PHASES:
            raise ValueError(f"phase 不在 {list(PHASES)} 内：{self.phase!r}")
        for name in ("duration_ms", "out_bytes", "err_bytes"):
            value = getattr(self, name)
            if type(value) is not int or value < 0:
                raise ValueError(f"{name} 必须是非负 int（strict）")
        if self.exit_code is not None and type(self.exit_code) is not int:
            raise ValueError("exit_code 必须是 int 或 None")
        if type(self.truncated) is not bool or type(self.audit_written) is not bool:
            raise ValueError("truncated / audit_written 必须是 bool")

    @property
    def reason(self) -> str:
        """凭据重放时 `reason` 的唯一取法：按 §2.7.4 反查原族。"""
        return terminal_reason(self.status, self.code)

    def to_json(self) -> dict:
        return {
            "status": self.status,
            "code": self.code,
            "exit_code": self.exit_code,
            "duration_ms": self.duration_ms,
            "out_bytes": self.out_bytes,
            "err_bytes": self.err_bytes,
            "truncated": self.truncated,
            "phase": self.phase,
            "audit_written": self.audit_written,
            "original_stop_reason": self.original_stop_reason,
            "original_exit_code": self.original_exit_code,
        }

    @classmethod
    def from_json(cls, payload: Mapping) -> "TerminalCredential":
        if not isinstance(payload, Mapping):
            raise PhaseRecordCorrupt("terminal 必须是对象")
        try:
            return cls(
                status=str(payload["status"]),
                code=str(payload["code"]),
                exit_code=payload.get("exit_code"),
                duration_ms=int(payload["duration_ms"]),
                out_bytes=int(payload["out_bytes"]),
                err_bytes=int(payload["err_bytes"]),
                truncated=bool(payload["truncated"]),
                phase=str(payload["phase"]),
                audit_written=bool(payload["audit_written"]),
                original_stop_reason=payload.get("original_stop_reason"),
                original_exit_code=payload.get("original_exit_code"),
            )
        except (KeyError, TypeError, ValueError) as exc:
            if isinstance(exc, AuditSchemaError):
                raise PhaseRecordCorrupt(f"terminal 的 (status, code) 表外：{exc}") from exc
            raise PhaseRecordCorrupt(f"terminal 凭据不完整：{exc}") from exc


@dataclass(frozen=True, slots=True)
class PhaseRecord:
    """一次执行的阶段记录（§2.5.5 的字段全集）。恢复只需它，不需要审计。"""

    request_id: str
    phase: str
    ts: str
    attempt_id: str
    session_id: str
    character: str
    request_digest: str
    turn_uid: str
    recipe_id: str
    #: 回合来源（v3 §2.11-V1）：恢复期写终态时按它标注审计。缺省 `user`——增补之前落盘
    #: 的记录全是用户来源，因此「读不到就按 user」对全部历史数据都成立。
    origin: str = ORIGIN_USER
    pid: int | None = None
    process_creation_time: int | None = None
    image_path: str | None = None
    stop_reason: str | None = None
    terminal: TerminalCredential | None = None
    v: int = 1

    def __post_init__(self) -> None:
        if type(self.request_id) is not str or not self.request_id:
            raise ValueError("request_id 必须是非空 str")
        if self.phase not in PHASES:
            raise ValueError(f"phase 不在 {list(PHASES)} 内：{self.phase!r}")
        if self.origin not in ORIGINS:
            raise ValueError(f"origin 不在 {list(ORIGINS)} 内：{self.origin!r}")
        if self.pid is not None and type(self.pid) is not int:
            raise ValueError("pid 必须是 int 或 None")
        if self.process_creation_time is not None and type(self.process_creation_time) is not int:
            raise ValueError("process_creation_time 必须是 int 或 None")
        if self.stop_reason is not None and self.stop_reason not in STOP_CODES:
            raise ValueError(f"stop_reason 不在停止原因族内：{self.stop_reason!r}")

    # ---- 推进 ------------------------------------------------------------

    def advance(self, phase: str, **changes: object) -> "PhaseRecord":
        """phase 只许前进（§2.5.5 单调）。回退抛 :class:`PhaseOrderError`。"""
        if phase not in PHASES:
            raise PhaseOrderError(f"未知 phase：{phase!r}")
        if PHASE_ORDER[phase] < PHASE_ORDER[self.phase]:
            raise PhaseOrderError(f"phase 不得回退：{self.phase} → {phase}")
        return replace(self, phase=phase, **changes)

    # ---- 序列化 ----------------------------------------------------------

    def to_json(self) -> dict:
        return {
            "v": self.v,
            "request_id": self.request_id,
            "phase": self.phase,
            "ts": self.ts,
            "attempt_id": self.attempt_id,
            "session_id": self.session_id,
            "character": self.character,
            "request_digest": self.request_digest,
            "turn_uid": self.turn_uid,
            "origin": self.origin,
            "recipe_id": self.recipe_id,
            "pid": self.pid,
            "process_creation_time": self.process_creation_time,
            "image_path": self.image_path,
            "stop_reason": self.stop_reason,
            "terminal": None if self.terminal is None else self.terminal.to_json(),
        }

    @classmethod
    def from_json(cls, payload: Mapping) -> "PhaseRecord":
        if not isinstance(payload, Mapping):
            raise PhaseRecordCorrupt("阶段记录必须是 JSON 对象")
        try:
            terminal_payload = payload.get("terminal")
            return cls(
                request_id=str(payload["request_id"]),
                phase=str(payload["phase"]),
                ts=str(payload["ts"]),
                attempt_id=str(payload.get("attempt_id") or ""),
                session_id=str(payload.get("session_id") or ""),
                character=str(payload.get("character") or ""),
                request_digest=str(payload.get("request_digest") or ""),
                turn_uid=str(payload.get("turn_uid") or ""),
                recipe_id=str(payload.get("recipe_id") or ""),
                origin=str(payload.get("origin", ORIGIN_USER) or ORIGIN_USER),
                pid=payload.get("pid"),
                process_creation_time=payload.get("process_creation_time"),
                image_path=payload.get("image_path"),
                stop_reason=payload.get("stop_reason"),
                terminal=None if terminal_payload is None else TerminalCredential.from_json(terminal_payload),
                v=int(payload.get("v", 1)),
            )
        except (KeyError, TypeError, ValueError) as exc:
            if isinstance(exc, PhaseRecordCorrupt):
                raise
            raise PhaseRecordCorrupt(f"阶段记录不完整：{exc}") from exc


class PhaseStore:
    """``<config.dir>/exec-inflight/<request_id>.json`` 的读写（临时文件 + fsync + 原子替换）。"""

    def __init__(self, config_dir: str, *, dirname: str = INFLIGHT_DIRNAME) -> None:
        if not os.path.isabs(str(config_dir)):
            raise ValueError("config_dir 必须是绝对路径")
        self.config_dir = str(config_dir)
        self.root = os.path.join(self.config_dir, dirname)
        self.corrupt_root = os.path.join(self.config_dir, INFLIGHT_CORRUPT_DIRNAME)

    def path_for(self, request_id: str) -> str:
        return os.path.join(self.root, f"{request_id}.json")

    def exists(self, request_id: str) -> bool:
        return os.path.exists(self.path_for(request_id))

    def write(self, record: PhaseRecord) -> None:
        """:raise PhaseRecordError: 任何一步失败（含 fsync）。"""
        target = self.path_for(record.request_id)
        temp = target + ".tmp"
        # 阶段记录与审计行同一编码面口径：孤立代理不能把写失败变成异常穿透
        # （`PhaseRecordError` 只覆盖 OSError）。
        text = json.dumps(utf8_safe_value(record.to_json()), ensure_ascii=False, sort_keys=False)
        payload = text.encode("utf-8")
        try:
            os.makedirs(self.root, exist_ok=True)
            with open(temp, "wb") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp, target)
        except OSError as exc:
            try:
                os.unlink(temp)
            except OSError:
                pass
            raise PhaseRecordError(f"阶段记录写入失败：{target}（{exc}）") from exc

    def load(self, request_id: str) -> PhaseRecord | None:
        """:raise PhaseRecordCorrupt: 文件在但读不出/不合法。"""
        target = self.path_for(request_id)
        try:
            with open(target, "rb") as handle:
                raw = handle.read()
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise PhaseRecordCorrupt(f"阶段记录不可读：{target}（{exc}）") from exc
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise PhaseRecordCorrupt(f"阶段记录不是合法 JSON：{target}（{exc}）") from exc
        record = PhaseRecord.from_json(payload)
        if record.request_id != request_id:
            raise PhaseRecordCorrupt(f"阶段记录的 request_id 与文件名不一致：{record.request_id!r} != {request_id!r}")
        return record

    def scan(self) -> tuple[list[PhaseRecord], list[str]]:
        """扫一遍 in-flight 目录：返回（可解析的记录, 损坏的 request_id 列表）。"""
        try:
            names = sorted(os.listdir(self.root))
        except FileNotFoundError:
            return [], []
        except OSError as exc:
            raise PhaseRecordCorrupt(f"in-flight 目录不可读：{self.root}（{exc}）") from exc
        records: list[PhaseRecord] = []
        corrupt: list[str] = []
        for name in names:
            if not name.endswith(".json"):
                continue
            request_id = name[: -len(".json")]
            try:
                record = self.load(request_id)
            except PhaseRecordCorrupt:
                corrupt.append(request_id)
                continue
            if record is not None:
                records.append(record)
        return records, corrupt

    def delete(self, request_id: str) -> bool:
        try:
            os.unlink(self.path_for(request_id))
        except FileNotFoundError:
            return True
        except OSError:
            return False
        return True

    def quarantine(self, request_id: str) -> str | None:
        """把损坏/未知 phase 的记录移进 ``exec-inflight-corrupt/`` 保留证据。"""
        source = self.path_for(request_id)
        try:
            os.makedirs(self.corrupt_root, exist_ok=True)
        except OSError:
            return None
        target = os.path.join(self.corrupt_root, os.path.basename(source))
        if os.path.exists(target):
            target = f"{target}.{int(time.time() * 1000)}"
        try:
            os.replace(source, target)
        except OSError:
            return None
        return target


# --------------------------------------------------------------------------
# 替身目录的确定性清扫（§2.6.4 末段）
# --------------------------------------------------------------------------

SANDBOX_DIRNAME = "exec-sandbox"


def sweep_orphan_sandboxes(
    config_dir: str,
    *,
    live_request_ids: Iterable[str],
    dispose=None,
) -> list[str]:
    """删掉没有 in-flight 记录对应的替身目录，返回被清扫的目录名。

    判定是**确定性**的（记录是否存在），不用任何时间阈值（§2.6.4 明令）。
    返回的名字由调用方记 `exec_anomaly(orphan_swept)`。
    """
    root = os.path.join(config_dir, SANDBOX_DIRNAME)
    try:
        names = sorted(os.listdir(root))
    except OSError:
        return []
    live = {str(item) for item in live_request_ids}
    swept: list[str] = []
    for name in names:
        if name in live:
            continue
        target = os.path.join(root, name)
        if dispose is not None:
            removed = bool(dispose(target))
        else:
            import shutil

            try:
                shutil.rmtree(target)
                removed = True
            except OSError:
                removed = not os.path.exists(target)
        if removed:
            swept.append(name)
    return swept
