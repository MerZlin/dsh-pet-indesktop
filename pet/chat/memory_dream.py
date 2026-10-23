# -*- coding: utf-8 -*-
"""全局记忆「dream 整理模式」（能力代号 v2b）的纯逻辑与调度壳。

依据 ``.scratch/memory-v2/SPEC-v2c-dream.md``（v9）。本模块**不 import
``pet.chat.memory``**（避免环）：``memory.py`` 在 ``apply_dream`` /
``record_decision`` 内部惰性 import 它取纯函数与格式助手；反过来本模块只依赖
``memory_recall``（纯）与标准库。它也**零 Qt 依赖**（与 ``memory_recall`` 同一
条纪律：测试不起 Qt 事件循环）。

职责（§5.3、§21.1）：

- 判定与计划：``rel`` / ``content_conflict``（在 ``memory_recall``）/
  ``should_hint_pair`` / ``pick_winner`` / ``build_plan`` / ``fact_should_archive``；
- 现状校验与 GC：``hint_status`` / ``gc_decisions``；
- 事务里的纯步骤：``verify_external``（第一段）/ ``verify_semantic``（第二段）/
  ``apply_merge`` / ``apply_archive`` / ``remaining_for``；
- 旁路文件格式：``HintRotation`` / ``Decision`` / state 与审计的序列化助手；
- 触发：``DreamSnapshot`` / ``should_run`` / ``DreamScheduler``。

**轮换账本的提交不在这里**：它是锁内读改写，属 ``memory.py`` 的
``_commit_rotation``（§9.1-10）。本模块只提供纯函数 ``HintRotation.mark``，
计划期预计值与提交期落盘共用它（§18.4 的 v9 自查-4：裁剪只有一份实现）。
"""

from __future__ import annotations

import hashlib
import json
import logging
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

from .memory_recall import (
    CONFLICT_HINT,
    INJECT_HINT_SELECTED_MAX,
    LAYERS,
    LEN_RATIO_MIN,
    PAIRWISE_SCAN_PER_LAYER,
    _entry_keywords,
    _last_activity,
    _now,
    conflict_key,
    content_conflict,
    is_archived,
    keyword_jaccard,
    layer_of,
    length_ratio,
    scan_scope,
    text_digest,
    text_key,
)

log = logging.getLogger(__name__)

# ---------------------------------------------------------------- 常量（§13.2）
#: 候选合并提示的相似度阈值（与 ARCHIVE_DUP_RATIO 同值但**用途不同**，不共用名字）。
SIMILAR_HINT_RATIO = 0.6
MAX_MERGES_PER_RUN = 20
#: 候选提示的**窗口**（每轮落进 ``state.suggestions`` 的条数）。
MAX_HINTS_PER_RUN = 20
#: 轮换记录的条数上限。只对"候选集合固定"时的结构上界 3×C(50,2)=3675 够用；
#: 账本没有 GC，历史键会累积，长期使用会触顶并淘汰**活键**（可达性退化，§7.4）。
MAX_HINT_HISTORY = 4000
#: 裁决集合上限（dismissed / ignored 各 500）。
MAX_DECISIONS = 500
#: ``merged_from`` 保留条数（传递继承后按序截断）。
MERGED_FROM_CAP = 5
#: 整理页签里冲突分组直接列出的组数，其余折叠为「还有 N 组」。
DISPLAY_CONFLICT_TOP = 3
#: 事实封存默认天数（设置键 ``chat_memory_dream_fact_archive_days`` 的默认值）。
FACT_ARCHIVE_DAYS_DEFAULT = 120.0
#: 审计里 ``text`` 字段的截断长度（够认出是哪条，又不让审计变成记忆的完整副本）。
AUDIT_TEXT_CHARS = 40
#: state 里候选提示的文本摘要长度。
STATE_TEXT_CHARS = 40
#: 调度 tick 间隔（秒）。
TICK_SECONDS = 300.0
#: 唤醒判定阈值：挂起期间墙上时钟照走、单调时钟不跟随（§6.1-2）。
WAKE_GAP_SECONDS = 60.0

# ---------------------------------------------------------------- 旁路文件（§5.1）
DREAM_DIRNAME = ".dream"
SNAPSHOT_NAME = "pre-dream.json"
AUDIT_NAME = "dream-audit.jsonl"
STATE_NAME = "dream-state.json"
DECISIONS_NAME = "dream-decisions.json"
HINTS_NAME = "dream-hints.json"
DREAM_FILES = (SNAPSHOT_NAME, AUDIT_NAME, STATE_NAME, DECISIONS_NAME, HINTS_NAME)

#: 瞬时原因（工作量没减少，只是本轮没做成）→ ``remaining_merges`` 写 ``None``。
TRANSIENT_REASONS = frozenset({
    "stale_id", "fingerprint", "activity_changed", "overlap_merged",
})
#: 永久原因（动作对象已经不需要再做）。
#: ``text_changed`` = 展示期内容绑定失配（§7.4）：用户确认的那两行已经变了，
#: ``conflict_key`` 随之失效，这一对不会以同一个 key 再次进窗口。
PERMANENT_REASONS = frozenset({
    "manual", "lesson", "bad_winner", "no_id", "ignored", "cleared",
    "text_changed",
})
#: 计入 ``state.failures`` 的失败原因（§10.3）：连续 ≥3 次 → 调度退避 7 天。
#: ``noop`` / ``cleared`` / ``inflight_dream`` 都不是失败。
FAILURE_REASONS = frozenset({
    "locked", "read_failed", "snapshot_failed", "write_failed",
})


# ================================================================ 数据结构（§20.1）
@dataclass(frozen=True)
class EntryRef:
    """动作前提指纹（§7.2）。``archived`` 用**显式**字段，不按 14 天隐式推断。"""

    id: str
    text_digest: str
    layer: str
    source: str
    archived: bool
    hits: int
    updated_at: str
    last_activity: float


@dataclass(frozen=True)
class MergeOp:
    winner: str
    losers: tuple[str, ...]
    origin: str                     # "exact" | "user_confirmed"
    score: float
    pair_key: str
    expect: tuple[EntryRef, ...]
    #: 展示期内容绑定（§7.4「预览确认绑定的是内容，不是计划对象」）：
    #: ``((id, text_digest), ...)``，只在 ``origin="user_confirmed"`` 且动作由 UI
    #: 构造时非空。第一段与第二段都要核：**用户看到的那两行**必须仍是盘上这两行，
    #: 否则就是"拿旧候选删掉已改内容"（计划对象比内容长寿，只有 digest 能证明）。
    hint_digests: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class ArchiveOp:
    entry_id: str
    layer: str                      # "fact" | "topic"
    reason: str                     # "stale_fact" | "stale_topic"
    age_days: float
    expect: EntryRef


@dataclass(frozen=True)
class HintPair:
    """候选合并建议——只进 state，不产生写动作。"""

    key: str                        # conflict_key（内容绑定）
    a: str
    b: str
    layer: str
    score: float
    a_digest: str
    b_digest: str
    text_a: str = ""
    text_b: str = ""


@dataclass(frozen=True)
class Decision:
    """裁决文件的一行（``.dream/dream-decisions.json``，§7.5.3）。

    ``key`` 是**查找键**；``a`` / ``b`` / ``a_digest`` / ``b_digest`` 只服务 GC
    （key 是哈希，反推不出 id 与 digest，不存就无从**证明**失效）。
    """

    kind: str                       # "dismissed" | "ignored"
    key: str
    a: str
    b: str
    a_digest: str
    b_digest: str
    at: str


@dataclass(frozen=True)
class Decisions:
    """整份裁决集合（纯函数入参的唯一形态）。"""

    dismissed: frozenset[str] = frozenset()
    ignored: frozenset[str] = frozenset()

    def is_empty(self) -> bool:
        return not self.dismissed and not self.ignored


