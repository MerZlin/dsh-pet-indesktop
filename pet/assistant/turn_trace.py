# -*- coding: utf-8 -*-
"""只读回合轨迹导出：从既有 Turn Journal 读出可判分的事实。

**它不改 journal**：不写文件、不升级 schema、不碰提示词，只做一次读盘 + 纯函数折叠。
导出内容刻意很窄——调用序号、工具名、结果码、是否未知、耗时桶；**不导出**参数正文、
工具输出、会话目录/工作区路径、provider 端点或任何凭据样串。

三条口径：

1. **空 journal 不炸**：没有文件就是 ``journal_state="missing"`` 的空轨迹；
2. **未闭合 = unknown**：``tool_call.started`` 没有配对 ``result`` 的调用只能是
   unknown，绝不猜成功或失败（与 ``turn_journal`` 的既有事实口径一致）；
3. **耗时桶**：优先用 journal 事件里可选的 ``duration_ms``（若有），否则从既有审计
   行按 turn/session/工具/结果码**尽力匹配**；两边都没有证据 → ``unknown``，不编造。

``python -m pet.assistant.turn_trace --session S --turn T --json`` 输出单行 JSON；
``--json`` 的每一行都可以被 ``json.loads``。没有 ``--json`` 时输出缩进 JSON。
"""

from __future__ import annotations

import json
import logging
import re
import sys
from pathlib import Path

from . import turn_journal
from .namespace import ASSISTANT_NAMESPACE

log = logging.getLogger(__name__)

SCHEMA = "pet.turn_trace/1"
UNKNOWN = "unknown"
REDACTED = "redacted"

DURATION_FAST = "fast"
DURATION_MEDIUM = "medium"
DURATION_SLOW = "slow"
DURATION_UNKNOWN = "unknown"
DURATION_BUCKETS = (DURATION_FAST, DURATION_MEDIUM, DURATION_SLOW, DURATION_UNKNOWN)

FAST_MS = 1_000.0
MEDIUM_MS = 10_000.0

#: 这些标记命中即整段替换（不截断成"看起来不像 Key"的残片）。
_SECRET_MARKERS = (
    "sk-", "bearer", "authorization", "api_key", "apikey", "api-key",
    "access_token", "access-key", "token=", "key=", "password", "secret",
)
#: 标识字符集：工具名/原因码只会是这些字符；路径、URL、query 一律不在其中。
_LABEL_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}$")
_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
#: 认得的终态字面量。前四个是产品四值（`turn_journal.OUTCOMES`），第五个是 Harness
#: 的第五终态 `delivered_unverified`（W30-N07，2026-11-17）：轨迹要能如实写出"已交付、
#: 未核验"，把它拍成 `unknown` 就是丢掉这条事实（它是这条轨迹最要紧的一格）。
_TERMINALS = frozenset({"completed", "failed", "stopped", "abandoned",
                        "delivered_unverified", "unknown"})
_JOURNAL_STATES = frozenset({
    "missing", "ok", "legacy", "corrupt", "unsupported", "oversize",
    "incomplete", "dispatch", "unreadable",
})
_AUDIT_FILE_NAME = "chat-agent-audit.jsonl"
_MAX_AUDIT_LINES = 5_000


# ---------------------------------------------------------------- 脱敏 / 桶
def _safe_id(value) -> str:
    text = str(value or "")
    if not text:
        return ""
    return text if _ID_RE.match(text) else REDACTED


def _safe_label(value, *, fallback=UNKNOWN) -> str:
    """工具名/原因码：只留标识字符，命中路径或凭据样串就整段替换。"""
    text = str(value or "").strip()
    if not text:
        return fallback
    low = text.lower()
    if any(marker in low for marker in _SECRET_MARKERS):
        return REDACTED
    if any(marker in text for marker in ("/", "\\", ":", "..", "~")):
        return REDACTED
    if not _LABEL_RE.match(text):
        return REDACTED
    return text


def _safe_terminal(value) -> str:
    text = str(value or "")
    return text if text in _TERMINALS else UNKNOWN


