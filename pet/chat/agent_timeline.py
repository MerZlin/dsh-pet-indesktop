# -*- coding: utf-8 -*-
"""Personal Agent v1-beta：审计时间线的纯读取 / 聚合层（零 Qt、零网络）。

设计稿：``.scratch/personal-agent/SPEC-v1-beta.md`` §3.3。

三份现存数据，只读不写：

- ``chat-agent-audit.jsonl``：工具调用审计（只读尾部 ≤512 KB / ≤2000 行）；
- ``proactive_screen_memory.json``：主动识屏的短期记忆（原样读，只取进程/活动/时间）；
- ``sessions/<角色>/*.json``：反查回合标题与「文件识别」摘要（最多 50 个文件）。

隐私口径（硬约束）：

- 屏幕内容永不进时间线：不读图片、不读 OCR 正文、不读窗口标题；
- 文件路径默认只露 basename，完整路径只放在任务详情里；
- 文件摘要只取前 120 字符，并标注「模型转述」。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date, datetime, time as datetime_time, timedelta
from pathlib import Path

from .agent_tools import AUDIT_FILE_NAME

#: 审计读取预算（spec §3.3 V1B-3.4 的硬数字）。
AUDIT_TAIL_BYTES = 512 * 1024
AUDIT_TAIL_LINES = 2000
#: 聚合结果行数上限；超出显示「还有更多，缩小日期范围」。
MAX_TASKS = 500
#: 反查会话最多读多少个文件。
MAX_SESSION_FILES = 50
#: 最多回看 7 天（含今天）。
LOOKBACK_DAYS = 7
#: 老数据（无 turn）按 60 秒窗口 + 同 tool 聚合。
LEGACY_WINDOW_SECONDS = 60
#: 文件识别回写 marker 的前缀（与 file_interpret/agent_sync 同源语义）。
FILE_DIGEST_PREFIX = "[文件识别]"
DIGEST_DISPLAY_CHARS = 120
PROACTIVE_MEMORY_FILE = "proactive_screen_memory.json"
EMPTY_AUDIT = "chat-agent-audit.jsonl"


@dataclass(frozen=True)
class AuditTail:
    """审计尾部读取结果；``truncated`` 表示撞到了字节或行数预算。"""

    records: tuple
    lines_seen: int
    bytes_read: int
    truncated: bool
    skipped: int


@dataclass(frozen=True)
class TimelineTool:
    """任务里的一次工具调用（或老数据里同 tool 的聚合行）。"""

    name: str
    ok: bool
    duration_ms: float
    code: str = ""
    path_basename: str = ""
    path_full: str = ""
    detail: str = ""
    count: int = 1


@dataclass(frozen=True)
class TimelineTask:
    """时间线里的一条任务：turn 任务 / 老数据聚合 / 主动识屏 / 文件识别。"""

    kind: str
    started: datetime
    title: str
    label: str = ""
    tools: tuple = ()
    total_ms: float = 0.0
    note: str = ""
    digest: str = ""
    session_id: str = ""
    character_id: str = ""

    @property
    def summary_text(self) -> str:
        """只含 basename 的摘要文本（完整路径只在 ``tools[].detail`` 里）。"""
        tool_text = "、".join(
            tool.name + (f"（{tool.path_basename}）" if tool.path_basename else "")
            for tool in self.tools
        )
        parts = [self.title]
        if self.label:
            parts.append(self.label)
        if tool_text:
            parts.append(tool_text)
        parts.append(f"{len(self.tools)} 次工具调用")
        return " · ".join(parts)


@dataclass(frozen=True)
class TimelineDay:
    """某个本地日的聚合结果。"""

    day: date
    tasks: tuple
    truncated: bool = False
    audit_lines: int = 0
    audit_bytes: int = 0
    skipped_lines: int = 0

    @property
    def has_more(self) -> bool:
        return bool(self.truncated)


def _parse_ts(value) -> datetime | None:
    """审计/会话里的 ISO 时间 → 带时区 datetime；解析不了返回 None。"""
    try:
        text = str(value or "").strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        parsed = datetime.fromisoformat(text)
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.astimezone()
    return parsed


def _local_date(moment: datetime) -> date:
    return moment.astimezone().date()


def _basename(path: str) -> str:
    text = str(path or "")
    return text.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]


def read_audit_tail(
    path,
    *,
    max_bytes: int = AUDIT_TAIL_BYTES,
    max_lines: int = AUDIT_TAIL_LINES,
) -> AuditTail:
    """有界读取 JSONL 审计尾部；坏行/缺字段/多余字段都容忍。

    只从文件尾部读 ``max_bytes`` 字节，再取最后 ``max_lines`` 行。从中间开始时
    第一条可能是半行，直接丢弃；解析失败与缺 ``ts``/``tool`` 的行计入
    ``skipped``，绝不让时间线整体失败。
    """
    path = Path(path)
    try:
        size = path.stat().st_size
    except OSError:
        return AuditTail((), 0, 0, False, 0)
    start = max(0, size - max(1, int(max_bytes)))
    try:
        with path.open("rb") as handle:
            if start:
                handle.seek(start)
            raw = handle.read()
    except OSError:
        return AuditTail((), 0, 0, False, 0)

    lines = raw.decode("utf-8", "replace").splitlines()
    if start > 0 and lines:
        lines = lines[1:]  # 半行
    truncated = start > 0 or len(lines) > max_lines
    if len(lines) > max_lines:
        lines = lines[-max_lines:]

    records: list[dict] = []
    skipped = 0
    for line in lines:
        if not line.strip():
            continue
        try:
            raw_record = json.loads(line)
        except (TypeError, ValueError):
            skipped += 1
            continue
        if not isinstance(raw_record, dict):
            skipped += 1
            continue
        moment = _parse_ts(raw_record.get("ts"))
        tool = raw_record.get("tool")
        if moment is None or not isinstance(tool, str) or not tool.strip():
            skipped += 1
            continue
        record = dict(raw_record)
        record["turn"] = str(raw_record.get("turn") or "")
        record["session"] = str(raw_record.get("session") or "")
        args = raw_record.get("args")
        record["args"] = args if isinstance(args, dict) else {}
        record["ok"] = bool(raw_record.get("ok"))
        record["code"] = str(raw_record.get("code") or "")
        try:
            record["result_chars"] = int(raw_record.get("result_chars") or 0)
        except (TypeError, ValueError):
            record["result_chars"] = 0
        try:
            record["duration_ms"] = float(raw_record.get("duration_ms") or 0.0)
        except (TypeError, ValueError):
            record["duration_ms"] = 0.0
        record["_ts"] = moment
        records.append(record)
    return AuditTail(tuple(records), len(lines), len(raw), truncated, skipped)


def _tool(record: dict, *, name: str | None = None, count: int = 1,
          duration_ms: float | None = None) -> TimelineTool:
    args = record.get("args") if isinstance(record.get("args"), dict) else {}
    path = str(args.get("path") or "")
    details = []
    if path:
        details.append(f"path={path}")
    for key in ("query", "region", "screen_region", "screen_width", "screen_height"):
        if key in args:
            details.append(f"{key}={args[key]}")
    if count > 1:
        details.append(f"count={count}")
    total = float(record.get("duration_ms") or 0.0) if duration_ms is None else float(duration_ms)
    return TimelineTool(
        name=name or str(record.get("tool") or ""),
        ok=bool(record.get("ok")),
        duration_ms=total,
        code=str(record.get("code") or ""),
        path_basename=_basename(path),
        path_full=path,
        detail="; ".join(details),
        count=count,
    )


class _Sessions:
    """按需读会话文件（只读、有界），反查回合标题与文件识别摘要。"""

    def __init__(self, config_dir, instance_id: str, character_id: str) -> None:
        identity = str(instance_id or "").strip()
        suffix = f"-{identity}" if identity and identity != "slot-0" else ""
        self.root = Path(config_dir) / f"sessions{suffix}"
        self.character_id = str(character_id or "")
        self.folder = self.root / self.character_id if self.character_id else self.root
        self._cache: dict[str, dict | None] = {}
        # 会话反查的总文件预算（回合标题 + 文件摘要共用，最多 MAX_SESSION_FILES 次读）。
        self._read_files = 0

    def _take_read(self) -> bool:
        if self._read_files >= MAX_SESSION_FILES:
            return False
        self._read_files += 1
        return True

    def _path_for(self, session_id: str) -> Path | None:
        if not session_id:
            return None
        if self.character_id:
            return self.folder / f"{session_id}.json"
        for candidate in self.root.glob(f"*/{session_id}.json"):
            return candidate
        return None

    def _load(self, session_id: str) -> dict | None:
        if session_id in self._cache:
            return self._cache[session_id]
        path = self._path_for(session_id)
        data = None
        if path is not None and self._take_read():
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
                data = raw if isinstance(raw, dict) else None
            except (OSError, ValueError):
                data = None
        self._cache[session_id] = data
        return data

    def user_text(self, session_id: str, message_id: str) -> str:
        data = self._load(session_id)
        if not data:
            return ""
        for message in data.get("messages") or ():
            if not isinstance(message, dict):
                continue
            if (str(message.get("message_id") or "") == str(message_id)
                    and message.get("role") == "user"):
                return str(message.get("content") or "")
        return ""

    def _files_for_day(self, day: date) -> list[Path]:
        folder = self.folder
        if not folder.is_dir():
            return []
        start = datetime.combine(day, datetime_time.min).astimezone()
        end = start + timedelta(days=1)
        found = []
        for path in folder.glob("*.json"):
            if path.name == "memory.json":
                continue  # 对话记忆与会话同目录，但不是会话
            try:
                modified = datetime.fromtimestamp(path.stat().st_mtime).astimezone()
            except OSError:
                continue
            if start <= modified < end:
                found.append(path)
        found.sort(key=lambda item: item.stat().st_mtime, reverse=True)
        return found[:MAX_SESSION_FILES]

    def file_digests(self, day: date) -> list[TimelineTask]:
        tasks: list[TimelineTask] = []
        for path in self._files_for_day(day):
            if not self._take_read():
                break
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(data, dict):
                continue
            session_id = str(data.get("session_id") or path.stem)
            character_id = str(data.get("character_id") or self.character_id)
            messages = data.get("messages")
            if not isinstance(messages, list):
                continue
            for index, message in enumerate(messages):
                if not isinstance(message, dict) or message.get("role") != "user":
                    continue
                content = str(message.get("content") or "")
                if not content.startswith(FILE_DIGEST_PREFIX):
                    continue
                moment = _parse_ts(message.get("created_at")) or _parse_ts(data.get("created_at"))
                if moment is None or _local_date(moment) != day:
                    continue
                reply = ""
                if index + 1 < len(messages) and isinstance(messages[index + 1], dict):
                    following = messages[index + 1]
                    if following.get("role") == "assistant":
                        reply = str(following.get("content") or "")
                digest = reply[:DIGEST_DISPLAY_CHARS]
                if len(reply) > DIGEST_DISPLAY_CHARS:
                    digest += "…"
                tasks.append(TimelineTask(
                    kind="file_digest",
                    started=moment.astimezone(),
                    title=content[:120],
                    label="文件识别",
                    note="模型转述",
                    digest=digest,
                    session_id=session_id,
                    character_id=character_id,
                ))
        return tasks


def _legacy_tasks(records: list[dict]) -> list[TimelineTask]:
    ordered = sorted(records, key=lambda item: item["_ts"])
    groups: list[tuple[str, list[dict]]] = []
    for record in ordered:
        tool = str(record.get("tool") or "")
        if (groups and groups[-1][0] == tool
                and (record["_ts"] - groups[-1][1][0]["_ts"]).total_seconds()
                <= LEGACY_WINDOW_SECONDS):
            groups[-1][1].append(record)
        else:
            groups.append((tool, [record]))

    tasks = []
    for tool, group in groups:
        total = sum(float(item.get("duration_ms") or 0.0) for item in group)
        name = tool if len(group) == 1 else f"{tool} × {len(group)}"
        tasks.append(TimelineTask(
            kind="legacy",
            started=group[0]["_ts"].astimezone(),
            title="较早记录，无回合归属",
            label="较早记录，无回合归属",
            tools=(_tool(group[0], name=name, count=len(group), duration_ms=total),),
            total_ms=total,
        ))
    return tasks


def _proactive_tasks(config_dir, day: date) -> list[TimelineTask]:
    path = Path(config_dir) / PROACTIVE_MEMORY_FILE
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    entries = raw.get("entries") if isinstance(raw, dict) else None
    if not isinstance(entries, list):
        return []
    tasks = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        try:
            moment = datetime.fromtimestamp(float(entry.get("ts"))).astimezone()
        except (TypeError, ValueError, OSError, OverflowError):
            continue
        if _local_date(moment) != day:
            continue
        process = str(entry.get("process") or "").strip()
        activity = str(entry.get("activity") or "").strip()
        title = "主动识屏"
        if process or activity:
            title = f"主动识屏：{process or '未知进程'}"
            if activity:
                title += f"（{activity}）"
        tasks.append(TimelineTask(
            kind="proactive",
            started=moment,
            title=title,
            label="主动识屏",
            note="窗口标题未记录",
        ))
    return tasks


def load_day(
    config_dir,
    instance_id: str = "",
    character_id: str = "",
    day: date | datetime | None = None,
    *,
    now: datetime | None = None,
) -> TimelineDay:
    """聚合某个本地日的记录；默认今天，最多回看 7 天。"""
    current = now or datetime.now()
    today = current.astimezone().date() if isinstance(current, datetime) else today_date()
    if isinstance(day, datetime):
        requested = day.astimezone().date() if day.tzinfo else day.date()
    else:
        requested = day or today
    earliest = today - timedelta(days=LOOKBACK_DAYS - 1)
    target = min(max(requested, earliest), today)

    audit_path = Path(config_dir) / AUDIT_FILE_NAME
    tail = read_audit_tail(audit_path)
    records = list(tail.records)
    audit_lines = tail.lines_seen
    audit_bytes = tail.bytes_read
    truncated = tail.truncated
    skipped = tail.skipped
    # 轮转备份只在看「昨天」时读；同样有界。
    if target == today - timedelta(days=1):
        backup = read_audit_tail(audit_path.with_name(audit_path.name + ".1"))
        records.extend(backup.records)
        audit_lines += backup.lines_seen
        audit_bytes += backup.bytes_read
        truncated = truncated or backup.truncated
        skipped += backup.skipped

    day_records = [record for record in records
                   if _local_date(record["_ts"]) == target]
    sessions = _Sessions(config_dir, instance_id, character_id)

    grouped: dict[tuple[str, str], list[dict]] = {}
    legacy: list[dict] = []
    for record in day_records:
        if record["turn"]:
            key = (record["session"], record["turn"])
            grouped.setdefault(key, []).append(record)
        else:
            legacy.append(record)

    tasks: list[TimelineTask] = []
    for (session_id, turn_id), group in grouped.items():
        group.sort(key=lambda item: item["_ts"])
        text = sessions.user_text(session_id, turn_id).strip()
        tasks.append(TimelineTask(
            kind="turn",
            started=group[0]["_ts"].astimezone(),
            title=text[:40] if text else "无标题任务（会话记录不可用）",
            label="任务",
            tools=tuple(_tool(record) for record in group),
            total_ms=sum(float(item.get("duration_ms") or 0.0) for item in group),
            note="" if text else "会话记录已不可用",
            session_id=session_id,
            character_id=str(character_id or ""),
        ))

    tasks.extend(_legacy_tasks(legacy))
    tasks.extend(sessions.file_digests(target))
    tasks.extend(_proactive_tasks(config_dir, target))
    tasks.sort(key=lambda task: task.started, reverse=True)
    return TimelineDay(
        day=target,
        tasks=tuple(tasks[:MAX_TASKS]),
        truncated=truncated or len(tasks) > MAX_TASKS,
        audit_lines=audit_lines,
        audit_bytes=audit_bytes,
        skipped_lines=skipped,
    )


def today_date() -> date:
    """本地今天（拆成函数便于测试替换时钟）。"""
    return datetime.now().astimezone().date()