@dataclass(frozen=True)
class HintRotation:
    """候选窗口的轮换账本（``.dream/dream-hints.json``，§7.4）。

    ``round`` = 已经提交过几次提示窗口（不是墙钟，不是 run 尝试次数）；
    ``shown[key]`` = 该对最后一次进窗口的轮次。
    """

    round: int = 0
    shown: Mapping[str, int] = field(default_factory=dict)

    def sort_rank(self, key: str) -> int:
        """排序键的前导项：没进过窗口 = ``-1`` = 最优先。"""
        return int(self.shown.get(key, -1))

    def mark(self, keys: Iterable[str], *, round_no: int) -> "HintRotation":
        """纯函数：增量合并本轮窗口的 key 并裁剪到 ``MAX_HINT_HISTORY``。

        v8：只做**增量合并**（``shown | {k: round_no}``），不整份替换；
        v9：裁剪也在这里、且只在这里——超限时按 ``(round, key)`` 升序删最前 N 个
        （同轮按 ``key`` 字典序）。``build_plan`` 的 ``rotation_after`` 与
        ``_commit_rotation`` 的落盘共用它，别处不许再写第二份排序/裁剪。
        """
        merged = dict(self.shown)
        for key in keys:
            merged[str(key)] = int(round_no)
        if len(merged) > MAX_HINT_HISTORY:
            ordered = sorted(merged.items(), key=lambda item: (item[1], item[0]))
            for key, _round in ordered[:len(merged) - MAX_HINT_HISTORY]:
                merged.pop(key, None)
        return HintRotation(round=int(round_no), shown=merged)


