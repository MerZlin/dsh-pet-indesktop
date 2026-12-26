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

from ..file_digest import FILE_DIGEST_MARKER_PREFIX, strip_untrusted_digest
from .agent_tools import AUDIT_FILE_NAME

#: 审计读取预算（spec §3.3 V1B-3.4 的硬数字）。
AUDIT_TAIL_BYTES = 512 * 1024
AUDIT_TAIL_LINES = 2000
#: 聚合结果行数上限；超出显示「当日任务超过上限」。
MAX_TASKS = 500
#: 反查会话最多读多少个文件（标题反查与文件摘要**各自**一份预算，互不挤占）。
MAX_SESSION_FILES = 50
#: 最多回看 7 天（含今天）。
LOOKBACK_DAYS = 7
#: 老数据（无 turn）按 60 秒窗口 + 同 tool 聚合。
LEGACY_WINDOW_SECONDS = 60
#: 文件识别回写 marker 的前缀（唯一来源：``pet/file_digest.py``，读侧与写侧共用）。
DIGEST_DISPLAY_CHARS = 120
PROACTIVE_MEMORY_FILE = "proactive_screen_memory.json"
#: 既有审计文件名（**单一来源**：`agent_tools.AUDIT_FILE_NAME`，写侧与读侧共用）。
#: 助手若要自己的审计文件，`load_day(audit_filename=...)` 传别的名字即可。
EMPTY_AUDIT = AUDIT_FILE_NAME

#: 回合标题读不到时的两种如实文案：文件不存在 ≠ 本次预算用尽。
TITLE_SESSION_MISSING = "无标题任务（会话记录不可用）"
TITLE_SESSION_BUDGET = "无标题任务（本次未读到会话文件）"
NOTE_SESSION_MISSING = "会话记录已不可用"
NOTE_SESSION_BUDGET = "会话文件读取预算已用尽，切换日期或刷新再试"


@dataclass(frozen=True)
class AuditTail:
    """审计尾部读取结果。

    ``bytes_hit`` / ``lines_hit`` 分开记：撞字节预算（审计文件超过 512 KB 是常态）与
    撞行数预算的文案不同，用户看到的提示必须说明「只统计了最近多少」。
    """

    records: tuple
    lines_seen: int
    bytes_read: int
    truncated: bool
    skipped: int
    bytes_hit: bool = False
    lines_hit: bool = False


@dataclass(frozen=True)
class TimelineTool:
    """任务里的一次工具调用（或老数据里同 tool 的聚合行）。

    K7：``duration_provided`` 把"真的记了耗时"和"这一行没有耗时字段"分开。审计一直
    在写 ``duration_ms``，但老行/畸形行没有——那种行显示 0ms 是在说一句假话。
    """

    name: str
    ok: bool
    duration_ms: float
    code: str = ""
    path_basename: str = ""
    path_full: str = ""
    detail: str = ""
    count: int = 1
    duration_provided: bool = True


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
    #: 这条任务的耗时里**至少一步**是真的记过的（否则界面写「未提供」而不是 0ms）
    total_provided: bool = True
    #: 每一步都有有效耗时（False = 合计只是**已知部分的下界**，界面要标 ``≥``）
    total_complete: bool = True


@dataclass(frozen=True)
class TimelineDay:
    """某个本地日的聚合结果。

    ``audit_truncated``（审计只统计了最近一段）与 ``tasks_truncated``（当日任务超过
    ``MAX_TASKS``）是两件事，文案不能混；``truncated`` 只是二者的并集。
    """

    day: date
    tasks: tuple
    audit_truncated: bool = False
    tasks_truncated: bool = False
    audit_lines: int = 0
    audit_bytes: int = 0
    skipped_lines: int = 0

    @property
    def truncated(self) -> bool:
        return bool(self.audit_truncated or self.tasks_truncated)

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


