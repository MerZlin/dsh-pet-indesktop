"""原生 Agent transcript 解析：只做格式到统一六态的映射，没有文件 IO、没有 Qt。

每个解析器返回 ``(state, tool)``；``state`` 为空表示这条记录不认识，调用方跳过。
统一的六态词汇与事件名映射仍以 ``protocol.py`` 为准。
"""

from __future__ import annotations

import json
import re

from .protocol import EVENT_STATES, SIX_STATES

_STATES = frozenset(SIX_STATES)
_AGY_SEP_RE = re.compile(r"[\s_\-/]+")
_AGY_EVENT_FIELDS = (
    "event",
    "hook_event_name",
    "hookEventName",
    "event_name",
    "eventName",
    "type",
    "name",
)
_AGY_TOOL_FIELDS = ("tool", "tool_name", "toolName")
_AGY_EVENT_MAP: dict[str, str] = {
    # thinking
    "thinking": "thinking",
    "userpromptsubmit": "thinking",
    "turnstart": "thinking",
    "usermessage": "thinking",
    # working
    "pretooluse": "working",
    "posttooluse": "working",
    "tool": "working",
    "toolcall": "working",
    "toolresult": "working",
    "working": "working",
    "running": "working",
    "busy": "working",
    "stepstart": "working",
    "stepend": "working",
    "commandrun": "working",
    "commanddone": "working",
    "assistantmessage": "working",
    # attention
    "approval": "attention",
    "waitingapproval": "attention",
    "ask": "attention",
    "attention": "attention",
    "question": "attention",
    "permissionrequest": "attention",
    "approvalasked": "attention",
    "approvalrequest": "attention",
    "questionrequested": "attention",
    # error
    "error": "error",
    "failed": "error",
    "failure": "error",
    "posttoolusefailure": "error",
    "stopfailure": "error",
    "executionfailed": "error",
    "llmerror": "error",
    # idle (busy -> idle triggers LinkEngine done confirmation cleanly)
    "stop": "idle",
    "completed": "idle",
    "complete": "idle",
    "done": "idle",
    "success": "idle",
    "turnend": "idle",
    "subagentstop": "idle",
    "idle": "idle",
    "sleeping": "idle",
    "sessionstart": "idle",
    "sessionend": "idle",
}


def _explicit(record: dict) -> str:
    value = str(record.get("state") or "").strip().lower()
    return value if value in _STATES else ""


def _event_state(record: dict) -> str:
    event = str(record.get("event") or record.get("type") or "").strip()
    if not event:
        return ""
    return EVENT_STATES.get(event) or EVENT_STATES.get(event.lower()) or ""


def _cursor_content(record: dict):
    message = record.get("message")
    if isinstance(message, dict):
        message = message.get("content")
    return message if isinstance(message, list) else []


def parse_cursor_line(record: dict) -> tuple[str, str]:
    """Cursor agent-transcripts：user→thinking、assistant+tool_use→working、纯文本→idle。"""
    if not isinstance(record, dict):
        return "", ""
    explicit = _explicit(record)
    if explicit:
        return explicit, ""
    role = str(record.get("role") or "").strip().lower()
    if role == "user":
        return "thinking", ""
    if role == "assistant":
        for block in _cursor_content(record):
            if isinstance(block, dict) and block.get("type") == "tool_use":
                return "working", str(block.get("name") or "").strip()
        return "idle", ""
    return _event_state(record), ""


def parse_codex_line(record: dict) -> str:
    """rollout jsonl：只认 ``event_msg.payload.type`` 的生命周期记录。"""
    if not isinstance(record, dict):
        return ""
    explicit = _explicit(record)
    if explicit:
        return explicit
    if str(record.get("type") or "") != "event_msg":
        return ""
    payload = record.get("payload")
    kind = str(payload.get("type") or "") if isinstance(payload, dict) else ""
    return {
        "task_started": "working",
        "user_message": "thinking",
        "agent_reasoning": "thinking",
        "agent_message": "working",
        "task_complete": "idle",
        "turn_aborted": "idle",
        "error": "error",
    }.get(kind, "")