@dataclass
class DreamPlan:
    merges: list[MergeOp] = field(default_factory=list)
    archives: list[ArchiveOp] = field(default_factory=list)
    hints: list[HintPair] = field(default_factory=list)
    rotation_after: HintRotation = field(default_factory=HintRotation)
    remaining_merges: int = 0
    skipped: list[tuple[str, str]] = field(default_factory=list)
    #: 本轮 ``scan_scope()`` 的覆盖统计（审计 ``over_cap`` 与 state 取自同一个对象）
    coverage: Any = None

    def is_empty(self) -> bool:
        """只有 hints 时也算 empty（不写 ``memory.json``）。"""
        return not self.merges and not self.archives

    def summary(self) -> dict[str, Any]:
        archive_topic = sum(1 for op in self.archives if op.layer == "topic")
        archive_fact = sum(1 for op in self.archives if op.layer == "fact")
        return {
            "merged": len(self.merges),
            "archive_topic": archive_topic,
            "archive_fact": archive_fact,
            "hints": len(self.hints),
            "skipped_overlap": sum(
                1 for _op, why in self.skipped if why == "overlap_merged"),
            "skipped_archived": sum(
                1 for _op, why in self.skipped if why == "no_time"),
            "remaining_merges": self.remaining_merges,
        }

    def actions_payload(self) -> dict[str, Any]:
        """``plan_id`` 的动作部分（merges + archives，**不含** hints）。"""
        return {
            "merges": [
                {"winner": op.winner, "losers": list(op.losers), "origin": op.origin}
                for op in self.merges
            ],
            "archives": [
                {"id": op.entry_id, "layer": op.layer, "reason": op.reason}
                for op in self.archives
            ],
        }

    def plan_id(self) -> str:
        payload = json.dumps(
            self.actions_payload(), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


@dataclass
class DreamResult:
    ok: bool
    reason: str
    before: int = 0
    after: int = 0
    committed: dict[str, int] = field(default_factory=dict)
    skipped: dict[str, int] = field(default_factory=dict)
    remaining_merges: "int | None" = 0
    audit_failed: bool = False
    plan_id: str = ""
    run_id: str = ""
    suggestions: list[dict[str, Any]] = field(default_factory=list)


@dataclass(frozen=True)
class GcStats:
    """GC 的统计口径（§7.5.3 的唯一权威；断言只能按这三个字段写）。"""

    tier_a_deleted: int = 0
    tier_a_skipped_reason: "str | None" = None
    tier_d_deleted: int = 0


@dataclass(frozen=True)
class DreamState:
    """调度与 UI 读的 state 摘要（``dream-state.json`` 的内存形态）。"""

    last_run_at: "datetime | None" = None
    last_scan_at: "datetime | None" = None
    failures: int = 0
    remaining_merges: "int | None" = 0
    suggestions: tuple[dict[str, Any], ...] = ()
    #: 最后一次失败的时间（退避的参照点之一，§10.2 末条）。
    last_failure_at: "datetime | None" = None
    raw: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class DreamSnapshot:
    """一次 tick 的信号快照（§6.4）。全部字段都是"现在这一刻"的。"""

    system_idle_seconds: float
    effective_idle_seconds: float
    inflight_chat: bool
    inflight_extract: bool
    tick_gap_wall: float
    tick_gap_mono: float
    now_monotonic: float


# ================================================================ 小工具
def is_manual(entry: Mapping[str, Any]) -> bool:
    """``source == "manual"``（dream 红线的唯一判据）。"""
    return str(entry.get("source", "")).strip().lower() == "manual"


def entry_id(entry: Mapping[str, Any]) -> str:
    return str(entry.get("id", "") or "")


def hits_of(entry: Mapping[str, Any]) -> int:
    try:
        return int(entry.get("hits", 0) or 0)
    except (TypeError, ValueError):
        return 0


def explicit_archived(entry: Mapping[str, Any]) -> bool:
    """盘上**显式** ``archived``（不按 14 天隐式推断——那会随 now 漂移）。"""
    return bool(entry.get("archived"))


def merged_from_of(entry: Mapping[str, Any]) -> list[str]:
    raw = entry.get("merged_from")
    if not isinstance(raw, list):
        return []
    return [str(item) for item in raw if str(item)]


def entry_ref(entry: Mapping[str, Any]) -> EntryRef:
    """条目的前提指纹（§7.2）。

    ``last_activity`` 走 ``_last_activity``（三者取 **max**，§11.1.1）：取"第一个
    可解析值"会让 fact 的封存判定被最老的时间戳绑架——``last_hit_at`` 在 200 天
    前、``updated_at`` 是今天的两条数据里，真实活跃时间是今天。
    """
    return EntryRef(
        id=entry_id(entry),
        text_digest=text_digest(entry.get("text", "")),
        layer=layer_of(entry),
        source="manual" if is_manual(entry) else "auto",
        archived=explicit_archived(entry),
        hits=hits_of(entry),
        updated_at=str(entry.get("updated_at", "") or ""),
        last_activity=_last_activity(dict(entry)),
    )


def keyword_set(entry: Mapping[str, Any]) -> frozenset[str]:
    return frozenset(_entry_keywords(dict(entry)))


def truncate_text(text: Any, limit: int = AUDIT_TEXT_CHARS) -> str:
    return str(text or "")[:max(0, int(limit))]


def layer_rank(entry: Mapping[str, Any]) -> int:
    order = {"user": 0, "fact": 1, "lesson": 2, "topic": 3}
    return order.get(layer_of(entry), 1)


def _iso_epoch(value: Any) -> float:
    try:
        return datetime.fromisoformat(str(value)).timestamp()
    except (TypeError, ValueError):
        return 0.0


# ================================================================ 谓词（§7.1.1）
def _similar(a: Mapping[str, Any], b: Mapping[str, Any]) -> bool:
    if length_ratio(dict(a), dict(b)) < LEN_RATIO_MIN:
        return False
    return keyword_jaccard(keyword_set(a), keyword_set(b)) >= SIMILAR_HINT_RATIO


def rel(a: Mapping[str, Any], b: Mapping[str, Any]) -> str:
    """文本关系四分类（互斥、穷尽）：``exact`` → ``conflict`` → ``similar`` → ``none``。

    判定顺序就是返回值顺序，先命中先返回（同一对只有一个分类）。跨层**只**有
    ``none``：不同层不是「同一件事的两种说法」（表一 CF3 / 表二 M24）。
    """
    if layer_of(a) != layer_of(b):
        return "none"
    left, right = text_key(a.get("text", "")), text_key(b.get("text", ""))
    if not left or not right:
        return "none"
    if left == right:
        return "exact"
    if content_conflict(dict(a), dict(b)):
        return "conflict"
    if _similar(a, b):
        return "similar"
    return "none"


def hint_manual_ok(a: Mapping[str, Any], b: Mapping[str, Any]) -> bool:
    """两条 manual 不提示（表二 M11/M22）。"""
    return int(is_manual(a)) + int(is_manual(b)) <= 1


def hint_archive_ok(a: Mapping[str, Any], b: Mapping[str, Any]) -> bool:
    """归档态同态 → 允许；异态时**封存方不能是 manual**（M6/M7/M9/M10/M13/…）。"""
    if explicit_archived(a) == explicit_archived(b):
        return True
    sealed = a if explicit_archived(a) else b
    return not is_manual(sealed)


def should_hint_pair(
    a: Mapping[str, Any],
    b: Mapping[str, Any],
    *,
    ignored: frozenset[str] | set[str] = frozenset(),
) -> bool:
    """③ 现在允不允许给「建议合并」提示（与 ② 互不派生；分支写在函数里）。

    只查 ``ignored``（候选「忽略」），不查 ``dismissed``（那是 ② 的集合）——
    两个集合混用一个参数名会让"点『忽略』把冲突提示也压掉"且不报错。
    """
    if layer_of(a) != layer_of(b):
        return False
    if layer_of(a) not in ("fact", "topic", "lesson"):
        return False                  # user 按 Q7 不进候选提示
    kind = rel(a, b)
    if kind == "similar":
        pass                          # 近似重复：恒可候选
    elif kind == "exact" and explicit_archived(a) != explicit_archived(b):
        pass                          # 精确重复只在**归档态不一致**时可候选
    else:
        return False
    if not hint_manual_ok(a, b):
        return False
    if not hint_archive_ok(a, b):
        return False
    return conflict_key(dict(a), dict(b)) not in ignored


# ================================================================ winner（§7.6-3）
def manual_count(group: Sequence[Mapping[str, Any]]) -> int:
    return sum(1 for entry in group if is_manual(entry))


def has_both_archive_states(group: Sequence[Mapping[str, Any]]) -> bool:
    states = {explicit_archived(entry) for entry in group}
    return len(states) > 1


def sealed_member(group: Sequence[Mapping[str, Any]]) -> "Mapping[str, Any] | None":
    for entry in group:
        if explicit_archived(entry):
            return entry
    return None


def active_member(group: Sequence[Mapping[str, Any]]) -> "Mapping[str, Any] | None":
    for entry in group:
        if not explicit_archived(entry):
            return entry
    return None


def pick_winner(group: Sequence[Mapping[str, Any]]) -> "str | None":
    """三个**互斥出口**，命中即返回；返回 ``None`` 是"资格否决"而不是选举失败。

    出口 A 资格否决：manual 数 ≥ 2（表二 M11/M22），或异态且封存方是 manual
    （M7/M10/M18/M21）。出口 B 异态：活跃方胜（**不看** hits/updated_at/id）。
    出口 C 同态：``manual → hits 高 → updated_at 新 → id 字典序小``。
    """
    if len(group) < 2:
        return None
    if manual_count(group) >= 2:
        return None
    if has_both_archive_states(group):
        sealed = sealed_member(group)
        if sealed is not None and is_manual(sealed):
            return None
        active = active_member(group)
        return entry_id(active) if active is not None else None
    ordered = sorted(
        group,
        key=lambda entry: (
            not is_manual(entry),
            -hits_of(entry),
            -_iso_epoch(entry.get("updated_at")),
            entry_id(entry),
        ),
    )
    return entry_id(ordered[0])


# ================================================================ fact 封存（§11.1.1）
def fact_should_archive(
    entry: Mapping[str, Any],
    now: datetime,
    *,
    days: float = FACT_ARCHIVE_DAYS_DEFAULT,
) -> bool:
    """fact 软封存判定式（实现只许照抄 §11.1.1）。

    活跃时间取 ``max(last_hit_at, updated_at, created_at)``——真实召回优先；三个
    时间戳全缺 → 不判过期（宁可留着）；边界是 ``>=``；**没有 hits 门槛**。
    """
    if layer_of(entry) != "fact":
        return False
    if is_manual(entry):
        return False
    if explicit_archived(entry):
        return False
    active = _last_activity(dict(entry))
    if active <= 0:
        return False
    return (_now(now).timestamp() - active) / 86400.0 >= float(days)


def topic_should_archive(entry: Mapping[str, Any], now: datetime) -> bool:
    """topic 硬归档（既有 14 天规则；dream 不另写一套天数算术）。"""
    if layer_of(entry) != "topic":
        return False
    if is_manual(entry):
        return False
    if explicit_archived(entry):
        return False
    return is_archived(dict(entry), _now(now))


def fact_archive_days(config: Any) -> float:
    if config is None:
        return FACT_ARCHIVE_DAYS_DEFAULT
    try:
        value = float(config.get("chat_memory_dream_fact_archive_days",
                                 FACT_ARCHIVE_DAYS_DEFAULT))
    except (TypeError, ValueError):
        return FACT_ARCHIVE_DAYS_DEFAULT
    return value if value > 0 else FACT_ARCHIVE_DAYS_DEFAULT


# ================================================================ 计划（§7.6）
def build_plan(
    entries: list[dict[str, Any]],
    *,
    now: datetime,
    config: Any = None,
    decisions: Decisions = Decisions(),
    rotation: HintRotation = HintRotation(),
) -> DreamPlan:
    """纯函数：**不读盘、不看时钟、不写任何东西**（``now`` / ``decisions`` /
    ``rotation`` 全部显式传入）。

    顺序（不可交换）：① 线性阶段（全库：归一化/指纹/精确重复分桶/封存判定）→
    ② 精确重复合并（前 ``MAX_MERGES_PER_RUN`` 组）→ ③ 跨类重叠（merges 优先）→
    ④ 候选提示（扫描范围 → 谓词过滤含 ``ignored`` → 按轮换键排序 → 窗口 20）。
    冲突**不在**计划里（它由 ``detect_conflicts`` 现算，不产生动作）。
    """
    moment = _now(now)
    plan = DreamPlan()
    usable: list[dict[str, Any]] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        if not entry_id(entry):
            # 缺 id 的老条目不进整理（EntryRef/conflict_key/重定向都按 id 定位）。
            plan.skipped.append(("entry", "no_id"))
            continue
        usable.append(entry)

    # ② 精确重复分组：桶是划分，天然互斥（同一 id 不会进两组）
    buckets: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for entry in usable:
        bucket_key = (layer_of(entry), text_key(entry.get("text", "")))
        if not bucket_key[1]:
            continue
        buckets.setdefault(bucket_key, []).append(entry)

    merge_candidates: list[tuple[tuple[int, str], MergeOp]] = []
    for (layer, key), group in buckets.items():
        if len(group) < 2:
            continue
        if layer not in ("fact", "topic"):
            continue                                  # 表二 M12/M16/M23
        if has_both_archive_states(group):
            continue                                  # 归档态不同不自动合并（M2/M6/M7）
        if manual_count(group) >= 2:
            continue                                  # M11：必然要删一条 manual
        winner = pick_winner(group)
        if winner is None:
            plan.skipped.append(("merge", "bad_winner"))
            continue
        losers = tuple(sorted(
            entry_id(entry) for entry in group if entry_id(entry) != winner))
        if not losers:
            plan.skipped.append(("merge", "bad_winner"))
            continue
        op = MergeOp(
            winner=winner,
            losers=losers,
            origin="exact",
            score=1.0,
            pair_key=hashlib.sha256(f"{layer}|{key}".encode("utf-8")).hexdigest()[:16],
            expect=tuple(entry_ref(entry) for entry in group),
        )
        merge_candidates.append(((layer_rank(group[0]), key), op))

    merge_candidates.sort(key=lambda item: item[0])
    plan.merges = [op for _order, op in merge_candidates[:MAX_MERGES_PER_RUN]]
    plan.remaining_merges = max(0, len(merge_candidates) - MAX_MERGES_PER_RUN)

    # ③ 封存 / 归档
    days = fact_archive_days(config)
    merge_member_ids = set()
    for op in plan.merges:
        merge_member_ids.add(op.winner)
        merge_member_ids.update(op.losers)

    archives: list[ArchiveOp] = []
    for entry in usable:
        current = entry_id(entry)
        if current in merge_member_ids:
            # 与合并重叠：merge 会改 hits/last_hit_at，用旧活跃时间算出的封存前提
            # 在合并后不成立 → 一律留到下轮重判（§7.6-8 / R6）。
            if fact_should_archive(entry, moment, days=days) or topic_should_archive(
                    entry, moment):
                plan.skipped.append((f"archive:{current}", "overlap_merged"))
            continue
        if layer_of(entry) == "fact" and fact_should_archive(entry, moment, days=days):
            active = _last_activity(dict(entry))
            archives.append(ArchiveOp(
                entry_id=current,
                layer="fact",
                reason="stale_fact",
                age_days=round((moment.timestamp() - active) / 86400.0, 1),
                expect=entry_ref(entry),
            ))
        elif layer_of(entry) == "topic" and topic_should_archive(entry, moment):
            active = _last_activity(dict(entry))
            archives.append(ArchiveOp(
                entry_id=current,
                layer="topic",
                reason="stale_topic",
                age_days=round((moment.timestamp() - active) / 86400.0, 1),
                expect=entry_ref(entry),
            ))
    archives.sort(key=lambda op: (op.layer, op.entry_id))
    plan.archives = archives[:MAX_MERGES_PER_RUN]
    for op in archives[MAX_MERGES_PER_RUN:]:
        plan.skipped.append((f"archive:{op.entry_id}", "overlap_merged"))

    # ④ 候选提示：扫描范围 → 谓词过滤（含 ignored）→ 轮换键排序 → 窗口
    scanned_ids, coverage = scan_scope(list(entries))
    plan.coverage = coverage
    archive_ids = {op.entry_id for op in plan.archives}
    pairs: list[tuple[tuple[int, int, float, str], HintPair]] = []
    by_layer: dict[str, list[dict[str, Any]]] = {layer: [] for layer in LAYERS}
    for entry in usable:
        if entry_id(entry) in scanned_ids:
            by_layer[layer_of(entry)].append(entry)
    for layer in LAYERS:
        bucket = by_layer[layer]
        for index, left in enumerate(bucket):
            for right in bucket[index + 1:]:
                left_id, right_id = entry_id(left), entry_id(right)
                if left_id in merge_member_ids or right_id in merge_member_ids:
                    continue                          # 提示对含 merge 成员 → 下轮重算
                if left_id in archive_ids or right_id in archive_ids:
                    continue                          # 建议合并一条即将封存的条目没有意义
                if not should_hint_pair(left, right, ignored=decisions.ignored):
                    continue
                key = conflict_key(left, right)
                score = keyword_jaccard(keyword_set(left), keyword_set(right))
                hint = HintPair(
                    key=key,
                    a=left_id,
                    b=right_id,
                    layer=layer,
                    score=round(score, 4),
                    a_digest=text_digest(left.get("text", "")),
                    b_digest=text_digest(right.get("text", "")),
                    text_a=truncate_text(left.get("text", ""), STATE_TEXT_CHARS),
                    text_b=truncate_text(right.get("text", ""), STATE_TEXT_CHARS),
                )
                pairs.append(((rotation.sort_rank(key), layer_rank(left), -score, key), hint))
    pairs.sort(key=lambda item: item[0])
    plan.hints = [hint for _order, hint in pairs[:MAX_HINTS_PER_RUN]]

    # ⑤ 轮换账本的**预计值**（不落盘、不作权威，§9.1-10）
    plan.rotation_after = rotation.mark(
        [hint.key for hint in plan.hints], round_no=int(rotation.round) + 1)
    return plan


# ================================================================ 现状校验（§10.2-S2）
def hint_status(
    hint: HintPair,
    entries_by_id: Mapping[str, Mapping[str, Any]],
    *,
    ignored: frozenset[str] | set[str] = frozenset(),
) -> "str | None":
    """候选提示的现状校验：返回原因码或 ``None``（通过）。顺序固定、先命中先返回。

    ① ``id_gone``（a/b 任一不在库中）→ ② ``text_changed``（digest 不等）→
    ③ ``ignored`` → ④ ``rel_changed``（不再是 ``similar`` / 不再是 exact 异态）。

    第 ④ 条对 ``similar`` 对**构造不出来**（要让 rel 变必须改文本，而改文本先被
    ② 命中）；只有「计划期是 exact 异态」的对能造——用 ``set_archived()`` 把封存
    方恢复成活跃即可（文本与双方 digest 都不变，rel 从 exact 异态变同态）。
    """
    left = entries_by_id.get(hint.a)
    right = entries_by_id.get(hint.b)
    if left is None or right is None:
        return "id_gone"
    if (text_digest(left.get("text", "")) != hint.a_digest
            or text_digest(right.get("text", "")) != hint.b_digest):
        return "text_changed"
    if hint.key in ignored:
        return "ignored"
    kind = rel(left, right)
    if kind == "similar":
        return None
    if kind == "exact" and explicit_archived(left) != explicit_archived(right):
        return None
    return "rel_changed"


def hint_from_row(row: Mapping[str, Any]) -> "HintPair | None":
    """``state.suggestions`` 的一行 → ``HintPair``（缺字段/类型不对 → ``None``）。

    只做"把磁盘形态还原成判定入参"，**不复制任何判定逻辑**：判定只有
    ``hint_status`` / ``should_hint_pair`` 一份（§10.2-S2），展示、提交、记账
    三处必须走同一条。
    """
    if not isinstance(row, dict):
        return None
    key = str(row.get("key", "") or "")
    left = str(row.get("a", "") or "")
    right = str(row.get("b", "") or "")
    a_digest = str(row.get("a_digest", "") or "")
    b_digest = str(row.get("b_digest", "") or "")
    if not (key and left and right and a_digest and b_digest):
        return None
    layer = str(row.get("layer", "") or "")
    try:
        score = float(row.get("score", 0) or 0)
    except (TypeError, ValueError):
        score = 0.0
    return HintPair(
        key=key,
        a=left,
        b=right,
        layer=layer if layer in LAYERS else "fact",
        score=score,
        a_digest=a_digest,
        b_digest=b_digest,
        text_a=str(row.get("text_a", "") or ""),
        text_b=str(row.get("text_b", "") or ""),
    )


def hint_current(
    hint: HintPair,
    entries_by_id: Mapping[str, Mapping[str, Any]],
    *,
    ignored: frozenset[str] | set[str] = frozenset(),
) -> "str | None":
    """候选提示在**当前盘面**上的有效性（``None`` = 有效），原因码优先返回。

    = §10.2-S2 的四条（``hint_status``）+ §7.4 的资格（``should_hint_pair``：
    同层、层 ∈ {fact, topic, lesson}、manual 数 ≤1、归档方向、``ignored``）。
    展示（UI）、提交（state 的 ``suggestions``）、记账（轮换账本）三处共用它：
    口径一旦分叉就会出现"记了轮次但用户没看到"或"看到了但没记轮次"。
    """
    why = hint_status(hint, entries_by_id, ignored=ignored)
    if why is not None:
        return why
    left = entries_by_id[hint.a]
    right = entries_by_id[hint.b]
    if not should_hint_pair(left, right, ignored=ignored):
        return "ineligible"          # §7.4 资格（可造：归档方向/manual 数变了）
    return None


# ================================================================ 裁决 GC（§7.5.3）
def gc_decisions(
    rows: Sequence[Decision],
    entries_by_id: "Mapping[str, Mapping[str, Any]] | None",
) -> tuple[list[Decision], GcStats]:
    """保守 GC：**只删能证明失效的**，再按容量淘汰最旧（两档在同一个函数里）。

    - 档 A（可证明失效）：``a``/``b`` 任一不在全量 entries 里（``id_gone``），或
      盘上 ``text_digest`` 与裁决里存的值不等（``text_changed``）。**唯一的删除
      依据**。``entries_by_id is None``（读取不可信）⟹ **整档跳过**，只走档 D。
    - 档 B（无法验证 → 保留）：两个 id 都在、两个 digest 都对得上 → 保留，**不管**
      这一对是否落在本轮扫描范围内、是否仍满足 ``content_conflict``、是否被封存。
    - 档 D（仍超限 → 淘汰 ``at`` 最早的那条；同 ``at`` 按 ``key`` 字典序）：
      唯一可能删掉"仍有效"裁决的通道，容量硬上限照守。

    签名只收 ``(rows, entries_by_id)``：**拿不到** ``now`` / ``scan_scope`` /
    ``dismissed`` / ``ignored``，所以写不出"看起来没用了"的误删逻辑。
    """
    kept = list(rows)
    tier_a_deleted = 0
    skipped_reason: "str | None" = None
    if len(kept) <= MAX_DECISIONS:
        return kept, GcStats()
    if entries_by_id is None:
        skipped_reason = "untrusted_read"
    else:
        survivors: list[Decision] = []
        for row in kept:
            left = entries_by_id.get(row.a)
            right = entries_by_id.get(row.b)
            if left is None or right is None:
                tier_a_deleted += 1
                continue
            if (text_digest(left.get("text", "")) != row.a_digest
                    or text_digest(right.get("text", "")) != row.b_digest):
                tier_a_deleted += 1
                continue
            survivors.append(row)
        kept = survivors
    tier_d_deleted = 0
    if len(kept) > MAX_DECISIONS:
        ordered = sorted(kept, key=lambda row: (str(row.at), str(row.key)))
        drop = len(kept) - MAX_DECISIONS
        kept = ordered[drop:]
        tier_d_deleted = drop
    return kept, GcStats(
        tier_a_deleted=tier_a_deleted,
        tier_a_skipped_reason=skipped_reason,
        tier_d_deleted=tier_d_deleted,
    )


# ================================================================ 事务纯步骤（§9.1/§9.2）
def verify_hint_binding(
    op: "MergeOp | ArchiveOp",
    entries_by_id: Mapping[str, Mapping[str, Any]],
) -> "str | None":
    """展示期内容绑定：盘上这两行**还是不是用户看到的那两行**（§7.4 末条）。

    两段都调它。它比的是 ``text_digest``（内容身份），不是 §9.2 禁止的"字段
    指纹"——后者禁的是拿 ``hits`` / ``updated_at`` 这类会被前序动作合法改写的
    字段当 skip 理由；文本从没有人合法改写过，所以这里在第一段、第二段给出的
    结论必然一致（第二段重查一遍是"展示期前提"这一条自己的完整性，不是指纹）。
    """
    if not isinstance(op, MergeOp) or not op.hint_digests:
        return None
    for entry_id_, digest in op.hint_digests:
        current = entries_by_id.get(entry_id_)
        if current is None:
            return "stale_id"
        if text_digest(current.get("text", "")) != digest:
            return "text_changed"
    return None


def verify_external(
    op: "MergeOp | ArchiveOp",
    entries_by_id: Mapping[str, Mapping[str, Any]],
    *,
    decisions: Decisions = Decisions(),
) -> "str | None":
    """第一段：对**锁内原始盘面**验外部变化与裁决态（全部动作先跑完）。

    ① 指纹：id 存在、``text_digest``、``layer``、``source``、显式 ``archived``、
    ``hits``、``updated_at``；``ArchiveOp`` 另加 ``last_activity``。
    ② 展示期内容绑定（``MergeOp.hint_digests``，UI 构造的合并才有）。
    ③ 用户裁决：``origin="user_confirmed"`` 的 ``MergeOp`` 的 ``pair_key ∈ ignored``。
    """
    refs = op.expect if isinstance(op, MergeOp) else (op.expect,)
    for ref in refs:
        current = entries_by_id.get(ref.id)
        if current is None:
            return "stale_id"
        if (text_digest(current.get("text", "")) != ref.text_digest
                or layer_of(current) != ref.layer
                or ("manual" if is_manual(current) else "auto") != ref.source
                or explicit_archived(current) != ref.archived
                or hits_of(current) != ref.hits
                or str(current.get("updated_at", "") or "") != ref.updated_at):
            return "fingerprint"
        if isinstance(op, ArchiveOp):
            if _last_activity(dict(current)) != ref.last_activity:
                return "activity_changed"
    why = verify_hint_binding(op, entries_by_id)
    if why is not None:
        return why
    if isinstance(op, MergeOp) and op.origin == "user_confirmed":
        if op.pair_key in decisions.ignored:
            return "ignored"
    return None


def verify_origin_relation(
    op: "MergeOp",
    members: Sequence[Mapping[str, Any]],
) -> "str | None":
    """``origin`` 声明的文本关系在**当前盘面**上还成不成立（§7.4 / §7.6-2）。

    ``"exact"``（自动合并，只可能来自 ``build_plan`` 的精确重复桶）：全组必须同一
    ``text_key``、同一归档态——桶按 ``(layer, text_key)`` 划分，且
    ``has_both_archive_states`` 的组根本不进计划。声明与实际不符只可能是手构造
    的动作或过期计划。

    ``"user_confirmed"``（用户点「合并」，由 UI 构造）：必须仍是**一对**，且仍满足
    ``should_hint_pair``。UI 的预检查在锁外（``hint_current``），从"页面上看到的
    候选"到"动作进锁"之间 ``keywords`` / 归档态 / ``source`` 都可能被改——文本
    digest 一个字节没变也会让 ``rel`` 掉出 ``similar``。不在这里重核资格，就是
    "拿一条已经不该提示的候选去删内容"。
    """
    if op.origin == "exact":
        if len({text_key(member.get("text", "")) for member in members}) != 1:
            return "ineligible"      # 不是精确重复组
        if has_both_archive_states(members):
            return "ineligible"      # 自动合并只处理同归档态（M2/M6/M7）
        return None
    if op.origin != "user_confirmed":
        return "ineligible"          # origin 只有这两个合法值
    if len(members) != 2:
        return "ineligible"          # 用户确认的合并只能来自一条候选（一对）
    if not should_hint_pair(members[0], members[1]):
        return "ineligible"          # §7.4 资格：相似 / exact 异态 / manual / 归档方向
    return None


def verify_semantic(
    op: "MergeOp | ArchiveOp",
    entries_by_id: Mapping[str, Mapping[str, Any]],
) -> "str | None":
    """第二段：对**工作副本**（前序动作已应用）验语义前提。

    **永不比较字段指纹**——前序动作对 ``hits`` / ``updated_at`` / ``last_hit_at``
    / ``keywords`` / ``merged_from`` 的合法改写不是 skip 理由。

    ``MergeOp`` 在这里验**完整合并资格**（不只 manual 红线）：成员 ID 唯一（同一
    id 既当 winner 又当 loser 等于自删）、成员是否还齐、manual 数/方向、**成员同
    层**、**user 层永不合并**（表二 M23）、层组的自动合并限制（M12/M16）、
    **origin 对应的文本关系**（``verify_origin_relation``：exact = 同文本同归档
    态，user_confirmed = 仍是一条合格候选），以及 **winner 合法性**
    （``pick_winner`` 是唯一裁决源，§7.6-3）。存储层不能假设计划来自
    ``build_plan``：``user_confirmed`` 的合并由 UI 构造（§9.2 明写这是唯一可能带
    过期前提进锁内的动作）。
    """
    if isinstance(op, MergeOp):
        member_ids = (op.winner, *op.losers)
        if len(set(member_ids)) != len(member_ids):
            # 成员 ID 重复（`winner` 也出现在 `losers` 里）：这不是"多条合成一条"，
            # 落下去等于把 winner 自己删掉。`build_plan` 的桶是划分，天然互斥。
            return "bad_winner"
        members = [entries_by_id[entry_id_] for entry_id_ in member_ids
                   if entry_id_ in entries_by_id]
        if len(members) != len(member_ids):
            return "overlap_merged"
        why = verify_hint_binding(op, entries_by_id)
        if why is not None:
            return why
        if manual_count(members) >= 2:
            return "manual"
        if manual_count(members) == 1:
            # 红线：manual 永不当 loser（唯一不变式）。用户在四层分组里自己删一条
            # 之后，下一次 run 自然按 M5 处理。
            manual_member = next(entry for entry in members if is_manual(entry))
            if entry_id(manual_member) != op.winner:
                return "manual"
        if has_both_archive_states(members):
            sealed = sealed_member(members)
            if sealed is not None and is_manual(sealed):
                return "manual"
        layers = {layer_of(entry) for entry in members}
        if len(layers) != 1:
            return "lesson"          # 跨层永不合并（M24）
        layer = layers.pop()
        if layer == "user":
            return "lesson"          # Q7/M23：user 层永不合并
        if op.origin == "exact" and layer not in ("fact", "topic"):
            return "lesson"          # 自动合并只允许 fact/topic（M12/M16）
        why = verify_origin_relation(op, members)
        if why is not None:
            return why
        if pick_winner(members) != op.winner:
            return "bad_winner"      # winner 不是表二给出的一方（M2/M4/M13/M15）
        return None
    current = entries_by_id.get(op.entry_id)
    if current is None:
        # 只可能被前序动作删掉（同一事务里的合并 winner 吸收了它）
        return "overlap_merged"
    if layer_of(current) not in ("fact", "topic"):
        return "lesson"
    if is_manual(current):
        return "manual"
    if explicit_archived(current):
        return "fingerprint"
    return None


def apply_merge(
    entries: list[dict[str, Any]],
    op: MergeOp,
    *,
    now: datetime,
) -> "dict[str, Any] | None":
    """在内存副本上应用一次合并（§8.1 的字段规则），返回 winner 条目。

    绝不生成新文本：``id`` / ``text`` / ``created_at`` / ``layer`` / ``source`` /
    ``archived`` 族一律取 winner 的；``updated_at`` / ``hits`` / ``last_hit_at`` /
    ``keywords`` / ``merged_from`` 按锁内读到的**盘上值**重算。
    """
    index = {entry_id(entry): entry for entry in entries}
    winner = index.get(op.winner)
    if winner is None:
        return None
    losers = [index[loser] for loser in op.losers if loser in index]
    if len(losers) != len(op.losers):
        return None
    winner["updated_at"] = _max_iso(
        [winner.get("updated_at")] + [item.get("updated_at") for item in losers])
    winner["hits"] = hits_of(winner) + sum(hits_of(item) for item in losers)
    if not is_manual(winner):
        moments = [str(item.get("last_hit_at") or "") for item in (winner, *losers)]
        moments = [value for value in moments if value]
        if moments:
            winner["last_hit_at"] = _max_iso(moments)
    keywords: list[str] = []
    for item in (winner, *losers):
        for keyword in _entry_keywords(item):
            if keyword not in keywords:
                keywords.append(keyword)
    winner["keywords"] = keywords[:48]
    inherited: list[str] = list(op.losers)
    inherited.extend(merged_from_of(winner))
    for item in losers:
        inherited.extend(merged_from_of(item))
    deduped: list[str] = []
    for item in inherited:
        if item and item not in deduped:
            deduped.append(item)
    if deduped:
        winner["merged_from"] = deduped[:MERGED_FROM_CAP]
    for loser in losers:
        entries.remove(loser)
    return winner


def apply_archive(
    entries: list[dict[str, Any]],
    op: ArchiveOp,
    *,
    now: datetime,
) -> "dict[str, Any] | None":
    """在内存副本上封存/归档一条；返回被改的条目。"""
    target = next((entry for entry in entries if entry_id(entry) == op.entry_id), None)
    if target is None:
        return None
    target["archived"] = True
    if op.layer == "fact":
        # fact 多写两个说明字段（UI 一致展示；老读者忽略未知字段、round-trip 保留）
        target["archived_at"] = _now(now).isoformat()
        target["archived_reason"] = op.reason
    return target


def _max_iso(values: Iterable[Any]) -> str:
    """取 ISO 时间字符串里最新的那个（解析失败的忽略）。"""
    best = ""
    best_epoch = -1.0
    for value in values:
        text = str(value or "")
        if not text:
            continue
        epoch = _iso_epoch(text)
        if epoch > best_epoch:
            best, best_epoch = text, epoch
    return best


def remaining_for(plan_value: int, dropped: Iterable[str]) -> "int | None":
    """剩余计数的唯一规则（§10.2）：有瞬时原因被丢弃 → ``None``（未知）。

    签名只收 ``(plan_value, dropped)``——不接受 ``plan``、不接受 ``suggestions``，
    签名本身就是防线（不许把"提示的空集"混成"还剩多少动作"）。
    """
    if any(reason in TRANSIENT_REASONS for reason in dropped):
        return None
    return int(plan_value)


# ================================================================ 旁路文件格式
def parse_rotation(raw: Any) -> "HintRotation | None":
    """``dream-hints.json`` 的内容 → ``HintRotation``；内容不合法 → ``None``。

    ``None`` 是「读到字节但内容不合法」（调用方按"缺失/损坏"当空账本提交）；
    **读抛 ``OSError`` 不走这里**——那是"放弃提交、字节不动"的另一条路（§9.1-10）。
    """
    if not isinstance(raw, dict):
        return None
    round_value = raw.get("round", 0)
    shown = raw.get("shown", {})
    if isinstance(round_value, bool) or not isinstance(round_value, int):
        return None
    if not isinstance(shown, dict):
        return None
    cleaned: dict[str, int] = {}
    for key, value in shown.items():
        if isinstance(value, bool) or not isinstance(value, int):
            return None
        cleaned[str(key)] = int(value)
    return HintRotation(round=max(0, int(round_value)), shown=cleaned)


def rotation_payload(rotation: HintRotation) -> dict[str, Any]:
    return {"version": 1, "round": int(rotation.round),
            "shown": {str(key): int(value) for key, value in rotation.shown.items()}}


def parse_decision_rows(raw: Any) -> list[Decision]:
    """``dream-decisions.json`` 的内容 → 裁决行列表（不合法行丢弃）。"""
    if not isinstance(raw, dict):
        return []
    rows: list[Decision] = []
    for kind in ("dismissed", "ignored"):
        items = raw.get(kind)
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, dict):
                continue
            key = str(item.get("key", "") or "")
            if not key:
                continue
            rows.append(Decision(
                kind=kind,
                key=key,
                a=str(item.get("a", "") or ""),
                b=str(item.get("b", "") or ""),
                a_digest=str(item.get("a_digest", "") or ""),
                b_digest=str(item.get("b_digest", "") or ""),
                at=str(item.get("at", "") or ""),
            ))
    return rows


