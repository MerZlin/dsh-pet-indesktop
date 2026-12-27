# -*- coding: utf-8 -*-
"""记忆的热/温/冷三层合同、四因子召回与淘汰档位。

纯函数层：零 Qt、零第三方依赖、零磁盘 I/O。条目仍是 ``pet/chat/memory.py`` 落盘
的那一份 dict，本模块只回答「这条属于哪一层」「一次召回按什么排」「超限时先挤谁」。

三层（``tier_of``，与 ``memory_recall.heat_tier`` **同一实现**，不是第二套口径）：

- **热** ``hot``：恒定注入。两处真实落点——``user`` 层进对话的 user 快照
  （``render_hot_block``），手钉 ``lesson`` 进 agent planner 的静态手册
  （``memory_recall.static_lessons``）。
- **温** ``warm``：按需命中。``fact``/``topic``/自动 ``lesson`` 走 BM25 × 权重
  top-3，近期日/周/月纪要（``memory_digest``）与它们在同一个温层里一起被看见。
- **冷** ``cold``：已归档（``user_forget`` / dream 封存 / topic 超期）或未决冲突的
  落败方。**任何注入段都看不到它**，数据与正文一个字没改，``lookup`` 仍能按 id 或
  查询把它取回来，``ChatMemory.set_archived(id, False)`` 能原样恢复。

注入预算是**三段各自的硬上限相加**，写死成常量并由用例实测（``tests/
test_memory_tiers.py`` 构造 10 条与 1000 条两套库断言等长）：

====================  ==========  ==================================================
段                    上限（字符）  来源
====================  ==========  ==================================================
热层恒定段            600         ``HOT_CHAR_LIMIT``（= 既有 ``USER_CHAR_LIMIT``）
近期纪要段            300         ``memory_digest.WARM_DIGEST_CHAR_LIMIT``
温层命中段            600         ``WARM_CHAR_LIMIT``（= 既有 ``RECALL_CHAR_LIMIT``）
-------------------   ----------  --------------------------------------------------
一次对话的注入总量     1500        ``INJECT_TOTAL_CHAR_LIMIT``
====================  ==========  ==================================================

**预算不随对话/历史变长**：三段的选取都按权重/时间排序后**截断**，不是「有多少
塞多少」；库涨到 1000 条时注入段长度与 10 条时逐字符相同（用例实测）。

四因子召回分（``warm_factors``）

    score = 相关性 × 重要性 × 时间衰减 × 有效命中 × 未决冲突折扣

- 相关性 ``relevance``：BM25 长度归一的命中 idf 和（与 ``score_entry`` 同源）；
- 重要性 ``importance``：来源权威 × 稳定性（``SOURCE_AUTHORITY_*`` × ``STABILITY_*``）；
- 时间衰减 ``decay``：分层半衰期艾宾浩斯（user 180 / lesson 120 / fact 30 / topic 14 天）；
- 有效命中 ``effective_hits``：``min(6, 1 + log1p(hits))``，边际递减；
- 折扣 ``conflict``：未决冲突的**落败方**才乘 ``CONFLICT_PENALTY``（用户最新明确
  纠正的那条不降权）。

``score`` 恒等于 ``score_entry`` 的返回值（用例逐值比对），所以这里只是把同一个
乘积**拆成四个有名字的因子**，让任何一次排序变化都能指着某一条说清楚；没有新增
盘上字段，旧文件照读。

淘汰规则（``eviction_bucket`` / ``eviction_weight`` / ``eviction_key``）

四档，数字小者**先被挤走**：

======  ==================================  ====================================
档      成员                                  理由
======  ==================================  ====================================
0 冷     已归档 / 未决冲突落败方                已经不参与任何注入，占位只挤别人
1 一次性  非手钉的 ``topic``（``is_one_off``）    本来就是会过时的内容
2 普通   其余（非手钉的 ``fact``）
3 受保护 手钉 / ``lesson`` / ``user`` 层         用户身份、稳定偏好、长期约束
======  ==================================  ====================================

这条排序把两件常被混起来的事分开：**注入排序看时间衰减**（不重要的自然淡掉），
**淘汰排序不看创建时间年龄**（``eviction_weight`` 用的是 ``last_hit_at``，没有它就
退到 ``updated_at``/``created_at``）。于是「旧」本身不是删除理由：一条半年前说的
过敏事实（档 2）永远排在一条昨天的一次性话题（档 1）之后，只有当库里一条一次性
内容都不剩时它才会被考虑。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Iterable

from .memory_digest import WARM_DIGEST_CHAR_LIMIT
from .memory_recall import (
    CONFLICT_PENALTY,
    HALF_LIFE_DAYS,
    LAYER_HALF_LIFE_DAYS,
    RECALL_CHAR_LIMIT,
    RECALL_TOP_K,
    USER_CHAR_LIMIT,
    _entry_time,
    _is_long_term,
    _now,
    _source_authority,
    _stability,
    _use_value,
    conflict_penalties,
    decay,
    extract_keywords,
    heat_tier,
    layer_of,
    render_user_snapshot,
    score_entry,
)

#: 三层名（与 ``heat_tier`` 的返回值逐字相同）。
TIER_HOT = "hot"
TIER_WARM = "warm"
TIER_COLD = "cold"
TIERS = (TIER_HOT, TIER_WARM, TIER_COLD)

#: 三段注入的**硬**字符上限。热段与温段沿用既有预算，一个字都没放宽；纪要段是
#: 本批新增的那一段，用它自己的常量（见 ``memory_digest.WARM_DIGEST_CHAR_LIMIT``）。
HOT_CHAR_LIMIT = USER_CHAR_LIMIT
WARM_CHAR_LIMIT = RECALL_CHAR_LIMIT
COLD_CHAR_LIMIT = 0
#: 近期纪要段的硬字符上限（与 ``memory_digest`` 同源，这里给一个三层合同视角的
#: 名字，避免调用方为了拿一个预算常量去 import 整个纪要模块的细节）。
DIGEST_WARM_CHAR_LIMIT = WARM_DIGEST_CHAR_LIMIT
#: 一次对话里记忆相关注入的**总量**上限（三段相加）。任何调用方都不许突破它。
INJECT_TOTAL_CHAR_LIMIT = HOT_CHAR_LIMIT + WARM_DIGEST_CHAR_LIMIT + WARM_CHAR_LIMIT
#: 温层 top-k 沿用既有 3 条。
WARM_TOP_K = RECALL_TOP_K

#: 淘汰四档（小者先被挤走）。常量公开，用例直接钉顺序。
EVICTION_BUCKET_COLD = 0
EVICTION_BUCKET_ONE_OFF = 1
EVICTION_BUCKET_FACT = 2
EVICTION_BUCKET_PROTECTED = 3


def tier_of(
    entry: dict[str, Any],
    now: datetime | None = None,
    *,
    conflict: bool = False,
) -> str:
    """条目的层档（``hot`` / ``warm`` / ``cold``）——**就是** ``heat_tier``。

    保留这个名字是为了让三层合同在代码里有个可读的入口；实现只有一份，
    ``heat_tier`` 与 ``tier_of`` 是同一个函数对象指向的同一段判断。
    """
    return heat_tier(entry, now, conflict=conflict)


def render_hot_block(
    entries: Iterable[dict[str, Any]],
    *,
    now: datetime | None = None,
    char_limit: int = HOT_CHAR_LIMIT,
    dismissed: "frozenset[str] | set[str]" = frozenset(),
) -> str:
    """热层恒定注入段（历史名 ``render_user_snapshot``：同一实现、同一预算）。

    成员、顺序、水位行与冲突短提示全部沿用既有实现——本批次**没有**往恒定段里
    加任何新成员：用户钉下的 ``fact``/``topic`` 仍按需命中（``tests/
    test_chat_memory.py::test_begin_generation_injects_memory_into_system`` 钉着
    「首轮只注 user 快照」这条既有产品行为）。热层要「恒定**小**预算」，所以它的
    成员就是 user 层与手钉 lesson 这两个真实注入落点。
    """
    return render_user_snapshot(
        list(entries), now=now, char_limit=char_limit, dismissed=dismissed)


def is_priority_protected(entry: dict[str, Any]) -> bool:
    """用户身份/稳定偏好、手钉与 lesson 条目在限额淘汰里**优先保留**。

    判据与 dream 的受保护字段表同源：``source == "manual"``、``layer "lesson"``
    或 ``layer "user"``。优先保留不是永不删除——全库只剩这类条目且仍超限时照旧
    淘汰，并记一条 warning（上限必须硬生效，不能因为保护而无界增长）。

    ``user`` 层必须一起保护：长期身份/稳定偏好/安全约束不因旧而被自动事实挤掉，
    而 user 层是这些内容的唯一层；只保护 manual 会漏掉后台提炼进 user 层的稳定
    偏好。
    """
    return (
        str(entry.get("source", "")).strip().lower() == "manual"
        or layer_of(entry) in ("lesson", "user")
    )


def is_one_off(entry: dict[str, Any]) -> bool:
    """是不是「一次性内容」：非手钉的 ``topic``（稳定性 ``one_off`` 那一档）。

    ``topic`` 的设计寿命就是会过时（14 天半衰期 / 14 天归档），所以容量压力下它
    排在长期事实之前；手钉的 topic 由 ``_is_long_term`` 判成长效，不算一次性。
    """
    return (not _is_long_term(entry)) and layer_of(entry) == "topic"


def _recall_decay(entry: dict[str, Any], now: datetime | None) -> float:
    """按**真实命中时间**衰减：``last_hit_at`` 优先，缺它才退到写入时间。

    与 :func:`memory_recall.decay` 的唯一差别就在这个基准字段：注入排序要的是
    「多久没被更新」，淘汰要的是「多久没被真的用上」——一条被反复召回、但从没被
    改写过的事实不该因为 ``updated_at`` 老而被先挤掉。
    """
    half_life = LAYER_HALF_LIFE_DAYS.get(layer_of(entry), HALF_LIFE_DAYS)
    last = _entry_time(entry, "last_hit_at")
    if last <= 0:
        last = _entry_time(entry, "updated_at", "created_at")
    age_days = max(0.0, (_now(now).timestamp() - last) / 86400.0)
    return 0.5 ** (age_days / half_life)


def eviction_weight(entry: dict[str, Any], now: datetime | None = None) -> float:
    """淘汰权重（越小越先被挤走）：来源权威 × 稳定性 × 有效命中 × 真实命中衰减。

    与 ``entry_weight`` 同源同因子，只把衰减基准换成 ``last_hit_at``（见
    :func:`_recall_decay`）。不写回条目、不新增盘上字段。
    """
    return (_source_authority(entry)
            * _stability(entry)
            * _use_value(entry)
            * _recall_decay(entry, now))


def eviction_bucket(
    entry: dict[str, Any],
    now: datetime | None = None,
    *,
    conflict: bool = False,
) -> int:
    """淘汰档位（小者先走）：冷 → 一次性 → 普通 → 受保护。"""
    if is_priority_protected(entry):
        return EVICTION_BUCKET_PROTECTED
    if tier_of(entry, now, conflict=conflict) == TIER_COLD:
        return EVICTION_BUCKET_COLD
    if is_one_off(entry):
        return EVICTION_BUCKET_ONE_OFF
    return EVICTION_BUCKET_FACT


def eviction_key(
    entry: dict[str, Any],
    now: datetime | None = None,
    *,
    conflict: bool = False,
) -> tuple:
    """淘汰排序键（``min`` 出来的那个就是本轮受害者）。

    分量顺序：档位 → 淘汰权重 → ``created_at`` → ``id``。最后两项只是为了**同一份
    库两次淘汰结果一致**（决定性），不是优先级判据。
    """
    entry_id = str(entry.get("id", "") or "")
    return (eviction_bucket(entry, now, conflict=conflict),
            eviction_weight(entry, now),
            _entry_time(entry, "created_at"),
            entry_id)


def warm_factors(
    entry: dict[str, Any],
    relevance: float | None = None,
    *,
    now: datetime | None = None,
    query_keywords: "set[str] | None" = None,
    idf: "dict[str, float] | None" = None,
    avgdl: float | None = None,
    conflict: bool = False,
) -> "tuple[float, dict[str, float]]":
    """温层召回分与逐因子读数：``(score, factors)``。

    ``relevance`` 不传时由 ``score_entry`` 现算，再从它反解出纯相关性
    （``raw / weight``）——**相关性公式只有一份**（在 ``score_entry`` 里）。因此
    ``score`` 与 ``score_entry`` 的返回值逐值相等，区别只是这里把乘积拆开摆出来：
    ``score = relevance × importance × decay × effective_hits × conflict``。
    """
    moment = _now(now)
    importance = _source_authority(entry) * _stability(entry)
    decay_part = decay(entry, moment)
    hits_part = _use_value(entry)
    penalty = CONFLICT_PENALTY if conflict else 1.0
    if relevance is None:
        keywords = set(query_keywords or ())
        if not keywords or idf is None:
            raise ValueError("warm_factors 需要 relevance 或 (query_keywords, idf)")
        raw = score_entry(entry, keywords, idf, moment, avgdl=avgdl, conflict=conflict)
        weight = importance * decay_part * hits_part * penalty
        relevance = (raw / weight) if weight > 0 else 0.0
    score = relevance * importance * decay_part * hits_part * penalty
    return score, {
        "relevance": relevance,
        "importance": importance,
        "decay": decay_part,
        "effective_hits": hits_part,
        "conflict": penalty,
        "score": score,
    }


def _tier_rank(entry: dict[str, Any], now: datetime | None = None) -> int:
    """``lookup`` 的次要排序：热 → 温 → 冷（同一相关度下先给正在用的）。"""
    tier = tier_of(entry, now)
    return TIERS.index(tier) if tier in TIERS else len(TIERS)


def cold_entries(
    entries: Iterable[dict[str, Any]],
    *,
    now: datetime | None = None,
    dismissed: "frozenset[str] | set[str]" = frozenset(),
) -> list[dict[str, Any]]:
    """冷层视图：已归档 + 未决冲突的落败方（**不参与任何注入**）。

    返回顺序按 ``updated_at`` 倒序，只给"回查/恢复"用，不改变任何存储。
    """
    moment = _now(now)
    items = list(entries)
    penalized = conflict_penalties(items, now=moment, dismissed=dismissed)
    cold = [
        entry for entry in items
        if tier_of(entry, moment,
                   conflict=str(entry.get("id", "") or "") in penalized) == TIER_COLD
    ]
    cold.sort(key=lambda entry: (-_entry_time(entry, "updated_at", "created_at"),
                                 str(entry.get("id", "") or "")))
    return cold


def lookup(
    entries: Iterable[dict[str, Any]],
    *,
    now: datetime | None = None,
    entry_id: str | None = None,
    query: str | None = None,
    include_cold: bool = True,
) -> list[dict[str, Any]]:
    """按 id 或查询**回查**条目，冷层默认包含在内（"归档不注入，但查得到"）。

    ``entry_id`` 给定时按 id 精确取（无论哪一层）；否则按 ``query`` 与条目关键词的
    交集打分（交集数降序，同分按 热→温→冷、再按 ``updated_at`` 倒序）。命中为零
    返回空列表——**不编造**，也不因为查不到就返回全部。
    """
    moments = _now(now)
    items = [entry for entry in entries if isinstance(entry, dict)]
    if entry_id is not None:
        wanted = str(entry_id)
        return [entry for entry in items if str(entry.get("id", "") or "") == wanted]
    keywords = set(extract_keywords(str(query or "")))
    if not keywords:
        return []
    scored: list[tuple] = []
    for entry in items:
        if not include_cold and tier_of(entry, moments) == TIER_COLD:
            continue
        entry_keywords = set(extract_keywords(str(entry.get("text", ""))))
        overlap = len(entry_keywords & keywords)
        if overlap <= 0:
            continue
        scored.append((-overlap,
                       _tier_rank(entry, moments),
                       -_entry_time(entry, "updated_at", "created_at"),
                       str(entry.get("id", "") or ""),
                       entry))
    scored.sort(key=lambda row: row[:4])
    return [row[4] for row in scored]
