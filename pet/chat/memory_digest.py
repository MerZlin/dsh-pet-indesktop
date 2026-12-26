# -*- coding: utf-8 -*-
"""日/周/月纪要：温冷层的压缩索引，**带原始回合指针**。

纯函数 + 一个极小的旁路目录，零 Qt、零网络、零第三方依赖、**零 LLM 调用**。

为什么要指针
------------
摘要一定是**有损**的（这是压缩的定义），所以它不能成为唯一真源。每条纪要因此
强制携带三样东西，缺一不成纪要：

1. **来源回合指针** ``turn_refs``：每条 ``{session_id, message_id, role,
   created_at}``。删掉整段 ``summary`` 之后仍然能顺着它把原文取回来
   （:func:`resolve_turn_refs`），用例 ``test_summary_can_be_deleted_and_the_
   original_still_resolves`` 钉的就是这条。
2. **覆盖时间范围**：``period_start``/``period_end`` 是日历档（哪一天的日纪要、
   哪一周、哪一月），``covered_from``/``covered_to`` 是这批回合**真实**的首末
   时间戳——两者都写，因为"这一档里其实只有一条消息"和"这一档被扫过但没内容"
   在只看日历档时无法区分。
3. **截断状态**：``refs_total`` / ``refs_truncated``（指针本身有没有被截）、
   ``summary_truncated``（摘要有没有因为字数上限被切）。截断必须**如实标记**，
   不许让调用方以为拿到的是全集。

落盘位置
--------
``<角色目录>/.memory-digest/digests.json``，与会话文件同级的**子目录**——和
``.dream/`` 同一个理由：同级的 ``*.json`` 会被 ``SessionStore.list()`` 当成会话
枚举、解析失败还会改名 ``.corrupt-<ts>``。没有纪要时**一个目录都不建**
（``save([])`` 与空 ``refresh()`` 都是零写），所以没聊过天的用户目录一个字节都不变。

派生数据，不是真源
------------------
本模块写的东西**全部可以重建**：删掉 ``.memory-digest/`` 下一次刷新就长回来，
内容由会话文件决定。所以它不用 ``ChatMemory`` 那套跨进程锁——两个进程同时刷新是
最后写者胜，丢的那一轮在下一次刷新自动补齐（真源那份会话文件从没被改动，用例
``test_digest_refresh_is_idempotent_and_never_touches_sessions`` 钉住了这一点）。

摘要怎么压
----------
**确定性抽取式**，不调模型：优先取用户侧回合的正文，每轮截到
``DIGEST_SUMMARY_TURN_CHARS``，用「；」连起来再截到 ``DIGEST_SUMMARY_CHARS``。
好处是可离线、可重复、零成本、两次刷新同输入同输出；代价是有损——所以才必须带
指针。任何"让模型改写摘要"的路线都要动网络与成本，不在本批。

温/冷
-----
:meth:`DigestStore.warm` 给出**近期窗口**内的纪要（按 ``WARM_DIGEST_AGE_DAYS``
分档，日 3 天 / 周 14 天 / 月 62 天），它们进温层注入；其余（含被
:meth:`DigestStore.prune` 轮转归档的）是冷层——**默认不注入**，
:meth:`DigestStore.search` 仍然查得到。
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Iterable

from ..memory_digest_core import Candidate, SCALES, SelectedExcerpt, select_scales
from ..memory_digest_core import period_of as period_of
from .memory_recall import extract_keywords
SCALE_LABELS = {"day": "日", "week": "周", "month": "月"}

#: 旁路目录与文件名（子目录：绝不能被会话枚举看见）。
DIGEST_DIRNAME = ".memory-digest"
DIGESTS_NAME = "digests.json"
DIGEST_VERSION = 1

#: 摘要预算：单轮正文上限、整条摘要上限。
#:
#: 这两个数字与 ``WARM_DIGEST_CHAR_LIMIT`` **必须自洽**：一条摘要的最大长度乘上
#: ``WARM_DIGEST_MAX`` 再加抬头必须塞得进温层纪要段，否则"纪要永远进不了注入段"
#: （本批实测踩过：摘要 400 字符 + 段上限 300 → ``render_digest_block`` 恒返回空串）。
#: 用例 ``test_a_max_length_summary_still_fits_the_warm_block`` 钉住这条自洽性。
DIGEST_SUMMARY_TURN_CHARS = 32
DIGEST_SUMMARY_CHARS = 64
#: 一条纪要最多保留多少条回合指针（超了如实标 ``refs_truncated``）。
DIGEST_MAX_TURN_REFS = 40
#: 刷新时最多读多少个会话文件 / 单个文件最大字节 / 最多解析多少条消息。
#: 三个上限都为了「刷新成本只跟活跃会话有关，不跟历史总量有关」。
DIGEST_MAX_SOURCE_FILES = 24
DIGEST_MAX_FILE_BYTES = 2 * 1024 * 1024
DIGEST_MAX_MESSAGES = 4000
#: 回看窗口（天）：更早的会话不再计入新纪要。
DIGEST_LOOKBACK_DAYS = 400
#: 每档最多保留几条在温层（超出的按 ``digest_rotated`` 归档成冷层，**不删除**）。
DIGEST_KEEP_PER_SCALE = {"day": 21, "week": 12, "month": 12}
#: 硬上限：超过这么多条时按"最老的已归档"先丢（容量必须硬生效，不能无界增长）。
DIGEST_HARD_MAX = 240
DIGEST_ROTATE_REASON = "digest_rotated"

#: 温层窗口：某条纪要的 ``period_end`` 距今不超过这么多天，它就在温层。
WARM_DIGEST_AGE_DAYS = {"day": 3.0, "week": 14.0, "month": 62.0}
#: 温层纪要块的硬字符上限与条数上限（与 ``memory_tiers.HOT/WARM_CHAR_LIMIT``
#: 一起构成一次对话注入总量的三段）。
WARM_DIGEST_CHAR_LIMIT = 300
WARM_DIGEST_MAX = 3
WARM_DIGEST_HEADER = (
    "【近期纪要】以下是最近对话的压缩索引（有损）；需要细节时不要凭纪要编造。"
)
#: 后台刷新的最小间隔（秒）。
DIGEST_REFRESH_SECONDS = 1800.0

#: ``session_id`` 允许的形态。不合法的一律**不进指针**：指针会被拿去拼路径，
#: 一个带分隔符/``..`` 的 id 就是一次越界读。
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
#: 会话文件名（``memory.json`` 不是会话，虽然它同目录且同样是 ``.json``）。
_MEMORY_FILE_NAME = "memory.json"

_WRITE_ATTEMPTS = 4
_RETRY_BASE_DELAY = 0.02
#: 纪要文件的 mtime+size 读取缓存（每轮对话都要读一次，图它便宜）。
_CACHE: dict[str, tuple[int, int, list[dict[str, Any]]]] = {}
_CACHE_LOCK = threading.Lock()


# ---------------------------------------------------------------- 小工具
def _now(now: datetime | None) -> datetime:
    return (now or datetime.now().astimezone()).astimezone()


def _parse_iso(value: Any) -> "datetime | None":
    try:
        parsed = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    return parsed.astimezone() if parsed.tzinfo else parsed.replace(
        tzinfo=_now(None).tzinfo)


def _safe_id(value: Any) -> str:
    text = str(value or "").strip()
    return text if _SAFE_ID_RE.match(text) else ""


def _scale_of(value: Any) -> str:
    scale = str(value or "").strip().lower()
    return scale if scale in SCALES else ""


def _digest_id(scale: str, period_start: str) -> str:
    return f"{scale}:{period_start}"


def _summarize(items: "list[tuple[dict[str, Any], datetime]]") -> "tuple[str, bool]":
    """确定性抽取式摘要：用户侧回合优先，返回 ``(summary, truncated)``。"""
    truncated = False
    parts: list[str] = []

    def _collect(source: Iterable[tuple[dict[str, Any], datetime]],
                 prefix: bool) -> list[str]:
        nonlocal truncated
        collected: list[str] = []
        for turn, _at in source:
            text = " ".join(str(turn.get("content") or "").split())
            if not text:
                continue
            if len(text) > DIGEST_SUMMARY_TURN_CHARS:
                text = text[:DIGEST_SUMMARY_TURN_CHARS] + "…"
                truncated = True
            if prefix:
                text = f"{turn.get('role') or '?'}：{text}"
            collected.append(text)
        return collected

    parts = _collect(
        [(turn, at) for turn, at in items if str(turn.get("role")) == "user"],
        prefix=False)
    if not parts:
        # 全是助手说的（或角色缺失）：退到全量回合并带上角色前缀，
        # 否则"这一档只有回复"会压出一段没人称的碎片。
        parts = _collect(items, prefix=True)
    joined = "；".join(parts)
    if len(joined) > DIGEST_SUMMARY_CHARS:
        joined = joined[:DIGEST_SUMMARY_CHARS] + "…"
        truncated = True
    return joined, truncated


def _build_record(
    scale: str,
    period_start: datetime,
    period_end: datetime,
    items: "list[tuple[dict[str, Any], datetime]]",
    now: datetime,
) -> dict[str, Any]:
    refs: list[dict[str, str]] = []
    journal: list[str] = []
    for turn, at in items:
        session_id = _safe_id(turn.get("session_id"))
        message_id = str(turn.get("message_id") or "").strip()
        if not session_id or not message_id:
            continue
        refs.append({
            "session_id": session_id,
            "message_id": message_id,
            "role": str(turn.get("role") or ""),
            # 指针里的时间戳**原样保留盘上那串**（不换成别的时区表示）：它是
            # 指回原始 journal 的一部分，改写表示等于让"指针还指得回去吗"变成
            # 一个需要时区换算才能回答的问题。
            "created_at": str(turn.get("created_at") or ""),
        })
        if session_id not in journal:
            journal.append(session_id)
    refs_total = len(refs)
    summary, summary_truncated = _summarize(items)
    stamp = now.isoformat()
    start_text = period_start.isoformat()
    return {
        "id": _digest_id(scale, start_text),
        "scale": scale,
        "period_start": start_text,
        "period_end": period_end.isoformat(),
        "covered_from": str(items[0][0].get("created_at") or "") if items else "",
        "covered_to": str(items[-1][0].get("created_at") or "") if items else "",
        "created_at": stamp,
        "updated_at": stamp,
        "summary": summary,
        "summary_truncated": bool(summary_truncated),
        "turn_refs": refs[:DIGEST_MAX_TURN_REFS],
        "refs_total": refs_total,
        "refs_truncated": refs_total > DIGEST_MAX_TURN_REFS,
        "journal_files": journal[:DIGEST_MAX_SOURCE_FILES],
    }


def build_digests(
    turns: Iterable[dict[str, Any]],
    *,
    now: datetime | None = None,
    scales: Iterable[str] = SCALES,
) -> list[dict[str, Any]]:
    """把回合列表压成日/周/月纪要（每个 ``(scale, period)`` 一条）。

    ``turns`` 每项须带 ``session_id`` / ``message_id`` / ``role`` / ``content`` /
    ``created_at``；缺 ``created_at`` 或指针字段的项**直接跳过**（宁可少一条纪要，
    也不留一条指不回去的纪要）。返回值按 ``(scale 顺序, period_start)`` 定序，
    同输入两次调用逐字段相同（``created_at`` 取 ``now``）。
    """
    moment = _now(now)
    wanted = [scale for scale in (_scale_of(item) for item in scales) if scale]
    prepared: list[tuple[dict[str, Any], datetime]] = []
    for turn in turns or ():
        if not isinstance(turn, dict):
            continue
        at = _parse_iso(turn.get("created_at"))
        if at is None:
            continue
        if not _safe_id(turn.get("session_id")) or not str(
                turn.get("message_id") or "").strip():
            continue
        prepared.append((turn, at))
    records: list[dict[str, Any]] = []
    for scale in wanted:
        buckets: dict[str, tuple[datetime, datetime, list]] = {}
        for turn, at in prepared:
            start, end = period_of(at, scale)
            key = start.isoformat()
            bucket = buckets.get(key)
            if bucket is None:
                bucket = (start, end, [])
                buckets[key] = bucket
            bucket[2].append((turn, at))
        for key in sorted(buckets):
            start, end, items = buckets[key]
            items.sort(key=lambda pair: (pair[1], str(pair[0].get("message_id") or "")))
            records.append(_build_record(scale, start, end, items, moment))
    return records


# ---------------------------------------------------------------- 读原文（指针）
def _read_session_messages(char_dir: Path, session_id: str) -> list[dict[str, Any]]:
    """读一个会话文件的 ``messages``；读不到/不合法一律空列表（绝不抛）。"""
    safe = _safe_id(session_id)
    if not safe:
        return []
    path = Path(char_dir) / f"{safe}.json"
    try:
        if path.stat().st_size > DIGEST_MAX_FILE_BYTES:
            return []
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    messages = raw.get("messages") if isinstance(raw, dict) else None
    if not isinstance(messages, list):
        return []
    return [item for item in messages if isinstance(item, dict)]


def resolve_turn_refs(
    record: dict[str, Any],
    char_dir: Path | str,
) -> list[dict[str, Any]]:
    """顺着一条纪要的 ``turn_refs`` 把原文取回来（摘要之后真正的真源）。

    返回与 ``turn_refs`` 等长的列表，每项 ``{session_id, message_id, role,
    created_at, content, found}``。**找不到就如实 ``found=False`` + ``content=""``**
    ——会话被删、被改、被清空时绝不编一段看起来像原文的东西。
    """
    directory = Path(char_dir)
    cache: dict[str, list[dict[str, Any]]] = {}
    resolved: list[dict[str, Any]] = []
    for ref in record.get("turn_refs") or ():
        if not isinstance(ref, dict):
            continue
        session_id = _safe_id(ref.get("session_id"))
        message_id = str(ref.get("message_id") or "")
        item = {
            "session_id": session_id,
            "message_id": message_id,
            "role": str(ref.get("role") or ""),
            "created_at": str(ref.get("created_at") or ""),
            "content": "",
            "found": False,
        }
        if session_id and message_id:
            if session_id not in cache:
                cache[session_id] = _read_session_messages(directory, session_id)
            for message in cache[session_id]:
                if str(message.get("message_id") or "") == message_id:
                    item["content"] = str(message.get("content") or "")
                    item["found"] = True
                    break
        resolved.append(item)
    return resolved


# ---------------------------------------------------------------- 存储
def _cached_digests(path: str, stamp: "tuple[int, int]") -> "list[dict[str, Any]] | None":
    with _CACHE_LOCK:
        hit = _CACHE.get(path)
    if hit is None or (hit[0], hit[1]) != stamp:
        return None
    return [dict(item) for item in hit[2]]


def _store_cache(path: str, stamp: "tuple[int, int]",
                 records: list[dict[str, Any]]) -> None:
    with _CACHE_LOCK:
        _CACHE[path] = (stamp[0], stamp[1], [dict(item) for item in records])


def _invalidate_cache(path: str) -> None:
    with _CACHE_LOCK:
        _CACHE.pop(path, None)


def _is_archived(record: dict[str, Any]) -> bool:
    return bool(record.get("archived"))


def digest_tier(record: dict[str, Any], now: datetime | None = None) -> str:
    """``warm``（近期且未归档）/ ``cold``（归档或已过期）。纪要**没有热档**。

    热层是"少量稳定偏好与长期约束"的恒定注入，纪要是有损的时间切片，不该占那个
    预算（它进温层，与 related fact/lesson/topic 一起被看到）。
    """
    if _is_archived(record):
        return "cold"
    scale = _scale_of(record.get("scale")) or "day"
    limit = WARM_DIGEST_AGE_DAYS.get(scale, 0.0)
    end = _parse_iso(record.get("period_end"))
    if end is None:
        return "cold"
    age_days = (_now(now).timestamp() - end.timestamp()) / 86400.0
    return "warm" if age_days <= limit else "cold"


class DigestStore:
    """一个角色目录下的纪要旁路存储（派生数据：可重建、无需跨进程锁）。

    ``char_dir`` 与 ``ChatMemory.path.parent`` 是同一个目录（会话与 ``memory.json``
    都在那儿），所以纪要目录天然按角色、按实例（``SessionStore`` 的实例后缀）隔离。
    """

    def __init__(self, char_dir: Path | str) -> None:
        self.char_dir = Path(char_dir)

    # ------------------------------------------------------------ 路径
    @property
    def dir(self) -> Path:
        return self.char_dir / DIGEST_DIRNAME

    @property
    def path(self) -> Path:
        return self.dir / DIGESTS_NAME

    # ------------------------------------------------------------ 读
    def load(self) -> list[dict[str, Any]]:
        """读全部纪要（含冷层）；文件不存在/损坏 → 空列表，绝不抛。"""
        path = self.path
        try:
            stat = path.stat()
        except OSError:
            _invalidate_cache(str(path))
            return []
        stamp = (stat.st_mtime_ns, stat.st_size)
        cached = _cached_digests(str(path), stamp)
        if cached is not None:
            return cached
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        items = raw.get("digests") if isinstance(raw, dict) else None
        records = [dict(item) for item in items if isinstance(item, dict)] \
            if isinstance(items, list) else []
        _store_cache(str(path), stamp, records)
        return records

    def warm(self, *, now: datetime | None = None) -> list[dict[str, Any]]:
        """温层纪要：未归档且在各自的近期窗口内，按 ``period_end`` 倒序。"""
        moment = _now(now)
        items = [record for record in self.load()
                 if digest_tier(record, moment) == "warm"]
        items.sort(key=lambda record: (str(record.get("period_end") or ""),
                                       str(record.get("id") or "")), reverse=True)
        return items

    def cold(self, *, now: datetime | None = None) -> list[dict[str, Any]]:
        """冷层纪要：已归档 / 过期。**不注入**，但 ``search`` 查得到。"""
        moment = _now(now)
        items = [record for record in self.load()
                 if digest_tier(record, moment) != "warm"]
        items.sort(key=lambda record: (str(record.get("period_end") or ""),
                                       str(record.get("id") or "")), reverse=True)
        return items

    def search(
        self,
        query: str,
        *,
        now: datetime | None = None,
        include_cold: bool = True,
    ) -> list[dict[str, Any]]:
        """按查询回查纪要（默认含冷层）：关键词交集降序，同分按时间倒序。"""
        keywords = set(extract_keywords(str(query or "")))
        if not keywords:
            return []
        moment = _now(now)
        scored: list[tuple] = []
        for record in self.load():
            if not include_cold and digest_tier(record, moment) != "warm":
                continue
            text = f"{record.get('summary') or ''} {record.get('period_start') or ''}"
            overlap = len(set(extract_keywords(text)) & keywords)
            if overlap <= 0:
                continue
            scored.append((-overlap, str(record.get("period_end") or ""),
                           str(record.get("id") or ""), record))
        scored.sort(key=lambda row: row[:3])
        return [row[3] for row in scored]

    # ------------------------------------------------------------ 写
    def save(self, records: list[dict[str, Any]], *,
             now: datetime | None = None) -> bool:
        """原子写下整份纪要；**空列表什么都不写、也不建目录**。"""
        items = [dict(record) for record in records if isinstance(record, dict)]
        if not items:
            return True
        payload = json.dumps(
            {"version": DIGEST_VERSION,
             "updated_at": _now(now).isoformat(),
             "digests": items},
            ensure_ascii=False, indent=2)
        path = self.path
        delay = _RETRY_BASE_DELAY
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(
                dir=str(path.parent), prefix=path.name + ".", suffix=".tmp")
            tmp_path = Path(tmp_name)
            try:
                with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
                    handle.write(payload)
                    handle.flush()
                    os.fsync(handle.fileno())
                for attempt in range(1, _WRITE_ATTEMPTS + 1):
                    try:
                        os.replace(tmp_path, path)
                        break
                    except OSError:
                        if attempt >= _WRITE_ATTEMPTS:
                            raise
                        time.sleep(delay)
                        delay = min(delay * 2, 0.2)
            finally:
                tmp_path.unlink(missing_ok=True)
        except OSError:
            return False
        _invalidate_cache(str(path))
        return True

    def upsert(self, records: Iterable[dict[str, Any]], *,
               now: datetime | None = None) -> dict[str, Any]:
        """按 ``id`` 合并：新记录覆盖内容，**保留归档态与首次创建时间**。

        幂等：同一批记录重复合并结果不变（用例
        ``test_digest_refresh_is_idempotent_and_never_touches_sessions``）。
        """
        moment = _now(now)
        existing = {str(record.get("id") or ""): record for record in self.load()}
        added = 0
        updated = 0
        for record in records or ():
            if not isinstance(record, dict):
                continue
            key = str(record.get("id") or "")
            if not key:
                continue
            merged = dict(record)
            previous = existing.get(key)
            if previous is None:
                added += 1
            else:
                updated += 1
                merged["created_at"] = previous.get("created_at") or merged["created_at"]
                for flag in ("archived", "archived_at", "archived_reason"):
                    if flag in previous:
                        merged[flag] = previous[flag]
            existing[key] = merged
        ordered = sorted(
            existing.values(),
            key=lambda record: (SCALES.index(_scale_of(record.get("scale")) or "day")
                                if _scale_of(record.get("scale")) in SCALES else 0,
                                str(record.get("period_start") or "")))
        written = self.save(ordered, now=moment)
        return {"added": added, "updated": updated, "written": bool(written),
                "total": len(ordered)}

    def prune(self, *, now: datetime | None = None) -> int:
        """轮转：每档超出 ``DIGEST_KEEP_PER_SCALE`` 的**归档**（不删除）。

        再加一道 ``DIGEST_HARD_MAX``：真的堆到硬上限之后，最老的**已归档**条目才
        被丢掉——容量必须硬生效，不能因为"归档不删"而无界增长。
        """
        moment = _now(now)
        records = self.load()
        if not records:
            return 0
        archived = 0
        dropped = 0
        per_scale: dict[str, list[dict[str, Any]]] = {scale: [] for scale in SCALES}
        for record in records:
            scale = _scale_of(record.get("scale"))
            per_scale.setdefault(scale or "day", []).append(record)
        for scale in list(per_scale):
            bucket = per_scale[scale]
            bucket.sort(key=lambda record: str(record.get("period_start") or ""),
                        reverse=True)
            keep = max(1, int(DIGEST_KEEP_PER_SCALE.get(scale, 1)))
            for record in bucket[keep:]:
                if _is_archived(record):
                    continue
                record["archived"] = True
                record["archived_at"] = moment.isoformat()
                record["archived_reason"] = DIGEST_ROTATE_REASON
                archived += 1
        if len(records) > DIGEST_HARD_MAX:
            droppable = [record for record in records if _is_archived(record)]
            droppable.sort(key=lambda record: str(record.get("period_end") or ""))
            drop = set(id(record) for record in droppable[:len(records) - DIGEST_HARD_MAX])
            records = [record for record in records if id(record) not in drop]
            dropped = len(drop)
        if archived or dropped:
            self.save(records, now=moment)
        return archived

    # ------------------------------------------------------------ 刷新
    def _source_files(self, now: datetime) -> list[Path]:
        """要读的会话文件：``*.json``（排除 ``memory.json``），按 mtime 倒序取上限。"""
        try:
            candidates = [
                path for path in self.char_dir.glob("*.json")
                if path.is_file() and path.name != _MEMORY_FILE_NAME
            ]
        except OSError:
            return []
        stamped: list[tuple[float, Path]] = []
        for path in candidates:
            try:
                stamped.append((path.stat().st_mtime, path))
            except OSError:
                continue
        stamped.sort(key=lambda pair: pair[0], reverse=True)
        return [path for _stamp, path in stamped[:DIGEST_MAX_SOURCE_FILES]]

    def _read_turns(self, now: datetime) -> list[dict[str, Any]]:
        """把近期会话文件摊平成回合列表（有界：文件数/字节/消息数三个上限）。"""
        moment = _now(now)
        cutoff = moment - timedelta(days=DIGEST_LOOKBACK_DAYS)
        turns: list[dict[str, Any]] = []
        for path in self._source_files(moment):
            session_id = _safe_id(path.stem)
            if not session_id:
                continue
            try:
                if path.stat().st_size > DIGEST_MAX_FILE_BYTES:
                    continue
                raw = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            messages = raw.get("messages") if isinstance(raw, dict) else None
            if not isinstance(messages, list):
                continue
            for message in messages:
                if not isinstance(message, dict):
                    continue
                at = _parse_iso(message.get("created_at"))
                if at is None or at < cutoff:
                    continue
                turns.append({
                    "session_id": session_id,
                    "message_id": str(message.get("message_id") or ""),
                    "role": str(message.get("role") or ""),
                    "content": str(message.get("content") or ""),
                    # 原样保留盘上那串（指针要指回原文，不换表示）。
                    "created_at": str(message.get("created_at") or ""),
                })
                if len(turns) >= DIGEST_MAX_MESSAGES:
                    return turns
        return turns

    def refresh(self, *, now: datetime | None = None) -> dict[str, Any]:
        """从会话文件增量刷新日/周/月纪要；返回这次刷新的统计。

        没有回合时**零写**（不建目录、不碰 ``digests.json``）——没聊过天的用户目录
        一个字节都不变。会话原文永远只读。
        """
        moment = _now(now)
        turns = self._read_turns(moment)
        if not turns:
            return {"turns": 0, "built": 0, "added": 0, "updated": 0,
                    "archived": 0, "digests": len(self.load()), "written": False}
        records = build_digests(turns, now=moment)
        merged = self.upsert(records, now=moment)
        archived = self.prune(now=moment)
        return {
            "turns": len(turns),
            "built": len(records),
            "added": merged["added"],
            "updated": merged["updated"],
            "archived": archived,
            "digests": len(self.load()),
            "written": merged["written"],
        }


# ---------------------------------------------------------------- 渲染
def render_digest_block(
    records: Iterable[dict[str, Any]],
    *,
    char_limit: int = WARM_DIGEST_CHAR_LIMIT,
    max_entries: int = WARM_DIGEST_MAX,
) -> str:
    """把近期纪要渲染成温层里的一段（**硬字符上限 + 硬条数上限**）。

    一条都放不下时返回空串——纪要是有损索引，宁可不说，也不吐一段被切一半的
    摘要去误导模型。抬头本身占这段预算的一部分。
    """
    limit = max(0, int(char_limit))
    cap = max(0, int(max_entries))
    section = WARM_DIGEST_HEADER
    if len(section) > limit:
        return ""
    candidates = []
    fallback = ""
    nonempty = 0
    for record in records or ():
        summary = " ".join(str(record.get("summary") or "").split())
        if not summary:
            continue
        scale = _scale_of(record.get("scale"))
        day = str(record.get("period_start") or "")[:10]
        nonempty += 1
        if nonempty == 1:
            fallback = f"\n- [{SCALE_LABELS.get(scale, '记')}] {day} {summary}"
        start = _parse_iso(record.get("period_start"))
        at = _parse_iso(record.get("period_end")) or start
        if scale and start is not None and at is not None:
            candidates.append(Candidate(str(record.get("id") or ""), at, summary, ((scale, day),)))
    if nonempty == 1:
        return section + fallback if cap and len(section) + len(fallback) <= limit else ""

    def line(row: SelectedExcerpt) -> str:
        labels = "／".join(SCALE_LABELS[scale] for scale in dict.fromkeys(scale for scale, _ in row.periods))
        day = max(day for _, day in row.periods)
        return f"\n- [{labels}] {day} {row.text}"

    selected = select_scales(candidates, max_items=cap, max_bytes=limit - len(section),
                             measure=lambda row: len(line(row)), truncate=False)
    return section + "".join(map(line, selected)) if selected else ""
