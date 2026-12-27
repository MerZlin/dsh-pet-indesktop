"""把 Harness 投影字段映射成用户能读、且不暴露内部 id/临时根的中文视图数据（纯函数，零 Qt）。"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Mapping

from .. import harness_projection as hp
from .. import task_tree as tt

APPROVAL_SCOPE_TEXT = "本次会话 30 分钟内，同一个工具同一版本对同一目标免询问"

TOOL_VERBS = {
    **dict(hp.TOOL_LABELS),
    "fs.delete": "删除文件",
    "fs.move": "移动文件",
    "fs.copy": "复制文件",
    "task.spawn": "派出子任务",
    "task.read": "读取子任务进展",
    "task.list": "查看子任务列表",
    "task.cancel": "停止子任务",
    "exec.run": "运行命令",
    "shell.run": "运行命令",
    "bash": "运行命令",
    "web.search": "搜索网页",
    "web.fetch": "读取网页",
    "memory.search": "检索记忆",
    "memory.remember": "记住内容",
    "memory.write": "写入记忆",
    "plan.update": "更新计划",
    "plan.read": "读取计划",
    "todo.update": "更新任务清单",
    "exec.start": "后台运行命令",
    "exec.list": "查看后台命令",
    "exec.stop": "停止后台命令",
    "goal.create": "创建目标",
    "goal.update": "更新目标",
    "goal.list": "查看目标",
    "goal.read": "读取目标",
    "recall": "回忆上下文",
    "skill.list": "查看技能",
    "skill.read": "读取技能",
    "skill.update": "更新技能",
    "memory.query": "查询记忆",
    "memory.read": "读取记忆",
    "user.ask": "向你提问",
    "wait": "等待结果",
    "task.merge": "合并子任务结果",
    "task.resume": "继续子任务",
    "task.send": "给子任务发消息",
}

_RUN_STATES = frozenset({"intent", "authorized", "started", "running"})
_TASK_TOOLS = frozenset({"task.spawn", "task.read", "task.list", "task.cancel"})
_ID_LINE_RE = re.compile(r"task\.spawn:session:\S+|session:[0-9a-fA-F]{12,}|task:\d+-\d+|\bturn-[0-9a-f]{10,}\b")
_TASK_NOTE_RE = re.compile(r"^task\s+\S+:\s*(.+)$", re.S)


def is_internal_task_tool(tool_name: str) -> bool:
    return str(tool_name or "") in _TASK_TOOLS


def verb_for_tool(tool_name: str) -> str:
    name = str(tool_name or "").strip()
    if name in TOOL_VERBS:
        return TOOL_VERBS[name]
    if name.startswith("mcp"):
        tail = name.split("__")[-1].split(".")[-1]
        tail = tail.replace("_", " ").strip()
        if tail:
            return f"调用 {tail}"
    return "调用工具"


def icon_for_tool(tool_name: str) -> str:
    name = str(tool_name or "").lower()
    if name.startswith("exec") or "shell" in name or "bash" in name or "terminal" in name:
        return "terminal"
    if "search" in name or "glob" in name or "grep" in name:
        return "search"
    if name.startswith("web") or "http" in name or "fetch" in name:
        return "external"
    if "plan" in name or "doc" in name:
        return "file-text"
    return "file"


def clean_target_text(raw, workspace: str = "") -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    if _ID_LINE_RE.search(text) or text.startswith("task:"):
        return ""
    norm = text.replace("\\", "/")
    ws = str(workspace or "").strip().replace("\\", "/").rstrip("/")
    looks_path = bool(re.match(r"^[A-Za-z]:/", norm)) or norm.startswith("/") or ("\\" in text)
    if looks_path:
        rel = ""
        if ws:
            try:
                r = os.path.relpath(norm, ws).replace("\\", "/")
                if r != ".." and not r.startswith("../"):
                    rel = r
            except ValueError:
                pass
        if rel:
            return rel if len(rel) <= 80 else "…" + rel[-79:]
        tail = norm.rstrip("/").rsplit("/", 1)[-1] or norm
        return tail if len(tail) <= 72 else tail[:69] + "…"
    compact = " ".join(text.split())
    return compact if len(compact) <= 72 else compact[:69] + "…"


def clean_detail_text(raw, workspace: str = "") -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    ws = str(workspace or "").strip().replace("\\", "/").rstrip("/")
    norm = text.replace("\\", "/")
    if ws:
        norm = norm.replace(ws + "/", "./").replace(ws, ".")
    norm = _ID_LINE_RE.sub("（内部标识）", norm)
    return norm


_MACHINE_PHASE_NOTES = frozenset({
    "model", "llm", "tool", "tools", "tool_call", "tool_use", "request",
    "response", "turn", "step", "thinking", "generating",
})
_SPAWN_TASK_JSON_RE = re.compile(r'"task"\s*:\s*"((?:[^"\\]|\\.)*)"')
_SPAWN_CHILD_ID_RE = re.compile(r"\bchild\s+(task:[A-Za-z0-9._-]+)")


def clean_child_note(raw) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    m = _TASK_NOTE_RE.match(text)
    if m:
        text = m.group(1).strip()
    text = _ID_LINE_RE.sub("", text)
    text = re.sub(r"\btaskId=\S+|\btask_id=\S+", "", text)
    text = " ".join(text.split()).strip(" ·")
    if text.lower() in _MACHINE_PHASE_NOTES:
        return ""
    return text


def format_duration_ms(ms) -> str:
    try:
        val = int(ms or 0)
    except (TypeError, ValueError):
        return ""
    if val <= 0:
        return ""
    sec = val / 1000.0
    if sec < 1:
        return "<1s"
    if sec < 60:
        return f"{sec:.0f}s" if abs(sec - round(sec)) < 0.05 else f"{sec:.1f}s"
    return f"{int(sec // 60)}m{int(sec % 60):02d}s"


def tool_visual_state(row) -> str:
    outcome = str(getattr(row, "outcome", "") or "")
    if outcome == "succeeded":
        return "done"
    if outcome in ("failed", "outcome_unknown"):
        return "failed"
    if outcome in ("not_started", "cancelled_quiescent"):
        return "queued"
    state = str(getattr(row, "state", "") or "")
    if state in _RUN_STATES and outcome != "succeeded":
        return "running"
    return "queued"


_VAGUE_ERROR_CLASS_LABELS = frozenset({"外部错误", "内部错误", "原因未明"})


def tool_meta_text(row) -> str:
    outcome = str(getattr(row, "outcome", "") or "")
    code = getattr(row, "exit_code", None)
    code_appended = False
    if outcome == "succeeded":
        dur = getattr(row, "duration_ms", None)
        text = format_duration_ms(dur) if dur else "完成"
    elif outcome == "failed":
        raw_err = str(getattr(row, "error_text", "") or "")
        if isinstance(code, int) and code != 0 and raw_err in _VAGUE_ERROR_CLASS_LABELS:
            text = f"退出码 {code}"
            code_appended = True
        else:
            text = raw_err or "失败"
    elif outcome == "outcome_unknown":
        text = "结果未知"
    elif outcome == "not_started":
        text = "未执行"
    elif outcome == "cancelled_quiescent":
        text = "已停下"
    elif str(getattr(row, "state", "") or "") in _RUN_STATES:
        text = "运行中"
    else:
        text = "待执行"
    if isinstance(code, int) and code != 0 and not code_appended:
        text = f"{text} · 退出码 {code}"
    if bool(getattr(row, "truncated", False)):
        text += " · 已截断"
    return text


def digest_of(row) -> str:
    ref = getattr(row, "output_ref", None)
    if isinstance(ref, Mapping):
        return str(ref.get("digest") or ref.get("blobId") or ref.get("blob_id") or "")
    return ""


def _exec_command_display(arguments_preview: str, raw_target: str, workspace: str) -> tuple[str, str]:
    """返回 `(详情可复制完整命令, 行标题简短目标)`：从参数预览还原程序名+参数，隐藏系统全路径噪音。"""
    try:
        data = json.loads(str(arguments_preview or ""))
    except Exception:
        data = None
    if isinstance(data, Mapping):
        prog = str(data.get("program") or "").strip()
        args = data.get("args")
        if prog and isinstance(args, list):
            prog_name = prog.replace("\\", "/").rsplit("/", 1)[-1] or prog
            clean_args = [str(a) for a in args]
            formatted = []
            for a in clean_args:
                formatted.append(f'"{a}"' if a and (" " in a or "\t" in a) and not a.startswith('"') else a)
            if prog_name.lower() in ("cmd", "cmd.exe") and clean_args and clean_args[0].lower() == "/c":
                inner = " ".join(clean_args[1:]).strip()
                cmd_full = f"{prog_name} /c {inner}" if inner else f"{prog_name} /c"
                short = " ".join(inner.split()) if inner else cmd_full
            else:
                cmd_full = " ".join([prog_name] + formatted)
                short = " ".join(cmd_full.split())
            if len(short) > 72:
                short = short[:69].rstrip() + "…"
            return cmd_full, short
    command = clean_detail_text(raw_target, workspace)
    return command, clean_target_text(raw_target, workspace)


def format_tool_full_output(text: str) -> str:
    """exec 结果 blob JSON 提取 stdout/stderr 与退出码；非 exec 信封原样返回，不破坏结构化工具输出。"""
    raw = str(text or "")
    try:
        data = json.loads(raw)
    except Exception:
        return raw
    if not isinstance(data, Mapping) or ("stdoutText" not in data and "stderrText" not in data):
        return raw
    parts = []
    if "exitCode" in data and isinstance(data.get("exitCode"), int):
        parts.append(f"退出码 {data['exitCode']}")
    head = " · ".join(parts)
    out = str(data.get("stdoutText") or "")
    err = str(data.get("stderrText") or "")
    blocks = []
    if out.strip():
        blocks.append("标准输出：\n" + out.rstrip())
    if err.strip():
        blocks.append("标准错误：\n" + err.rstrip())
    if not blocks:
        blocks.append("（无标准输出/错误输出文本）")
    body = "\n\n".join(blocks)
    return f"{head}\n\n{body}" if head else body


def _clean_exec_summary(summary: str) -> str:
    """把 `exit Some(N); stdout X byte(s)…(sha256…); [告警]; workspace:…` 翻成人话，保留安全告警段。"""
    s = str(summary or "").strip()
    m = re.search(r"\bexit\s+Some\((-?\d+)\)", s)
    if not m:
        return s
    code = int(m.group(1))
    parts = [f"退出码 {code}"]
    ms_out = re.search(r"stdout\s+(\d+)\s+byte", s)
    ms_err = re.search(r"stderr\s+(\d+)\s+byte", s)
    n_out = int(ms_out.group(1)) if ms_out else 0
    n_err = int(ms_err.group(1)) if ms_err else 0
    if n_out:
        parts.append(f"标准输出 {n_out} 字节")
    if n_err:
        parts.append(f"标准错误 {n_err} 字节")
    if not n_out and not n_err:
        parts.append("无标准输出/错误输出")
    head = " · ".join(parts)
    extra = []
    for seg in s.split("; ")[1:]:
        seg = seg.strip()
        if not seg or seg.lower().startswith("workspace:"):
            continue
        if "byte(" in seg and "captured (sha256" in seg:
            continue
        extra.append(seg)
    return "\n".join([head] + extra) if extra else head


def tool_trace_spec(row, workspace: str = "", default_expanded: bool | None = None) -> dict:
    name = str(getattr(row, "tool_name", "") or "")
    raw_target = str(getattr(row, "target", "") or "")
    target = clean_target_text(raw_target, workspace)
    verb = verb_for_tool(name)
    state = tool_visual_state(row)
    is_exec = icon_for_tool(name) == "terminal"
    short_target = target
    if is_exec and (raw_target or getattr(row, "arguments_preview", "")):
        command, short_target = _exec_command_display(
            str(getattr(row, "arguments_preview", "") or ""), raw_target, workspace)
        target = short_target
    else:
        command = ""
    raw_summary = str(getattr(row, "summary", "") or "")
    summary = clean_detail_text(_clean_exec_summary(raw_summary) if is_exec else raw_summary, workspace)
    err = str(getattr(row, "error_text", "") or "")
    detail_line = str(getattr(row, "step_detail", "") or "")
    code = getattr(row, "exit_code", None)
    vague_redundant = (
        err in _VAGUE_ERROR_CLASS_LABELS and isinstance(code, int) and code != 0
    )
    out_parts = []
    if summary and summary != target and summary != command:
        out_parts.append(summary)
    if err and not (is_exec and vague_redundant) and err not in " ".join(out_parts):
        out_parts.append(f"原因：{err}")
    if (detail_line and detail_line != err
            and detail_line not in " ".join(out_parts)
            and not (is_exec and vague_redundant and detail_line in _VAGUE_ERROR_CLASS_LABELS)):
        out_parts.append(detail_line)
    if not out_parts and not command:
        rel = target or clean_target_text(raw_target, workspace)
        out_parts.append(f"对象：{rel}" if rel else f"状态：{tool_meta_text(row)}")
    output = "\n".join(out_parts)
    if len(output) > 1600:
        output = output[:1590] + "…"
    if default_expanded is not None:
        expanded = bool(default_expanded)
    elif state == "failed":
        expanded = True
    elif state == "running" and is_exec and bool(command.strip()):
        expanded = True
    else:
        expanded = False
    meta = tool_meta_text(row)
    if state == "failed" and len(meta) > 12:
        meta = "失败"
    return {
        "key": str(getattr(row, "operation_id", "") or f"{name}:{id(row)}"),
        "kind_icon": icon_for_tool(name),
        "verb": verb,
        "target": target,
        "state": state,
        "meta": meta,
        "command": command[:1200],
        "output": output,
        "expanded": expanded,
        "full_digest": digest_of(row),
    }


def fish_row_view(child, index: int = 0, objective: str = "") -> dict:
    status = str(getattr(child, "status", "") or "unknown")
    lane_pos = 45
    if status in tt.LIVE_STATUSES:
        ui_state = "running"
        lane_pos = (46, 58, 38, 64, 52)[index % 5]
    elif status == "queued":
        ui_state = "queued"
        lane_pos = min(18, 8 + index * 2)
    elif status in tt.DELIVERED_STATUSES or status == "settled":
        ui_state = "done"
        lane_pos = 100
    elif status in tt.FAILED_STATUSES:
        ui_state = "failed"
        lane_pos = 42
    elif status == "cancelled":
        ui_state = "stopped"
        lane_pos = 32
    else:
        ui_state = "queued"
        lane_pos = 30

    progress_note = clean_child_note(getattr(child, "progress_note", ""))
    note = clean_child_note(getattr(child, "note", ""))
    refusal = clean_child_note(getattr(child, "refusal", ""))
    role_name = str(getattr(child, "role_name", "") or "").strip()
    model_id = str(getattr(child, "model_id", "") or "").strip()

    order_no = int(getattr(child, "order", index) or 0) + 1
    fallback_task = {
        "running": f"第 {order_no} 个子任务正在执行",
        "queued": f"第 {order_no} 个子任务排队等待名额",
        "done": f"第 {order_no} 个子任务已交回结果",
        "failed": f"第 {order_no} 个子任务未能完成",
        "stopped": f"第 {order_no} 个子任务已停止",
    }[ui_state]
    objective_text = " ".join(str(objective or "").split()).strip()
    task_text = objective_text or progress_note or note or refusal or fallback_task
    if len(task_text) > 96:
        task_text = task_text[:93] + "…"

    dur = format_duration_ms(getattr(child, "wall_clock_ms", 0))
    meta_text = str(getattr(child, "status_text", "") or tt.STATUS_TEXT.get(status, status))
    if dur:
        meta_text = f"{meta_text} · {dur}"

    stoppable = status in tt.STOPPABLE_STATUSES and not bool(getattr(child, "cancel_requested", False))
    if bool(getattr(child, "cancel_requested", False)) and status in tt.LIVE_STATUSES:
        action = "已发送停止请求，等待子任务确认收尾（尚未证明已停）。"
    elif status in tt.LIVE_STATUSES and bool(getattr(child, "detached", False)):
        action = progress_note or "子任务按授权在后台继续运行，完成前不影响已交回的父回合结果。"
    elif progress_note and progress_note != task_text:
        action = progress_note
    else:
        action = note or refusal or f"当前状态：{meta_text}"

    facts = []
    extra_note = note if note and note != task_text and note != progress_note else ""
    if extra_note:
        facts.append(extra_note[:96] + ("…" if len(extra_note) > 96 else ""))
    elif refusal and refusal != task_text:
        short_ref = refusal[:96] + ("…" if len(refusal) > 96 else "")
        facts.append(short_ref)
    req = int(getattr(child, "requests", 0) or 0)
    if not facts and req > 0:
        facts.append(f"{req} 次模型请求")

    return {
        "name": role_name,
        "task": task_text,
        "role": role_name,
        "role_kind": str(getattr(child, "role_kind", "") or ""),
        "state": ui_state,
        "progress": lane_pos,
        "action": action,
        "log": " · ".join(facts),
        "detail_line": " · ".join(facts),
        "model": model_id,
        "member_id": str(getattr(child, "task_id", "") or ""),
        "meta_text": meta_text,
        "backend_status": status,
        "stoppable": stoppable,
    }


def _row_value(row, name: str):
    if isinstance(row, Mapping):
        return row.get(name)
    return getattr(row, name, None)


def _spawn_objective_text(row) -> str:
    preview = str(_row_value(row, "arguments_preview") or "").strip()
    if preview:
        task = ""
        try:
            data = json.loads(preview)
            if isinstance(data, Mapping):
                task = str(data.get("task") or data.get("prompt") or data.get("objective") or "")
        except ValueError:
            m = _SPAWN_TASK_JSON_RE.search(preview)
            if m:
                try:
                    task = json.loads(f'"{m.group(1)}"')
                except ValueError:
                    task = ""
        text = " ".join(str(task or "").split()).strip(" ·")
        if text and not _ID_LINE_RE.search(text):
            return text
    target = str(_row_value(row, "target") or "").strip()
    if target and not target.startswith(("task.spawn:", "task:")) and not _ID_LINE_RE.search(target):
        return " ".join(target.split())
    return ""


def child_objective_from_tools(tools_all, child, batch_map=None) -> str:
    """按精确身份匹配子任务的派发原话；匹配不到返回空串，绝不按位置拿别的任务原话。

    顺序：① 结果摘要 `child task:<id>` 精确命中 `child.task_id` 的单发；② `child.operations`
    对应的单发 `task.spawn`；③ 由后台读取批量结果体得到的 `{taskId: task}` 精确映射 `batch_map`。
    批量结果摘要没有 `task:<id>`，未读到结果体或参数预览不完整时宁可回落本成员 `note`/状态。
    """
    spawns = [r for r in (tools_all or ())
              if str(_row_value(r, "tool_name") or "") == "task.spawn"]
    tid = str(getattr(child, "task_id", "") or "")
    candidates = []
    if tid:
        candidates = [
            r for r in spawns
            if (m := _SPAWN_CHILD_ID_RE.search(str(_row_value(r, "summary") or "")))
            and m.group(1) == tid
        ]
    ops = set(getattr(child, "operations", ()) or ())
    if not candidates and ops:
        candidates = [r for r in spawns if str(_row_value(r, "operation_id") or "") in ops]
    for row in candidates:
        text = _spawn_objective_text(row)
        if text:
            return text
    if batch_map and tid:
        mapped = " ".join(str(batch_map.get(tid) or "").split()).strip(" ·")
        if mapped and not _ID_LINE_RE.search(mapped):
            return mapped
    return ""


def spawn_batch_objective_map(arguments_preview, body_json) -> dict:
    """把批量 `task.spawn` 的参数 `tasks` 与结果体 `items` 精确配成 `{taskId: 原话}`。

    只在形状完整自洽时给出映射（两者数量一致、每项 `index` 在界内且无 `shards` 展开、
    `taskId` 非空且不重复、每个 `task` 非空）；任一不满足原子返回 `{}`，绝不部分猜测。
    """
    if not arguments_preview or not body_json:
        return {}
    try:
        args = json.loads(str(arguments_preview))
        body = json.loads(str(body_json))
    except ValueError:
        return {}
    if not isinstance(args, Mapping) or not isinstance(body, Mapping):
        return {}
    tasks = args.get("tasks")
    items = body.get("items")
    if not isinstance(tasks, list) or not isinstance(items, list) or not items:
        return {}
    if len(tasks) != len(items):
        return {}
    total = body.get("total")
    if isinstance(total, int) and not isinstance(total, bool) and total != len(tasks):
        return {}
    for t in tasks:
        if not isinstance(t, Mapping):
            return {}
        shards = t.get("shards", 1)
        if not isinstance(shards, int) or isinstance(shards, bool) or shards != 1:
            return {}
        text = str(t.get("task") or "").strip()
        if not text:
            return {}
    out: dict[str, str] = {}
    for pos, item in enumerate(items):
        if not isinstance(item, Mapping):
            return {}
        tid = str(item.get("taskId") or "").strip()
        idx = item.get("index", pos)
        if (not tid or tid in out or not isinstance(idx, int) or isinstance(idx, bool)
                or idx < 0 or idx >= len(tasks)):
            return {}
        text = " ".join(str(tasks[idx].get("task") or "").split()).strip(" ·")
        if not text or _ID_LINE_RE.search(text):
            return {}
        out[tid] = text
    return out


def format_session_time(raw: str) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    try:
        from datetime import datetime

        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        now = datetime.now(dt.tzinfo)
        if dt.date() == now.date():
            return dt.strftime("%H:%M")
        return f"{dt.month}月{dt.day}日"
    except Exception:
        return text[:16]


def describe_approval(p, workspace: str = "", child_role: str = "") -> dict:
    raw = getattr(p, "raw", None)
    raw = raw if isinstance(raw, Mapping) else {}
    summary = str(getattr(p, "summary", "") or raw.get("summary") or "").strip()
    tool = str(raw.get("toolName") or "").strip().lower()
    head, sep, rest = summary.partition(": ")
    if not tool and sep and head.strip() in TOOL_VERBS:
        tool = head.strip().lower()
    elif not tool and " on " in summary:
        prefix = summary.split(" on ", 1)[0].strip()
        if prefix.lower() in TOOL_VERBS:
            tool = prefix.lower()

    args = raw.get("arguments") or raw.get("input") or {}
    args = args if isinstance(args, Mapping) else {}
    filename = ""
    rel_target = ""
    verb = verb_for_tool(tool) if tool else "执行操作"
    is_exec = tool.startswith("exec") or tool in ("shell.run", "bash")

    if is_exec:
        cmd = str(args.get("command") or args.get("cmd") or args.get("program") or "")
        if args.get("args") and isinstance(args.get("args"), (list, tuple)):
            cmd = (cmd + " " + " ".join(str(a) for a in args["args"])).strip()
        if not cmd and sep:
            cmd = rest
        elif not cmd:
            cmd = summary
        cmd_clean = clean_detail_text(cmd, workspace)
        title = "允许运行这条命令吗？"
        action_desc = cmd_clean[:220]
        target_desc = f"工作目录：{Path(workspace).name or '当前工作区'}" if workspace else ""
        diff_text = ""
        low = cmd_clean.lower()
        risky_words = ("rm -rf", "remove-item", "del /", "rmdir", "format ", "git reset --hard", "git clean -f")
        risk_text = "命令包含删除或不可逆重置操作，请核对目标后再允许。" if any(w in low for w in risky_words) else ""
    else:
        raw_path = str(args.get("path") or args.get("file") or args.get("target") or "")
        if not raw_path and " on " in summary:
            raw_path = summary.split(" on ", 1)[1].strip()
        rel_target = clean_target_text(raw_path or p_target_fallback(summary), workspace)
        filename = Path(rel_target).name if rel_target else "目标文件"
        title = f"允许{verb}「{filename}」吗？" if verb else f"允许对「{filename}」进行操作吗？"
        action_desc = f"{verb}  ·  {rel_target or filename}"
        preview = str(args.get("content") or args.get("newText") or args.get("text") or "")
        diff_text = clean_detail_text(raw.get("diff") or raw.get("patch") or preview, workspace)[:2000]
        target_desc = ""
        if preview and not diff_text:
            target_desc = clean_detail_text(preview, workspace)[:240]
        elif not preview and summary:
            cleaned_sum = clean_detail_text(summary, workspace)
            if cleaned_sum != action_desc and rel_target not in cleaned_sum:
                target_desc = cleaned_sum[:240]
        risk_text = ""

    scope = APPROVAL_SCOPE_TEXT
    child_id = str(getattr(p, "child_task", "") or "")
    kicker = "子任务请求授权" if child_id else "需要授权"
    if child_id and child_role:
        target_desc = (target_desc + "  " if target_desc else "") + f"来自「{child_role}」分支"
    return {
        "request_id": str(getattr(p, "request_id", "") or ""),
        "kicker": kicker,
        "title": title,
        "action_desc": action_desc,
        "target_desc": target_desc,
        "diff_text": diff_text,
        "scope_text": scope,
        "risk_text": risk_text,
        "can_remember": True,
    }


def p_target_fallback(summary: str) -> str:
    text = str(summary or "")
    return text.split(" on ", 1)[1].strip() if " on " in text else text


def describe_question(q) -> dict:
    options = [str(o) for o in (getattr(q, "options", ()) or ()) if str(o)]
    default_answer = str(getattr(q, "default_answer", "") or "")
    return {
        "id": "answer",
        "text": str(getattr(q, "question", "") or "请确认如何处理"),
        "options": [{"value": o, "label": o} for o in options],
        "default": default_answer,
        "_has_default": bool(default_answer),
    }


from types import SimpleNamespace


_GENERIC_FAILURE_SUMMARIES = frozenset({"", "这一轮没做成", "未完成", "连接中断，未完成"})
_ENGINE_START_FALLBACK = "执行引擎未能启动：请到「设置 → 模型」检查模型与连接配置"


def friendly_engine_reason(reason: str) -> str:
    """把引擎连接/启动失败原因翻成用户能行动的中文，不把英文管道错误截断成半截给人看。"""
    text = str(reason or "").strip()
    for prefix in ("连接执行引擎失败：", "提交失败：", "操作未完成："):
        if text.startswith(prefix):
            text = text[len(prefix):].strip()
    if "the harness closed the connection" in text.lower():
        idx = text.lower().index("the harness closed the connection")
        tail = text[idx + len("the harness closed the connection"):]
        tail = tail.lstrip(": ").strip()
        if tail.lower().startswith("pet-harness:"):
            tail = tail.split(":", 1)[1].lstrip()
        text = tail or text
    low = text.lower()
    if "未声明上下文窗口" in text or (
        ("contextwindow" in low or "context window" in low)
        and ("not declared" in low or "undeclared" in low)
    ):
        m = re.search(r'model\s+"([^"]+)"', text)
        model_part = f"模型 {m.group(1)} " if m else "模型"
        return f"{model_part}未声明上下文窗口大小：请到「设置 → 模型」补全后再试"
    if "模型服务商" in text and "脚本" not in text and "设置" in text:
        return text.splitlines()[0][:100]
    if "模型服务商" in text or "no model backend" in low or ("model" in low and "backend" in low and "refus" in low):
        return "未配置模型服务商：请到「设置 → 模型」添加或选择模型连接"
    if any(k in low for k in ("api-key-env", "dsh_pet_harness_api_key", "api key", "api_key", "unauthorized")) or "密钥" in text:
        if any(k in low for k in ("not set", "missing", "invalid", "unauthorized", "401", "empty")) or "密钥" in text:
            return "模型密钥未配置或无效：请到「设置 → 模型」填写密钥后再试"
    if "lease" in low or ("held by" in low and "instance" in low):
        return "当前工作区正被另一个实例占用：请关闭其他助手窗口后重试"
    if re.search(r"[一-鿿]", text) and "the harness" not in low:
        line = re.sub(r"^\[-?\d+[^\]]*\]\s*", "", text.splitlines()[0].strip())
        return line[:100]
    if any(k in low for k in ("closed", "reset", "eof", "broken pipe", "timeout", "timed out", "exited during startup")):
        return "执行引擎连接中断：可直接重新发送，新回合会自动重连；反复失败请到「设置 → 模型」核对配置"
    return _ENGINE_START_FALLBACK


def _clean_failure_detail(raw: str) -> str:
    lines = [ln.strip() for ln in str(raw or "").splitlines() if ln.strip()]
    if not lines:
        return ""
    line = re.sub(r"^(?:Internal|ProviderError|ModelError|Provider|Upstream|Error)\s*:\s*", "", lines[0], flags=re.I)
    line = re.sub(r"^\[-?\d+[^\]]*\]\s*", "", line)
    line = re.sub(r"\bsk-[A-Za-z0-9_-]{6,}", "sk-***", line).strip()
    return line[:139] + "…" if len(line) > 140 else line


def _classify_failure_reason(text: str) -> tuple[str, bool] | None:
    low = text.lower()
    if "未声明上下文窗口" in text or (
        ("contextwindow" in low or "context window" in low)
        and ("not declared" in low or "undeclared" in low)
    ):
        return friendly_engine_reason(text), True
    has_401 = bool(re.search(r"\b401\b", low))
    if (
        has_401
        or any(k in low for k in ("unauthorized", "invalid api key", "invalid_api_key", "api-key"))
        or (any(k in low for k in ("api key", "api_key")) and any(k in low for k in ("invalid", "missing", "not set", "unauthorized")))
        or "密钥" in text
    ):
        reason_text = "模型密钥无效或未授权（401）" if has_401 else "模型密钥未配置或无效"
        return reason_text, True
    if "permission_denied" in low:
        return "这一步操作未被允许，未执行", False
    if "insufficient_quota" in low or "insufficient balance" in low or any(k in text for k in ("欠费", "余额不足", "额度不足")) or "quota exceeded" in low:
        return "模型账户额度不足或欠费，请检查服务商账户", True
    if re.search(r"\b403\b", low) or "forbidden" in low or "权限不足" in text:
        return "模型服务拒绝访问（403），请检查密钥权限", True
    if re.search(r"\b429\b", low) or "rate limit" in low or "too many requests" in low or "过于频繁" in text:
        reason_text = "模型请求过于频繁（429），稍后重试即可" if re.search(r"\b429\b", low) else "模型请求过于频繁，稍后重试即可"
        return reason_text, False
    if re.search(r"\b(500|502|503|504)\b", low) or any(k in low for k in ("bad gateway", "service unavailable", "overloaded")):
        return "模型服务暂时不可用，稍后重试即可", False
    if "no model backend" in low or ("模型服务商" in text and "设置" in text) or "未配置模型" in text:
        return friendly_engine_reason(text), True
    if "timeout" in low or "timed out" in low or "超时" in text:
        return "模型响应超时，可直接重试", False
    if any(k in low for k in ("closed", "reset", "broken pipe", "connection aborted", "unexpected eof")) or "连接中断" in text:
        return "与执行引擎的连接中断，重试会自动重连", False
    return None


def failure_notice_spec(view) -> dict:
    """失败回合卡内联原因：一句中文主因 + 可选清洗明细 + 是否显示「模型设置」入口。"""
    term = str(getattr(view, "terminal_state", "") or "")
    kind = str(getattr(view, "summary_kind", "") or "")
    if term and term != "failed" and kind != "failed":
        return {"visible": False, "reason": "", "detail": "", "show_settings": False}

    summary = str(getattr(view, "summary", "") or "").strip()
    raw_detail = str(getattr(view, "summary_detail", "") or "").strip()
    clean = _clean_failure_detail(raw_detail)

    found = _classify_failure_reason(clean) if clean else None
    if found is None and summary not in _GENERIC_FAILURE_SUMMARIES:
        summary_clean = re.sub(r"^未能发送：", "", summary).strip()
        found = _classify_failure_reason(summary_clean)
        if found is None and re.search(r"[一-鿿]", summary_clean) and len(summary_clean) <= 90 and not summary_clean.startswith("REASON_"):
            found = (summary_clean, ("密钥" in summary_clean or "设置" in summary_clean or "模型" in summary_clean))
    if found is None and clean:
        friendly = friendly_engine_reason(raw_detail)
        if friendly and friendly != _ENGINE_START_FALLBACK and re.search(r"[一-鿿]", friendly):
            if "未声明" in friendly or "密钥" in friendly or "设置" in friendly:
                found = (friendly, "密钥" in friendly or "设置" in friendly or "补全" in friendly)
        if found is None and re.search(r"[一-鿿]", clean) and not clean.startswith("REASON_"):
            line = clean[:80]
            found = (line, ("密钥" in line or "模型" in line or "服务商" in line))

    if found is None:
        reason_text, show_settings = "本轮回复未完成，可直接重试", False
    else:
        reason_text, show_settings = found

    low_clean = clean.lower()
    raw_internal = any(tok in low_clean for tok in (
        "fs.", "exec.", "task.", "goal.", "memory.", "web.",
        "not_started", "permission_denied", "no verification spec", "session:", "task:",
    ))
    detail = (
        clean
        if (clean and clean != reason_text and not clean.startswith("REASON_")
            and re.search(r"[一-鿿]", clean) and not raw_internal)
        else ""
    )
    return {
        "visible": True,
        "reason": reason_text,
        "detail": detail,
        "show_settings": bool(show_settings),
    }


def terminal_status_text(term_state: str, summary: str = "", verification_status: str = "", summary_kind: str = "") -> str:
    term = str(term_state or "")
    ver = str(verification_status or "")
    if term == "cancelled" or summary_kind == "stopped":
        return "已取消"
    if term == "failed" or summary_kind == "failed":
        return "未完成"
    if term == "budget_exhausted":
        return "达到预算上限后结束"
    if ver == "unverified" or term == "delivered_unverified":
        return ""
    if term == "completed":
        s = str(summary or "").strip()
        return s if s and s not in ("已答复。", "已答复") else "已完成"
    return str(summary or "").strip() or "已结束"


def history_tool_adapters(tools, durations=(), terminal_state: str = "") -> list[SimpleNamespace]:
    out = []
    dur_tuple = tuple(durations or ())
    for i, item in enumerate(tools or ()):
        if isinstance(item, tuple) and len(item) >= 1:
            name = str(item[0] or "")
            outcome = str(item[1] or "") if len(item) > 1 else ""
            summary = str(item[2] or "") if len(item) > 2 else ""
        else:
            out.append(item)
            continue
        if outcome == "succeeded":
            state = "intent"
        elif outcome == "failed":
            state = "intent"
        else:
            state = "intent" if terminal_state else "started"
        dur = dur_tuple[i] if i < len(dur_tuple) else None
        out.append(SimpleNamespace(
            operation_id=f"hist-tool-{i}",
            tool_name=name,
            target="",
            outcome=outcome,
            summary=summary,
            state=state,
            exit_code=None,
            truncated=False,
            error_class="",
            error_text=("失败" if outcome == "failed" else ""),
            output_ref={},
            duration_ms=dur if isinstance(dur, int) else None,
        ))
    return out