def _safe_journal_state(value) -> str:
    text = str(value or "")
    return text if text in _JOURNAL_STATES else "unreadable"


def _duration_ms(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if number < 0 or number != number:
        return None
    return number


def duration_bucket(ms) -> str:
    """毫秒 → 桶；没有证据就是 unknown（不把 0 当成"很快"）。"""
    value = _duration_ms(ms)
    if value is None:
        return DURATION_UNKNOWN
    if value < FAST_MS:
        return DURATION_FAST
    if value < MEDIUM_MS:
        return DURATION_MEDIUM
    return DURATION_SLOW


# ---------------------------------------------------------------- 纯折叠
def _empty_counts():
    return {
        "calls": 0,
        "known": 0,
        "unknown": 0,
        "omitted_unknown": 0,
        "duration": {bucket: 0 for bucket in DURATION_BUCKETS},
    }


def _empty_trace(session_id="", turn_id="", *, journal_state="missing") -> dict:
    return {
        "schema": SCHEMA,
        "session_id": _safe_id(session_id),
        "turn_id": _safe_id(turn_id),
        "journal_state": _safe_journal_state(journal_state),
        "terminal": UNKNOWN,
        "generation_code": "",
        "incomplete": False,
        "workspace_changed": False,
        "calls": [],
        "counts": _empty_counts(),
        "totals": {"calls": 0, "completed_tools": 0, "failed_tools": 0, "unknown": 0},
        "omitted_calls": 0,
        "details_complete": journal_state == "missing",
    }


def _inline_durations(events) -> dict:
    """journal 事件里**可选**的耗时字段（有就信，没有就 None；不改 schema）。"""
    found: dict[str, float] = {}
    for event in events or ():
        if not isinstance(event, dict) or event.get("kind") != turn_journal.EVENT_TOOL_CALL:
            continue
        if event.get("phase") != turn_journal.TOOL_RESULT:
            continue
        invocation = str(event.get("invocation_id") or event.get("call_id") or "")
        if not invocation:
            continue
        value = _duration_ms(event.get("duration_ms"))
        if value is None:
            value = _duration_ms(event.get("elapsed_ms"))
        if value is not None:
            found[invocation] = value
    return found


def _matching_audit_rows(folded, rows) -> list[dict]:
    allowed = []
    for row in rows or ():
        if not isinstance(row, dict):
            continue
        turn = str(row.get("turn") or "")
        session = str(row.get("session") or "")
        if turn and folded.turn_id and turn != folded.turn_id:
            continue
        if session and folded.session_id and session != folded.session_id:
            continue
        allowed.append(row)
    return allowed


def _pick_duration(rows, used, *, tool, ok, code):
    """从审计行里尽力匹配一次调用；匹配不到就是 None（bucket=unknown）。"""
    candidates = [index for index, row in enumerate(rows)
                  if not used[index] and str(row.get("tool") or "") == tool]
    if not candidates:
        return None
    for index in candidates:
        row = rows[index]
        row_code = str(row.get("code") or "")
        if bool(row.get("ok")) == bool(ok) and row_code == code:
            used[index] = True
            return _duration_ms(row.get("duration_ms"))
    index = candidates[0]
    used[index] = True
    return _duration_ms(rows[index].get("duration_ms"))


def _call_record(*, seq, tool, code, ok, unknown, bucket) -> dict:
    return {
        "seq": int(seq),
        "tool": _safe_label(tool),
        "code": _safe_label(code, fallback=UNKNOWN),
        "ok": None if ok is None else bool(ok),
        "state": UNKNOWN if unknown else "result",
        "unknown": bool(unknown),
        "duration_bucket": bucket if bucket in DURATION_BUCKETS else DURATION_UNKNOWN,
    }


def trace_from_fold(folded, *, audit_rows=()) -> dict:
    """纯函数导出：calls/counts 仍只描述展示清单，totals 读取 fold 总账。

    omitted_calls 保留 journal 的省略计数；details_complete 单独表明明细是否完整。
    unknown 与 fold 一致，在 omitted_open_calls 存在时只是未知调用数的下限。
    """
    if folded is None:
        return _empty_trace()
    inline = _inline_durations(getattr(folded, "events", ()))
    rows = _matching_audit_rows(folded, audit_rows)
    used = [False] * len(rows)
    calls: list[dict] = []
    counts = _empty_counts()
    seen: set[str] = set()
    seq = 0

    for entry in getattr(folded, "tool_calls", ()) or ():
        if not isinstance(entry, dict):
            continue
        invocation = str(entry.get("invocation_id") or entry.get("call_id") or "")
        if invocation:
            seen.add(invocation)
        seq += 1
        state = str(entry.get("state") or "")
        unknown = state != turn_journal.TOOL_RESULT
        ok = None if unknown else bool(entry.get("ok"))
        code = str(entry.get("code") or "")
        if unknown:
            code = UNKNOWN
        elif not code:
            code = "ok" if ok else "failed"
        ms = inline.get(invocation)
        if ms is None and not unknown:
            ms = _pick_duration(rows, used, tool=str(entry.get("tool") or ""),
                                ok=ok, code=code)
        bucket = duration_bucket(ms)
        calls.append(_call_record(
            seq=seq, tool=entry.get("tool"), code=code, ok=ok,
            unknown=unknown, bucket=bucket))
        counts["known" if not unknown else "unknown"] += 1
        counts["duration"][bucket] += 1

    for invocation in getattr(folded, "open_calls", ()) or ():
        name = str(invocation or "")
        if not name or name in seen:
            continue
        seq += 1
        calls.append(_call_record(
            seq=seq, tool="", code=UNKNOWN, ok=None, unknown=True,
            bucket=DURATION_UNKNOWN))
        counts["unknown"] += 1
        counts["duration"][DURATION_UNKNOWN] += 1

    omitted = max(0, int(getattr(folded, "omitted_open_calls", 0) or 0))
    counts["omitted_unknown"] = omitted
    counts["calls"] = len(calls)
    completed = max(0, int(getattr(folded, "completed_tools", 0) or 0))
    failed = max(0, int(getattr(folded, "failed_tools", 0) or 0))
    unknown = max(0, int(getattr(folded, "unknown_tools", 0) or 0))
    omitted_calls = max(0, int(getattr(folded, "omitted_calls", 0) or 0))
    incomplete = bool(
        getattr(folded, "coverage_incomplete", False)
        or getattr(folded, "incomplete", False))

    return {
        "schema": SCHEMA,
        "session_id": _safe_id(getattr(folded, "session_id", "")),
        "turn_id": _safe_id(getattr(folded, "turn_id", "")),
        "journal_state": _safe_journal_state(getattr(folded, "read_state", "ok")),
        "terminal": _safe_terminal(
            getattr(folded, "generation_terminal", "")
            or getattr(folded, "terminal", "")),
        "generation_code": _safe_label(
            getattr(folded, "generation_code", "") or "", fallback=""),
        "incomplete": incomplete,
        "workspace_changed": bool(getattr(folded, "workspace_changed", False)),
        "calls": calls,
        "counts": counts,
        "totals": {
            "calls": completed + failed + unknown,
            "completed_tools": completed,
            "failed_tools": failed,
            "unknown": unknown,
        },
        "omitted_calls": omitted_calls,
        "details_complete": not (incomplete or omitted_calls or omitted),
    }


# ---------------------------------------------------------------- 读盘
def _default_audit_path(config) -> Path | None:
    try:
        from ..chat.agent_tools import AUDIT_FILE_NAME

        name = AUDIT_FILE_NAME
    except Exception:  # noqa: BLE001 - 读侧不因导入失败而改变事实
        name = _AUDIT_FILE_NAME
    directory = str(getattr(config, "dir", "") or "").strip()
    if not directory:
        return None
    return Path(directory) / name


def _read_audit_rows(path, *, turn_id, session_id) -> list[dict]:
    if path is None:
        return []
    rows: list[dict] = []
    try:
        with Path(path).open("r", encoding="utf-8", errors="replace") as handle:
            for index, line in enumerate(handle):
                if index >= _MAX_AUDIT_LINES:
                    break
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except (TypeError, ValueError):
                    continue
                if not isinstance(row, dict):
                    continue
                row_turn = str(row.get("turn") or "")
                row_session = str(row.get("session") or "")
                if row_turn and row_turn != str(turn_id or ""):
                    continue
                if row_session and row_session != str(session_id or ""):
                    continue
                rows.append(row)
    except OSError:
        return []
    return rows


def export_turn(config, session_id, turn_id, *, character_id=ASSISTANT_NAMESPACE,
                audit_path=None, audit_rows=None) -> dict:
    """读一个回合并导出轨迹；**只读**，任何异常都退化成诚实空轨迹。"""
    try:
        folded = turn_journal.load_turn(
            config, session_id, turn_id, character_id=character_id)
    except Exception:  # noqa: BLE001 - 坏配置/坏流水不许让"看一眼"变成崩溃
        log.warning("回合轨迹读取失败（按不可读的空轨迹处理）", exc_info=True)
        return _empty_trace(session_id, turn_id, journal_state="unreadable")
    if folded is None:
        return _empty_trace(session_id, turn_id, journal_state="missing")
    if audit_rows is None:
        path = Path(audit_path) if audit_path is not None else _default_audit_path(config)
        audit_rows = _read_audit_rows(path, turn_id=turn_id, session_id=session_id)
    return trace_from_fold(folded, audit_rows=audit_rows)


# ---------------------------------------------------------------- CLI
_TOOL_USAGE = (
    "用法: python -m pet.assistant.turn_trace --session SESSION --turn TURN "
    "[--json] [--base DIR] [--audit PATH]"
)


def _parse(argv) -> dict:
    args = {"session": "", "turn": "", "base": "", "audit": "", "json": False,
            "help": False}
    index = 0
    while index < len(argv):
        token = str(argv[index])
        if token in ("-h", "--help"):
            args["help"] = True
            index += 1
            continue
        if token == "--json":
            args["json"] = True
            index += 1
            continue
        if token in ("--session", "--turn", "--base", "--audit"):
            if index + 1 >= len(argv):
                raise ValueError(f"{token} 缺少参数")
            args[token[2:]] = str(argv[index + 1])
            index += 2
            continue
        if token.startswith("--session="):
            args["session"] = token.split("=", 1)[1]
            index += 1
            continue
        if token.startswith("--turn="):
            args["turn"] = token.split("=", 1)[1]
            index += 1
            continue
        if token.startswith("--base="):
            args["base"] = token.split("=", 1)[1]
            index += 1
            continue
        if token.startswith("--audit="):
            args["audit"] = token.split("=", 1)[1]
            index += 1
            continue
        raise ValueError(f"未知参数：{token}")
    if not args["help"] and (not args["session"] or not args["turn"]):
        raise ValueError("--session 与 --turn 都必填")
    return args


def _safe_error(exc) -> str:
    text = f"{type(exc).__name__}: {exc}"
    text = re.sub(r"(?i)(sk-[A-Za-z0-9_-]+|bearer\s+\S+|"
                  r"(?:api[_-]?key|token|password)\s*[=:]\s*\S+)", "[redacted]", text)
    return text[:300]


def main(argv=None, *, stdout=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    stream = stdout or sys.stdout
    try:
        args = _parse(argv)
    except ValueError as exc:
        print(f"turn_trace: {_safe_error(exc)}", file=sys.stderr)
        return 2
    if args["help"]:
        print(_TOOL_USAGE, file=stream)
        return 0
    try:
        from ..config import Config

        config = Config(base=args["base"]) if args["base"] else Config()
        trace = export_turn(
            config, args["session"], args["turn"],
            audit_path=args["audit"] or None,
        )
    except Exception as exc:  # noqa: BLE001 - CLI 不许把路径/凭据带进 stdout
        print(f"turn_trace: {_safe_error(exc)}", file=sys.stderr)
        return 2
    if args["json"]:
        print(json.dumps(trace, ensure_ascii=False, sort_keys=True), file=stream)
    else:
        print(json.dumps(trace, ensure_ascii=False, indent=2, sort_keys=True), file=stream)
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