def decisions_payload(rows: Sequence[Decision]) -> dict[str, Any]:
    payload: dict[str, Any] = {"version": 1, "dismissed": [], "ignored": []}
    for row in rows:
        payload.setdefault(row.kind, []).append({
            "key": row.key,
            "a": row.a,
            "b": row.b,
            "a_digest": row.a_digest,
            "b_digest": row.b_digest,
            "at": row.at,
        })
    return payload


def decisions_of(rows: Sequence[Decision]) -> Decisions:
    """裁决行 → 谓词用的两份集合（``dismissed`` / ``ignored``）。"""
    dismissed = frozenset(row.key for row in rows if row.kind == "dismissed")
    ignored = frozenset(row.key for row in rows if row.kind == "ignored")
    return Decisions(dismissed=dismissed, ignored=ignored)


def decision_row(
    kind: str,
    key: str,
    *,
    pair: Mapping[str, Any],
    now: datetime,
) -> Decision:
    """构造一条裁决行；``pair`` 必须带 ``a`` / ``b`` / ``a_digest`` / ``b_digest``。

    **禁止在锁内重新推导**：UI 手里的那两条就是用户看到的那两条，锁内若已变化，
    推出来的 digest 会与 ``key`` 不自洽，GC 下一轮会把它判成 ``text_changed`` 删掉。
    """
    return Decision(
        kind=str(kind),
        key=str(key),
        a=str(pair.get("a", "")),
        b=str(pair.get("b", "")),
        a_digest=str(pair.get("a_digest", "")),
        b_digest=str(pair.get("b_digest", "")),
        at=_now(now).isoformat(),
    )