def parse_opencode_row(event_type: str, data) -> tuple[str, str]:
    """OpenCode event 表：message / part / session 三类记录。"""
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except (TypeError, ValueError):
            return "", ""
    if not isinstance(data, dict):
        return "", ""
    kind = str(event_type or "")
    if kind.startswith("message.updated"):
        role = str((data.get("info") or {}).get("role") or "")
        return ("thinking", "") if role == "user" else ("", "")
    if kind.startswith("message.part.updated"):
        part = data.get("part") if isinstance(data.get("part"), dict) else {}
        part_type = str(part.get("type") or "")
        if part_type == "step-finish" and str(part.get("reason") or "") == "tool-calls":
            return "", ""
        if part_type == "tool":
            return "working", str(part.get("tool") or "").strip()
        return {
            "step-start": ("working", ""),
            "reasoning": ("thinking", ""),
            "step-finish": ("idle", ""),
        }.get(part_type, ("", ""))
    if kind.startswith("session.created"):
        return "idle", ""
    return "", ""


def _agy_tool_name(record: dict) -> str:
    for field in _AGY_TOOL_FIELDS:
        value = str(record.get(field) or "").strip()
        if value:
            return value
    tool_calls = record.get("tool_calls")
    if isinstance(tool_calls, list):
        for item in tool_calls:
            if not isinstance(item, dict):
                continue
            fn = item.get("function")
            if isinstance(fn, dict) and fn.get("name"):
                return str(fn["name"]).strip()
            name = str(item.get("name") or item.get("tool") or "").strip()
            if name:
                return name
    func_call = record.get("function_call")
    if isinstance(func_call, dict) and func_call.get("name"):
        return str(func_call["name"]).strip()
    for block in _cursor_content(record):
        if isinstance(block, dict) and block.get("type") in ("tool_use", "function_call"):
            name = str(block.get("name") or "").strip()
            if name:
                return name
    content = record.get("content")
    if isinstance(content, list):
        for block in content:
            if isinstance(block, dict) and block.get("type") in ("tool_use", "function_call"):
                name = str(block.get("name") or "").strip()
                if name:
                    return name
    return ""


def _has_agy_tool_call(record: dict) -> bool:
    if isinstance(record.get("tool_calls"), list) and record["tool_calls"]:
        return True
    if isinstance(record.get("function_call"), dict) and record["function_call"]:
        return True
    for blocks in (_cursor_content(record), record.get("content")):
        if isinstance(blocks, list):
            for block in blocks:
                if isinstance(block, dict) and block.get("type") in (
                    "tool_use",
                    "function_call",
                ):
                    return True
    return False


def parse_agy_line(record: dict) -> tuple[str, str]:
    """Antigravity (AGY) 事件与本地 transcript 解析。

    同时兼容：
    1. AGY hook / ``agy-events.jsonl``（显式六态或 ``event`` / ``hook_event_name``）；
    2. Antigravity 只读本地会话日志 ``transcript.jsonl``（``role`` + ``tool_calls``）。
    不认识的记录返回 ``("", "")``，绝不默认当成 ``working``。
    """
    if not isinstance(record, dict):
        return "", ""
    tool = _agy_tool_name(record)
    explicit = _explicit(record)
    if explicit:
        return explicit, tool
    for field in _AGY_EVENT_FIELDS:
        raw = str(record.get(field) or "").strip()
        if not raw:
            continue
        canonical = _AGY_SEP_RE.sub("", raw.lower())
        mapped = _AGY_EVENT_MAP.get(canonical, "")
        if mapped:
            return mapped, ("" if mapped == "idle" else tool)
    role = str(record.get("role") or "").strip().lower()
    if role == "user":
        return "thinking", ""
    if role == "tool":
        return "working", tool
    if role == "assistant":
        if _has_agy_tool_call(record):
            return "working", tool
        return "idle", ""
    return "", ""