def _has_duration(value) -> bool:
    """这一行**真的**记了耗时吗（K7）：数字才算，缺失/字符串/布尔/容器一律不算。

    "没有读数"与"读数就是 0"必须分开——审计一直写 float，所以真 0 是合法的。
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return False
    return number == number and number not in (float("inf"), float("-inf"))


def _row_owned_by(record: dict, character_id: str, *, strict: bool = False) -> bool:
    """这条审计行属于 `character_id` 吗。

    默认口径：**无归属的老行算"属于每个人"**——`character` 是 v1-beta 之后才写的字段，
    更早的行没有它。把空值判成"不属于我"等于让升级用户丢掉全部历史任务。

    `strict=True`（4.5.0 终审 A，助手时间线用）：**空归属不算我的**。助手照抄"属于
    所有人"会继承角色早期那些匿名行，用户看到别人的工具记录；那些行是角色的历史，
    不是助手的。两种口径并存而不是改默认值——角色侧的历史兼容是既定行为。
    """
    owner = str(record.get("character") or "")
    if strict:
        return bool(owner) and owner == character_id
    return not owner or owner == character_id


def read_audit_tail(
    path,
    *,
    max_bytes: int = AUDIT_TAIL_BYTES,
    max_lines: int = AUDIT_TAIL_LINES,
) -> AuditTail:
    """有界读取 JSONL 审计尾部；坏行/缺字段/多余字段都容忍。

    只从文件尾部读 ``max_bytes`` 字节，再取最后 ``max_lines`` 行。**读取长度是硬上限**：
    ``stat`` 之后并发追加时也照旧只读掉 stat 时算出的那份预算（``read`` 不带参数会跟着
    文件长到新 EOF，上限就形同虚设）。从中间开始时第一条可能是半行，直接丢弃；解析失败
    与缺 ``ts``/``tool`` 的行计入 ``skipped``，绝不让时间线整体失败。
    """
    path = Path(path)
    try:
        size = path.stat().st_size
    except OSError:
        return AuditTail((), 0, 0, False, 0)
    budget = max(1, int(max_bytes))
    start = max(0, size - budget)
    remaining = max(0, size - start)
    try:
        with path.open("rb") as handle:
            if start:
                handle.seek(start)
            raw = handle.read(remaining)
    except OSError:
        return AuditTail((), 0, 0, False, 0)

    lines = raw.decode("utf-8", "replace").splitlines()
    if start > 0 and lines:
        lines = lines[1:]  # 半行
    bytes_hit = start > 0
    lines_hit = len(lines) > max_lines
    truncated = bytes_hit or lines_hit
    if lines_hit:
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
        record["character"] = str(raw_record.get("character") or "")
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
        raw_duration = raw_record.get("duration_ms")
        if _has_duration(raw_duration):
            record["duration_ms"] = float(raw_duration)
            record["duration_provided"] = True
        else:
            # 缺失 / 字符串 / 布尔 / NaN / Infinity / 容器：数值位回到 0.0（老读侧
            # 口径不变），但**标记为未提供**——合计、行文案与耗时列都不许用它
            # （P2-7：畸形值不得进入 total，NaN 也不许变成 0ms）。
            record["duration_ms"] = 0.0
            record["duration_provided"] = False
        record["_ts"] = moment
        records.append(record)
    return AuditTail(tuple(records), len(lines), len(raw), truncated, skipped,
                     bytes_hit, lines_hit)


def _sum_durations(records) -> tuple:
    """``(已知耗时合计, 真的给了耗时的条数)``——只加**有效**读数（P2-7）。

    畸形/缺失的行一个字节都不进合计：它们既不是 0 毫秒，也不能被当成 0 悄悄摊进
    总数里。调用方据 ``(合计, 有数条数, 总条数)`` 判断合计是完整、部分还是未提供。
    """
    total = 0.0
    counted = 0
    for record in records:
        if not record.get("duration_provided"):
            continue
        value = record.get("duration_ms")
        if not _has_duration(value):
            continue
        total += float(value)
        counted += 1
    return total, counted


def _tool(record: dict, *, name: str | None = None, count: int = 1,
          duration_ms: float | None = None,
          duration_provided: bool | None = None) -> TimelineTool:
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
    provided = bool(record.get("duration_provided")) if duration_provided is None else bool(duration_provided)
    return TimelineTool(
        name=name or str(record.get("tool") or ""),
        ok=bool(record.get("ok")),
        duration_ms=total,
        code=str(record.get("code") or ""),
        path_basename=_basename(path),
        path_full=path,
        detail="; ".join(details),
        count=count,
        duration_provided=provided,
    )


class _Sessions:
    """按需读会话文件（只读、有界），反查回合标题与文件识别摘要。

    标题反查与文件摘要**各有一份文件读取预算**（``MAX_SESSION_FILES``）。共用一份时，
    同日 60 个回合的标题就把预算吃光、文件摘要整天为 0 且没有任何提示（v1-beta 三路
    盲审中 8）。已解析的会话进缓存，两边共享：不重复读盘，也不重复占预算。
    """

    def __init__(self, config_dir, instance_id: str, character_id: str) -> None:
        identity = str(instance_id or "").strip()
        suffix = f"-{identity}" if identity and identity != "slot-0" else ""
        self.root = Path(config_dir) / f"sessions{suffix}"
        self.character_id = str(character_id or "")
        self.folder = self.root / self.character_id if self.character_id else self.root
        self._cache: dict[str, dict | None] = {}
        # 按用途分开的文件读取预算：{用途: 已读文件数}。
        self._budgets = {"title": 0, "digest": 0}

    def _take(self, kind: str) -> bool:
        """占一次该用途的文件读取预算；返回 False = 这份预算已用尽。"""
        if self._budgets[kind] >= MAX_SESSION_FILES:
            return False
        self._budgets[kind] += 1
        return True

    def _path_for(self, session_id: str) -> Path | None:
        if not session_id:
            return None
        if self.character_id:
            return self.folder / f"{session_id}.json"
        for candidate in self.root.glob(f"*/{session_id}.json"):
            return candidate
        return None

    def _read_json(self, path: Path) -> dict | None:
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            data = raw if isinstance(raw, dict) else None
        except (OSError, ValueError):
            data = None
        self._cache[path.stem] = data
        return data

    def _load(self, session_id: str, *, kind: str = "title") -> tuple:
        """返回 ``(会话数据, 原因)``；原因是 ``""`` / ``"missing"`` / ``"budget"``。"""
        if session_id in self._cache:
            data = self._cache[session_id]
            return data, ("" if data is not None else "missing")
        path = self._path_for(session_id)
        if path is None:
            self._cache[session_id] = None
            return None, "missing"
        if not self._take(kind):
            # 不缓存：下次打开/刷新还有机会读到这条会话。
            return None, "budget"
        data = self._read_json(path)
        return data, ("" if data is not None else "missing")

    def user_text(self, session_id: str, message_id: str) -> tuple:
        """回合标题 ``(正文, 原因)``：正文为空时原因是 ``missing`` 或 ``budget``。"""
        data, reason = self._load(session_id)
        if data is None:
            return "", reason
        for message in data.get("messages") or ():
            if not isinstance(message, dict):
                continue
            if (str(message.get("message_id") or "") == str(message_id)
                    and message.get("role") == "user"):
                return str(message.get("content") or ""), ""
        return "", "missing"

    def _files_for_day(self, day: date) -> list[Path]:
        """目标日的候选会话文件（mtime 只作**粗筛下界**）。

        文件在目标日开始前就没再改过，才不可能含有目标日的消息；mtime 落在目标日之后
        不算排除条件——昨天产生的摘要，今天继续聊天后文件 mtime 已经是今天了，按 mtime
        归日会让旧日摘要从旧日期里消失（v1-beta 三路盲审中 4）。是否属于目标日一律由
        消息时间判定。留一天余量吸收时区/时钟抖动。
        """
        folder = self.folder
        if not folder.is_dir():
            return []
        start = datetime.combine(day, datetime_time.min).astimezone()
        floor = (start - timedelta(days=1)).timestamp()
        found = []
        for path in folder.glob("*.json"):
            if path.name == "memory.json":
                continue  # 对话记忆与会话同目录，但不是会话
            try:
                mtime = path.stat().st_mtime
            except OSError:
                continue
            if mtime < floor:
                continue
            found.append((mtime, path))
        found.sort(key=lambda item: item[0], reverse=True)
        return [path for _mtime, path in found[:MAX_SESSION_FILES]]

    def file_digests(self, day: date) -> list[TimelineTask]:
        tasks: list[TimelineTask] = []
        for path in self._files_for_day(day):
            if path.stem in self._cache:
                data = self._cache[path.stem]
                if data is None:
                    continue
            else:
                if not self._take("digest"):
                    break
                data = self._read_json(path)
                if data is None:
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
                if not content.startswith(FILE_DIGEST_MARKER_PREFIX):
                    continue
                moment = _parse_ts(message.get("created_at")) or _parse_ts(data.get("created_at"))
                if moment is None or _local_date(moment) != day:
                    continue
                reply = ""
                if index + 1 < len(messages) and isinstance(messages[index + 1], dict):
                    following = messages[index + 1]
                    if following.get("role") == "assistant":
                        # 卡片自己已标「模型转述」：去掉回写时加的转述标记，省显示预算。
                        reply = strip_untrusted_digest(following.get("content") or "")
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
        total, counted = _sum_durations(group)
        provided = counted > 0
        name = tool if len(group) == 1 else f"{tool} × {len(group)}"
        tasks.append(TimelineTask(
            kind="legacy",
            started=group[0]["_ts"].astimezone(),
            title="较早记录，无回合归属",
            label="较早记录，无回合归属",
            tools=(_tool(group[0], name=name, count=len(group), duration_ms=total,
                         duration_provided=provided),),
            total_ms=total,
            total_provided=provided,
            total_complete=counted == len(group),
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
    audit_filename: str = EMPTY_AUDIT,
    strict_ownership: bool = False,
) -> TimelineDay:
    """聚合某个本地日的记录；默认今天，最多回看 7 天。

    **按 character 过滤**（4.5.0 助手分离的阻断项）：同一份审计文件里现在同时有角色
    与助手（`character="assistant"`）的行，而标题反查只去**一个**角色目录。不过滤的话
    两边都会把对方的行显示成「无标题任务（会话记录不可用）」。

    过滤口径（四条，缺一条就会误伤）：
    - `character_id` 非空 → 只留 `record["character"] == character_id` 的行；
    - **没有 character 的老行照留**（写这个字段之前的版本，弃掉等于丢历史）；
    - `character_id` 为空 → 全量（旧行为，给不知道归属的调用方沿用）；
    - `strict_ownership=True` → 没有 character 的老行**不算**，只认自己名下的行
      （助手用：那些匿名行是角色的历史，助手继承就是显示别人的记录）。

    `audit_filename` 默认是既有的 `chat-agent-audit.jsonl`；助手若要独立审计文件，
    两边传不同文件名即可，读侧不写死。
    """
    current = now or datetime.now()
    today = current.astimezone().date() if isinstance(current, datetime) else today_date()
    if isinstance(day, datetime):
        requested = day.astimezone().date() if day.tzinfo else day.date()
    else:
        requested = day or today
    earliest = today - timedelta(days=LOOKBACK_DAYS - 1)
    target = min(max(requested, earliest), today)

    audit_path = Path(config_dir) / str(audit_filename or EMPTY_AUDIT)
    tail = read_audit_tail(audit_path)
    records = list(tail.records)
    audit_lines = tail.lines_seen
    audit_bytes = tail.bytes_read
    audit_truncated = tail.truncated
    skipped = tail.skipped
    # 轮转备份只在看「昨天」时读；同样有界。
    if target == today - timedelta(days=1):
        backup = read_audit_tail(audit_path.with_name(audit_path.name + ".1"))
        records.extend(backup.records)
        audit_lines += backup.lines_seen
        audit_bytes += backup.bytes_read
        audit_truncated = audit_truncated or backup.truncated
        skipped += backup.skipped

    day_records = [record for record in records
                   if _local_date(record["_ts"]) == target]
    if character_id:
        day_records = [record for record in day_records
                       if _row_owned_by(record, character_id, strict=strict_ownership)]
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
        text, reason = sessions.user_text(session_id, turn_id)
        text = text.strip()
        if text:
            title, note = text[:40], ""
        elif reason == "budget":
            # 预算用尽 ≠ 记录不存在：说清「这次没读到」，别谎报会话已丢失。
            title, note = TITLE_SESSION_BUDGET, NOTE_SESSION_BUDGET
        else:
            title, note = TITLE_SESSION_MISSING, NOTE_SESSION_MISSING
        tools = tuple(_tool(record) for record in group)
        total_ms, counted = _sum_durations(group)
        tasks.append(TimelineTask(
            kind="turn",
            started=group[0]["_ts"].astimezone(),
            title=title,
            label="任务",
            tools=tools,
            total_ms=total_ms,
            total_provided=counted > 0,
            total_complete=counted == len(group),
            note=note,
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
        audit_truncated=audit_truncated,
        tasks_truncated=len(tasks) > MAX_TASKS,
        audit_lines=audit_lines,
        audit_bytes=audit_bytes,
        skipped_lines=skipped,
    )


def today_date() -> date:
    """本地今天（拆成函数便于测试替换时钟）。"""
    return datetime.now().astimezone().date()