def hint_state_row(hint: HintPair) -> dict[str, Any]:
    """候选提示 → ``state.suggestions`` 的一行（§7.4 的字段集）。"""
    return {
        "key": hint.key,
        "a": hint.a,
        "b": hint.b,
        "layer": hint.layer,
        "score": hint.score,
        "a_digest": hint.a_digest,
        "b_digest": hint.b_digest,
        "text_a": truncate_text(hint.text_a, STATE_TEXT_CHARS),
        "text_b": truncate_text(hint.text_b, STATE_TEXT_CHARS),
    }


def audit_event_line(event: Mapping[str, Any]) -> str:
    """审计事件 → 一行 JSONL（``ensure_ascii=False``：中文文本按原样存）。"""
    return json.dumps(dict(event), ensure_ascii=False, sort_keys=True)


def parse_state(raw: Any) -> DreamState:
    """``dream-state.json`` → 内存形态（缺字段全部走缺省，不抛）。"""
    if not isinstance(raw, dict):
        return DreamState()
    suggestions = raw.get("suggestions")
    rows: tuple[dict[str, Any], ...] = ()
    if isinstance(suggestions, list):
        rows = tuple(item for item in suggestions if isinstance(item, dict))
    remaining = raw.get("remaining_merges", 0)
    if remaining is not None:
        try:
            remaining = int(remaining)
        except (TypeError, ValueError):
            remaining = None
    return DreamState(
        last_run_at=_parse_iso(raw.get("last_run_at")),
        last_scan_at=_parse_iso(raw.get("last_scan_at")),
        failures=int(raw.get("failures", 0) or 0),
        remaining_merges=remaining,
        suggestions=rows,
        last_failure_at=_parse_iso(raw.get("last_failure_at")),
        raw=raw,
    )


def _parse_iso(value: Any) -> "datetime | None":
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None


# ================================================================ 触发（§6 / §20.3）
def should_run(
    snapshot: DreamSnapshot,
    state: DreamState,
    config: Any,
    *,
    now: datetime,
    force: bool = False,
) -> tuple[bool, str]:
    """(是否整理, 原因码)。原因码只进审计/日志，不做 UI 文案。

    顺序本身是规格：在飞检查在 ``force`` **之前**（手动也不能绕），时钟检查在
    ``force`` **之后**（唤醒后立刻点「立即整理」不该被 ``wake`` 挡）。
    """
    if not force and not bool(config.get("chat_memory_dream_enabled", False)):
        return False, "disabled"
    if not bool(config.get("chat_memory_enabled", True)):
        return False, "memory_off"
    if not _chat_module_active():
        return False, "module_off"
    if snapshot.inflight_chat:
        return False, "inflight_chat"
    if snapshot.inflight_extract:
        return False, "inflight_extract"
    if force:
        return True, "ok"
    if snapshot.tick_gap_mono < 0:
        return False, "clock"
    if snapshot.tick_gap_wall - snapshot.tick_gap_mono > WAKE_GAP_SECONDS:
        return False, "wake"
    idle_seconds = _config_hours(config, "chat_memory_dream_idle_hours", 3.0) * 3600.0
    if snapshot.effective_idle_seconds < idle_seconds:
        return False, "idle"
    cooldown = _config_hours(config, "chat_memory_dream_min_interval_hours", 24.0) * 3600.0
    if state.last_run_at is not None:
        elapsed = (_now(now) - _now(state.last_run_at)).total_seconds()
        if elapsed < cooldown:
            return False, "cooldown"
    if state.failures >= 3:
        # 连续失败 ≥3 次：间隔拉到 7 天（只记日志，不弹窗）。参照点取"最后一次
        # 成功扫描"与"最后一次失败"里更新的那个——只失败过、从没成功过的库，
        # 参照点就只有 last_failure_at（否则这条退避永远等不到 last_scan_at）。
        moment = _now(now)
        reference = state.last_scan_at
        if state.last_failure_at is not None and (
                reference is None or state.last_failure_at > reference):
            reference = state.last_failure_at
        if reference is not None:
            elapsed = (moment - _now(reference)).total_seconds()
            if elapsed < 7 * 86400.0:
                return False, "backoff"
    return True, "ok"


def _config_hours(config: Any, key: str, fallback: float) -> float:
    try:
        value = float(config.get(key, fallback))
    except (TypeError, ValueError):
        return fallback
    return value if value > 0 else fallback


def _chat_module_active() -> bool:
    """``feature_activation.is_active("chat")``（导入失败按激活处理，旧行为不变）。"""
    try:
        from .. import feature_activation as _fa
    except Exception:  # noqa: BLE001 - 门控不可用时不能把功能整体关掉
        return True
    try:
        return bool(_fa.is_active("chat"))
    except Exception:  # noqa: BLE001
        return True


#: 进程级单飞槽（§6.3「同一时刻 ≤1 个 dream run」）。**必须是进程级而不是
#: 调度器实例字段**：调度器、设置进程里的对话框、命令行入口各自持有
#: ``ChatMemory``，实例字段挡不住"后台正在跑 + 用户又点了执行"——那会两次事务
#: 并发读改写同一份记忆（锁能串行写入，但后一次的快照/撤销前提已经过期）。
_RUN_GUARD = threading.Lock()
_RUN_ACTIVE = False


def begin_run() -> bool:
    """占用进程级单飞槽；返回是否拿到（``False`` = 已有 run 在跑，本次不排队）。"""
    global _RUN_ACTIVE
    with _RUN_GUARD:
        if _RUN_ACTIVE:
            return False
        _RUN_ACTIVE = True
        return True


def end_run() -> None:
    global _RUN_ACTIVE
    with _RUN_GUARD:
        _RUN_ACTIVE = False


def run_in_progress() -> bool:
    with _RUN_GUARD:
        return _RUN_ACTIVE


class DreamScheduler:
    """进程级单飞 daemon 线程 + ``Condition.wait(TICK_SECONDS)``（§6.4）。

    **零 Qt 依赖**：不引入 QTimer（``memory_dream`` 与 ``memory_recall`` 同一条
    纪律，测试不起 Qt 事件循环）。这一个线程就是 §15.4 里如实计入的**新增常驻
    线程 1 个**——调度循环必须有人跑，没有既有载体可复用。
    """

    def __init__(
        self,
        *,
        config: Any,
        memory_path_of: Callable[[], "Path | None"],
        run_once: Callable[..., Any],
        any_inflight: "Callable[[], bool] | None" = None,
        is_extracting: "Callable[[str], bool] | None" = None,
        idle_seconds: "Callable[[], float] | None" = None,
        monotonic: Callable[[], float] = time.monotonic,
        wall: Callable[[], float] = time.time,
        tick_seconds: float = TICK_SECONDS,
    ) -> None:
        self._config = config
        self._memory_path_of = memory_path_of
        self._run_once = run_once
        self._any_inflight = any_inflight or (lambda: False)
        self._is_extracting = is_extracting or (lambda _path: False)
        self._idle_seconds = idle_seconds or _system_idle_seconds
        self._monotonic = monotonic
        self._wall = wall
        self._tick_seconds = float(tick_seconds)
        self._cond = threading.Condition()
        self._thread: "threading.Thread | None" = None
        self._stop = False
        self.last_reason = ""
        self._window_start = self._monotonic()
        self._last_tick_mono = self._monotonic()
        self._last_tick_wall = self._wall()

    # ------------------------------------------------------------ 生命周期
    def start(self) -> bool:
        with self._cond:
            if self._thread is not None and self._thread.is_alive():
                return False
            self._stop = False
            self._window_start = self._monotonic()
            self._last_tick_mono = self._monotonic()
            self._last_tick_wall = self._wall()
            self._thread = threading.Thread(
                target=self._loop, daemon=True, name="chat-memory-dream")
            self._thread.start()
            return True

    def stop(self, timeout: float = 2.0) -> bool:
        """等待上限（不是「写必完成」的承诺，§6.4）。返回线程是否已退出。"""
        with self._cond:
            self._stop = True
            self._cond.notify_all()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(max(0.0, float(timeout)))
        return not (thread is not None and thread.is_alive())

    @property
    def running(self) -> bool:
        """本进程是否有 dream run 在跑（进程级单飞槽的视图）。"""
        return run_in_progress()

    def request_run(self) -> bool:
        """叫醒调度循环立刻跑一轮（手动入口用；是否真跑仍由 ``should_run`` 判）。"""
        with self._cond:
            self._cond.notify_all()
            return True

    # ------------------------------------------------------------ 内部
    def _loop(self) -> None:
        while True:
            with self._cond:
                if self._stop:
                    return
                self._cond.wait(self._tick_seconds)
                if self._stop:
                    return
            try:
                self.tick()
            except Exception:  # noqa: BLE001 - 线程异常绝不穿出（C15）
                log.exception("记忆整理调度 tick 失败（已静默）")

    def snapshot(self) -> DreamSnapshot:
        """取一次「现在这一刻」的信号（含观察窗夹紧，§6.1-2）。"""
        system_idle = float(self._idle_seconds() or 0.0)
        now_mono = self._monotonic()
        window = max(0.0, now_mono - self._window_start)
        return DreamSnapshot(
            system_idle_seconds=system_idle,
            effective_idle_seconds=min(system_idle, window),
            inflight_chat=bool(self._any_inflight()),
            inflight_extract=bool(self._is_extracting(str(self._memory_path_of() or ""))),
            tick_gap_wall=self._wall() - self._last_tick_wall,
            tick_gap_mono=now_mono - self._last_tick_mono,
            now_monotonic=now_mono,
        )

    def tick(self) -> str:
        """跑一次判定；返回原因码（只进日志/审计）。"""
        snapshot = self.snapshot()
        if snapshot.tick_gap_mono < 0 or (
                snapshot.tick_gap_wall - snapshot.tick_gap_mono > WAKE_GAP_SECONDS):
            # 单调回退或刚从挂起重观察：重置观察窗并跳过本 tick
            self._window_start = snapshot.now_monotonic
            self._last_tick_mono = snapshot.now_monotonic
            self._last_tick_wall = self._wall()
            reason = "clock" if snapshot.tick_gap_mono < 0 else "wake"
            self.last_reason = reason
            return reason
        self._last_tick_mono = snapshot.now_monotonic
        self._last_tick_wall = self._wall()
        now = datetime.now().astimezone()
        state = self._load_state()
        should, reason = should_run(snapshot, state, self._config, now=now)
        self.last_reason = reason
        if not should:
            return reason
        path = self._memory_path_of()
        if path is None:
            return "no_path"
        if not begin_run():
            # 进程级单飞：同一时刻 ≤1 个 dream run，后到的 tick 直接返回、不排队
            return "inflight_dream"
        try:
            result = self._run_once(path=path, now=now, trigger="idle")
        finally:
            end_run()
        # tick 的结果就是本轮 run 的结果（不再一律回 "ok"）：调度日志与
        # ``last_reason`` 必须说真话，否则"失败"在外部完全不可见。
        reason = str(getattr(result, "reason", "") or "ok")
        self.last_reason = reason
        return reason

    def _load_state(self) -> DreamState:
        path = self._memory_path_of()
        if path is None:
            return DreamState()
        state_path = Path(path).parent / DREAM_DIRNAME / STATE_NAME
        try:
            raw = json.loads(state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return DreamState()
        return parse_state(raw)


def _system_idle_seconds() -> float:
    """系统键鼠空闲秒数（非 Windows 恒 0 → 自动触发永不发生，只剩手动入口）。"""
    try:
        from ..vision import get_system_idle_seconds
    except Exception:  # noqa: BLE001 - 拿不到就当作"不空闲"
        return 0.0
    try:
        return float(get_system_idle_seconds() or 0.0)
    except Exception:  # noqa: BLE001
        return 0.0


def new_run_id() -> str:
    return uuid.uuid4().hex[:16]


def manual_gate(
    config: Any,
    *,
    now: datetime,
    inflight_chat: bool = False,
    inflight_extract: bool = False,
) -> tuple[bool, str]:
    """手动入口的门控判定（§6.5 矩阵）：``force=True`` 只跳过 disabled/时钟/空闲/冷却。

    ``chat_memory_enabled`` / ``is_active("chat")`` / 两个在飞信号**一律不能跳**
    ——记忆都不注入了整理没有意义，正在回复/提炼时也不碰。
    """
    snapshot = DreamSnapshot(
        system_idle_seconds=0.0,
        effective_idle_seconds=0.0,
        inflight_chat=bool(inflight_chat),
        inflight_extract=bool(inflight_extract),
        tick_gap_wall=0.0,
        tick_gap_mono=0.0,
        now_monotonic=0.0,
    )
    return should_run(snapshot, DreamState(), config, now=now, force=True)


def preview(memory: Any, *, config: Any, now: datetime) -> DreamPlan:
    """手动「立即整理…」的 dry-run：**只算计划，一个字节都不写**（§13.3/E4）。

    读一次原始 entries + 裁决集合 + 轮换账本，全部交给纯函数 ``build_plan``。
    """
    raw = memory.load_raw()
    return build_plan(
        list(raw or []), now=now, config=config,
        decisions=memory.load_decisions(), rotation=memory.load_rotation())


def _count_failure(memory: Any, result: DreamResult, *, now: datetime) -> DreamResult:
    """把失败计入 ``state.failures``（§10.3 的"失败进 state.failures"）。

    这是连续失败退避（§10.2 末条）**唯一的数据源**：不记就等于退避分支永远
    不可达（``failures`` 恒 0）。计数失败不影响本次结果。
    """
    if result.ok or result.reason not in FAILURE_REASONS:
        return result
    try:
        memory.record_dream_failure(
            result.reason, now=now, run_id=result.run_id)
    except Exception:  # noqa: BLE001 - 计数是旁路，绝不让整理路径因此失败
        log.exception("记忆整理失败计数写入失败（结果照常）")
    return result


def apply_manual(
    memory: Any,
    plan: DreamPlan,
    *,
    now: datetime,
    run_id: str = "",
) -> DreamResult:
    """手动「执行」：走同一条事务（同一把锁、同一份两段校验、同一份审计）。

    空计划（只有候选）仍要落 state 与轮换账本，所以走 ``touch_dream_state``。
    与自动 run 共用**进程级单飞槽**：后台正在跑时手动直接返回
    ``inflight_dream``，不排队、不叠加（§6.3）。
    """
    run_id = str(run_id or new_run_id())
    if not begin_run():
        return DreamResult(ok=False, reason="inflight_dream", run_id=run_id,
                           plan_id=plan.plan_id())
    try:
        if plan.is_empty():
            reason = memory.touch_dream_state(plan, now=now, run_id=run_id)
            return _count_failure(memory, DreamResult(
                ok=False, reason=reason, remaining_merges=int(plan.remaining_merges),
                run_id=run_id, plan_id=plan.plan_id(),
                suggestions=[hint_state_row(hint) for hint in plan.hints],
            ), now=now)
        return _count_failure(memory, memory.apply_dream(
            plan, run_id=run_id, now=now, trigger="manual"), now=now)
    finally:
        end_run()


def run_once(
    memory: Any,
    *,
    config: Any,
    now: datetime,
    trigger: str = "idle",
    run_id: str = "",
) -> DreamResult:
    """一次完整整理（算计划在锁外，写只有最后一下——§11.5）。

    顺序（§20.2）：``load_raw()`` 纯读 → 存在性探针（``cleared``）→
    ``load_decisions()`` → ``load_rotation()`` → ``build_plan(...)``（纯函数）→
    空计划走 ``touch_dream_state`` / 非空走 ``apply_dream``。
    """
    run_id = str(run_id or new_run_id())
    raw = memory.load_raw()
    if raw is None:
        return _count_failure(
            memory, DreamResult(ok=False, reason="read_failed", run_id=run_id), now=now)
    try:
        exists = memory.path.is_file()
    except OSError:
        exists = False
    if not exists:
        return DreamResult(ok=False, reason="cleared", run_id=run_id)
    decisions = memory.load_decisions()
    rotation = memory.load_rotation()
    plan = build_plan(
        list(raw), now=now, config=config, decisions=decisions, rotation=rotation)
    if plan.is_empty():
        reason = memory.touch_dream_state(plan, now=now, run_id=run_id)
        return _count_failure(memory, DreamResult(
            ok=False, reason=reason, before=len(raw), after=len(raw),
            remaining_merges=int(plan.remaining_merges), run_id=run_id,
            plan_id=plan.plan_id(),
            suggestions=[hint_state_row(hint) for hint in plan.hints],
        ), now=now)
    return _count_failure(memory, memory.apply_dream(
        plan, run_id=run_id, now=now, trigger=trigger), now=now)


__all__ = [
    "ArchiveOp", "CONFLICT_HINT", "DISPLAY_CONFLICT_TOP", "Decision", "Decisions",
    "DreamPlan", "DreamResult", "DreamScheduler", "DreamSnapshot", "DreamState",
    "EntryRef", "FACT_ARCHIVE_DAYS_DEFAULT", "FAILURE_REASONS", "GcStats",
    "HintPair", "HintRotation",
    "INJECT_HINT_SELECTED_MAX", "MAX_DECISIONS", "MAX_HINTS_PER_RUN",
    "MAX_HINT_HISTORY", "MAX_MERGES_PER_RUN", "MERGED_FROM_CAP",
    "PAIRWISE_SCAN_PER_LAYER", "PERMANENT_REASONS", "SIMILAR_HINT_RATIO",
    "TRANSIENT_REASONS", "apply_archive", "apply_merge", "audit_event_line",
    "begin_run", "build_plan", "decision_row", "decisions_of", "decisions_payload",
    "end_run", "entry_ref", "explicit_archived", "fact_should_archive",
    "fact_archive_days",
    "gc_decisions", "hint_current", "hint_from_row", "hint_state_row",
    "hint_status", "is_manual", "keyword_set",
    "manual_gate", "new_run_id", "parse_decision_rows", "parse_rotation",
    "parse_state", "preview",
    "pick_winner", "rel", "remaining_for", "rotation_payload", "run_in_progress",
    "should_hint_pair", "should_run", "topic_should_archive", "truncate_text",
    "verify_external", "verify_hint_binding", "verify_origin_relation",
    "verify_semantic",
]
