# -*- coding: utf-8 -*-
"""记忆模块热/温/冷三层 + 日/周/月纪要（4.5.0 收口批）。

本文件在实现之前是红的：``pet.chat.memory_tiers`` 与 ``pet.chat.memory_digest``
两个模块当时都不存在，``eviction_*`` / ``render_hot_block`` / ``DigestStore`` 这些
名字也一个都没有。

钉住的合同（逐条对应产品要求）：

1. **热层恒定注入、量不随历史增长**：构造 10 条与 1000 条两套库，注入段长度必须
   相同且 ≤ ``HOT_CHAR_LIMIT``；一次对话的记忆注入总量 ≤ ``INJECT_TOTAL_CHAR_LIMIT``
   （热 + 近期纪要 + 温层命中，三段各自的硬上限相加，不许随对话变长）。
2. **温层四因子召回**：``warm_factors`` 把召回分拆成
   `相关性 × 重要性 × 时间衰减 × 有效命中`，四个因子逐个可单测，且与生产打分
   （``score_entry``）**逐值相等**——不是第二套口径。
3. **冷层默认不注入、但能查回**：已归档 / 未决冲突落败方不进任何注入段，
   ``lookup`` 仍能按 id 或查询拿回来（可恢复）。
4. **纪要**：日/周/月三档，每条带来源回合指针、覆盖时间范围、截断状态；
   **删掉摘要之后仍能用指针把原文取回来**（摘要可以有损，指针是真源）。
5. **淘汰不看日期看权重 + 一次性**：长期事实（半年前说的过敏）不许因为"旧"先被
   挤掉；一次性内容（topic）先走；显式「记住」/ lesson / user 层最后才动。
6. **改口优先**：用户后来的明确纠正胜过旧推断（注入顺序与淘汰顺序两个方向）。

零 Qt 事件循环、零网络、零真实时间（``NOW`` 由用例喂进去）。
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from pet.chat import memory_digest as digest
from pet.chat import memory_tiers as tiers
from pet.chat.memory import (
    ChatMemory,
    memory_payload,
)
from pet.chat.memory_recall import (
    RECALL_CHAR_LIMIT,
    RECALL_TOP_K,
    USER_CHAR_LIMIT,
    heat_tier,
    rank_entries,
    recall,
    score_entry,
    _corpus_stats,
    extract_keywords,
)

NOW = datetime(2026, 10, 30, 12, 0, tzinfo=timezone.utc)


# ---------------------------------------------------------------- 夹具
def _entry(
    text: str,
    *,
    layer: str = "fact",
    source: str = "auto",
    hits: int = 1,
    days: float = 0.0,
    entry_id: str = "",
    keywords: list[str] | None = None,
    archived: bool = False,
    last_hit_days: float | None = None,
) -> dict:
    stamp = (NOW - timedelta(days=days)).isoformat()
    entry = {
        "id": entry_id or f"e-{abs(hash(text)) % 10**8:08d}",
        "text": text,
        "source": source,
        "layer": layer,
        "keywords": list(keywords or []),
        "created_at": stamp,
        "updated_at": stamp,
        "hits": hits,
    }
    if last_hit_days is not None:
        entry["last_hit_at"] = (NOW - timedelta(days=last_hit_days)).isoformat()
    if archived:
        entry["archived"] = True
        entry["archived_at"] = stamp
        entry["archived_reason"] = "user_forget"
    return entry


def _seed(mem: ChatMemory, entries: list[dict]) -> None:
    mem.path.parent.mkdir(parents=True, exist_ok=True)
    mem.path.write_text(
        json.dumps({"version": 1, "entries": entries}, ensure_ascii=False),
        encoding="utf-8")


def _turn(session_id: str, message_id: str, role: str, content: str,
          at: datetime) -> dict:
    return {
        "session_id": session_id,
        "message_id": message_id,
        "role": role,
        "content": content,
        "created_at": at.isoformat(),
    }


def _write_session(char_dir: Path, session_id: str, messages: list[dict]) -> Path:
    """按 SessionStore 的落盘形态写一个会话文件（``<char>/<id>.json``）。"""
    char_dir.mkdir(parents=True, exist_ok=True)
    payload = {
        "session_id": session_id,
        "character_id": char_dir.name,
        "provider_id": "p",
        "system_prompt": "",
        "created_at": messages[0]["created_at"],
        "updated_at": messages[-1]["created_at"],
        "messages": messages,
    }
    path = char_dir / f"{session_id}.json"
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return path


# ==================================================================== 热层
def test_hot_block_length_is_constant_from_10_to_1000_entries():
    """热层：恒定注入，且注入量不随历史增长（10 条 vs 1000 条必须同长）。"""
    small = [
        _entry(f"我习惯把第{index}件事记在便签上", layer="user",
               hits=30 - index, days=index % 5, entry_id=f"u{index}")
        for index in range(10)
    ]
    large = list(small) + [
        _entry(f"自动事实第{index}号", layer="fact", source="auto", days=index % 90,
               entry_id=f"f{index}")
        for index in range(990)
    ]
    small_text = tiers.render_hot_block(small, now=NOW)
    large_text = tiers.render_hot_block(large, now=NOW)
    assert small_text
    assert len(small_text) == len(large_text)
    assert len(large_text) <= tiers.HOT_CHAR_LIMIT
    # 硬上限与既有 user 快照预算同源，没有顺手放宽
    assert tiers.HOT_CHAR_LIMIT == USER_CHAR_LIMIT


def test_hot_block_is_the_user_layer_only_and_excludes_archived():
    """热层成员 = user 层未封存条目；fact/lesson/topic 一律不进恒定段。"""
    entries = [
        _entry("我不吃辣", layer="user", entry_id="u1"),
        _entry("周三有课", layer="fact", entry_id="f1"),
        _entry("别再把配置删了", layer="lesson", entry_id="l1"),
        _entry("在学钢琴", layer="topic", entry_id="t1"),
        _entry("我搬到杭州了（已删除）", layer="user", archived=True, entry_id="u2"),
    ]
    text = tiers.render_hot_block(entries, now=NOW)
    assert "我不吃辣" in text
    for absent in ("周三有课", "别再把配置删了", "在学钢琴", "我搬到杭州了"):
        assert absent not in text


def test_hot_block_tier_matches_the_constant_injection_paths():
    """``tier_of`` 与既有的 ``heat_tier`` 是**同一个实现**（不是第二套口径）。

    热档 = 恒定注入的两处真实落点：user 层（对话快照）与手钉 lesson
    （agent planner 的静态手册）。温档按需命中，冷档不注入。
    """
    cases = [
        (_entry("我不吃辣", layer="user"), "hot"),
        (_entry("别再删配置", layer="lesson", source="manual"), "hot"),
        (_entry("周三有课", layer="fact"), "warm"),
        (_entry("在学钢琴", layer="topic"), "warm"),
        (_entry("别删配置", layer="lesson", source="auto"), "warm"),
        (_entry("我不吃辣", layer="user", archived=True), "cold"),
    ]
    for entry, expected in cases:
        assert tiers.tier_of(entry, NOW) == expected
        assert tiers.tier_of(entry, NOW) == heat_tier(entry, NOW)
    # 未决冲突的落败方是冷档
    assert tiers.tier_of(_entry("周三有课", layer="fact"), NOW, conflict=True) == "cold"


def test_total_memory_injection_is_hard_capped_end_to_end(tmp_path):
    """一次对话的记忆注入总量有硬上限：热段 + 近期纪要 + 温层命中。"""
    mem = ChatMemory(tmp_path / "memory.json")
    entries = [
        _entry("我" + "很在意这件事" * 8 + f"第{index}条", layer="user",
               hits=900 - index, entry_id=f"u{index}")
        for index in range(40)
    ] + [
        _entry("去医院复查的安排" + "细节" * 20, layer="fact", hits=index,
               entry_id=f"f{index}")
        for index in range(960)
    ]
    _seed(mem, entries)
    payload = memory_payload(mem, True)
    result = recall(payload.entries, "去医院复查带着安排", now=NOW)
    total = len(payload.text) + len(result.text)
    assert len(payload.text) <= tiers.HOT_CHAR_LIMIT
    assert len(result.text) <= RECALL_CHAR_LIMIT
    assert total <= tiers.INJECT_TOTAL_CHAR_LIMIT
    # 注入的是同一段预算，不是"随库长大而线性变长"
    assert tiers.INJECT_TOTAL_CHAR_LIMIT == (
        tiers.HOT_CHAR_LIMIT + tiers.DIGEST_WARM_CHAR_LIMIT + tiers.WARM_CHAR_LIMIT)


# ==================================================================== 温层
def test_warm_factors_are_four_named_multiplicands():
    """四因子：相关性 × 重要性 × 时间衰减 × 有效命中（等于生产打分，逐值相等）。"""
    entry = _entry("去医院复查要带病历", hits=7, days=20, entry_id="w1",
                   keywords=["去医", "医院", "复查"])
    query = "去医院复查"
    idf, avgdl = _corpus_stats([entry])
    query_keywords = set(extract_keywords(query))
    score, factors = tiers.warm_factors(
        entry, None, now=NOW, idf=idf, avgdl=avgdl, query_keywords=query_keywords)
    production = score_entry(entry, query_keywords, idf, NOW, avgdl=avgdl)
    assert score == pytest.approx(production)
    assert set(factors) == {
        "relevance", "importance", "decay", "effective_hits", "conflict", "score"}
    product = (factors["relevance"] * factors["importance"]
               * factors["decay"] * factors["effective_hits"])
    assert product == pytest.approx(score)
    assert factors["relevance"] > 0
    assert 0.0 < factors["decay"] < 1.0
    assert factors["effective_hits"] > 1.0


def test_warm_recall_orders_by_the_four_factors():
    """同一 query 下：高重要 + 高相关 + 近期 + 高命中 必须排在最前。

    四条候选只在**一个**因子上有差别（其余完全相同），所以排序结论能归因到
    那一个因子，而不是"凑出来的"。
    """
    base = dict(layer="fact", source="auto", keywords=["去医", "医院", "复查"])
    strong = _entry("去医院复查的时间定在下午三点", hits=40, days=0, entry_id="strong",
                    **base)
    low_importance = _entry("去医院复查", hits=40, days=0, entry_id="low-imp",
                            layer="fact", source="inferred",
                            keywords=["去医", "医院", "复查"])
    old = _entry("去医院复查的时间定在下午三点", hits=40, days=200, entry_id="old", **base)
    never_used = _entry("去医院复查的时间定在下午三点", hits=0, days=0,
                        entry_id="zero-hits", **base)
    weak_relevance = _entry("复查", hits=40, days=0, entry_id="weak-rel",
                            layer="fact", source="auto", keywords=["复查"])
    entries = [strong, low_importance, old, never_used, weak_relevance]
    ranked = [entry["id"] for _score, entry in
              rank_entries(entries, "去医院复查", now=NOW)]
    assert ranked[0] == "strong"
    for other in ("low-imp", "old", "zero-hits", "weak-rel"):
        assert ranked.index("strong") < ranked.index(other)


def test_warm_recall_keeps_top_k_and_char_budget():
    """温层上限一个字都没动：top-3、600 字符。"""
    entries = [
        _entry(f"事实第{index}号要去医院复查", hits=index + 1, days=index % 5,
               entry_id=f"f{index}")
        for index in range(30)
    ]
    result = recall(entries, "去医院复查", now=NOW)
    assert 0 < len(result.entries) <= RECALL_TOP_K
    assert len(result.text) <= RECALL_CHAR_LIMIT


# ==================================================================== 冷层
def test_cold_layer_is_not_injected_but_is_still_reachable():
    """冷层默认不注入（任何一段都没有），但按 id / 按查询都能查回来。"""
    allergy = _entry("我对花生过敏", hits=1, days=200, entry_id="allergy",
                     keywords=["花生", "过敏"])
    forgotten = dict(allergy)
    forgotten = {**allergy, "archived": True, "archived_reason": "user_forget",
                 "entry_id": "allergy"}
    others = [_entry("周末去爬山", layer="topic", days=1, entry_id="t1",
                     keywords=["爬山"])]
    entries = [forgotten, *others]

    assert tiers.tier_of(forgotten, NOW) == "cold"
    assert "花生" not in tiers.render_hot_block(entries, now=NOW)
    assert "花生" not in recall(entries, "花生过敏", now=NOW).text

    assert [entry["id"] for entry in tiers.lookup(entries, entry_id="allergy",
                                                 now=NOW)] == ["allergy"]
    found = tiers.lookup(entries, query="我对什么过敏", now=NOW)
    assert "allergy" in [entry["id"] for entry in found]
    assert tiers.cold_entries(entries, now=NOW)[0]["id"] == "allergy"


def test_cold_entries_can_be_restored_and_then_inject_again(tmp_path):
    """归档不是删除：``set_archived(False)`` 之后立刻回到温层并被命中。"""
    mem = ChatMemory(tmp_path / "memory.json")
    entry, _created = mem.add("我对花生过敏", layer="fact")
    assert mem.set_archived(entry["id"], True) is True
    assert mem.load()[0]["archived"] is True
    assert recall(mem.load(), "花生过敏", now=NOW).entries == ()
    assert mem.set_archived(entry["id"], False) is True
    restored = mem.load()[0]
    assert not restored.get("archived")
    assert [item["id"] for item in recall(mem.load(), "花生过敏", now=NOW).entries] == [
        entry["id"]]


# ==================================================================== 纪要
def test_digest_carries_turn_pointers_coverage_and_truncation_state():
    """每条纪要必须带：来源回合指针、覆盖时间范围、截断状态。"""
    day = datetime(2026, 10, 28, 9, 30, tzinfo=timezone.utc)
    turns = [
        _turn("s1", "m1", "user", "我下周三要去杭州出差", day),
        _turn("s1", "m2", "assistant", "好的，我记下了", day + timedelta(minutes=1)),
        _turn("s2", "m3", "user", "出差那几天帮我把提醒关掉", day + timedelta(hours=3)),
    ]
    records = digest.build_digests(turns, now=NOW)
    by_scale = {record["scale"]: record for record in records}
    assert set(by_scale) == set(digest.SCALES)
    record = by_scale["day"]
    assert record["period_start"][:10] == "2026-10-28"
    assert record["covered_from"] == day.isoformat()
    assert record["covered_to"] == (day + timedelta(hours=3)).isoformat()
    assert record["refs_total"] == 3
    assert record["refs_truncated"] is False
    assert [ref["message_id"] for ref in record["turn_refs"]] == ["m1", "m2", "m3"]
    for ref in record["turn_refs"]:
        assert set(ref) == {"session_id", "message_id", "role", "created_at"}
    assert record["summary"]
    assert record["summary_truncated"] is False
    assert record["journal_files"] == ["s1", "s2"]


def test_digest_refs_are_truncated_with_an_explicit_flag():
    """回合指针本身也有上限，超了必须如实标 ``refs_truncated`` 并给出总数。"""
    day = datetime(2026, 10, 28, 9, 0, tzinfo=timezone.utc)
    turns = [
        _turn("s1", f"m{index}", "user", f"第{index}句", day + timedelta(minutes=index))
        for index in range(digest.DIGEST_MAX_TURN_REFS + 25)
    ]
    record = digest.build_digests(turns, now=NOW, scales=("day",))[0]
    assert len(record["turn_refs"]) == digest.DIGEST_MAX_TURN_REFS
    assert record["refs_truncated"] is True
    assert record["refs_total"] == digest.DIGEST_MAX_TURN_REFS + 25


def test_summary_can_be_deleted_and_the_original_still_resolves(tmp_path):
    """摘要可以有损，但原始 journal 指针必须在：删掉摘要仍能取回原文。"""
    char_dir = tmp_path / "sessions" / "char"
    day = datetime(2026, 10, 28, 20, 0, tzinfo=timezone.utc)
    original = "我对花生过敏，餐厅点菜时要注意"
    _write_session(char_dir, "s1", [
        {"role": "user", "content": original,
         "created_at": day.isoformat(), "message_id": "m1"},
        {"role": "assistant", "content": "记住了，会避开花生",
         "created_at": (day + timedelta(minutes=1)).isoformat(), "message_id": "m2"},
    ])
    store = digest.DigestStore(char_dir)
    stats = store.refresh(now=NOW)
    assert stats["digests"] >= 1
    records = store.load()
    assert records
    # 把每一条摘要都抹掉：纪要只剩指针与覆盖信息
    for record in records:
        record["summary"] = ""
    store.save(records)
    for record in store.load():
        resolved = digest.resolve_turn_refs(record, char_dir)
        contents = [item["content"] for item in resolved if item["found"]]
        assert original in contents
        assert all(item["found"] for item in resolved)
        assert digest.render_digest_block([record], char_limit=400) != "" or not record[
            "summary"]


def test_resolve_reports_missing_journal_instead_of_inventing_content(tmp_path):
    """journal 被删/被改：指针解析必须如实说找不到，不许编内容。"""
    char_dir = tmp_path / "sessions" / "char"
    day = datetime(2026, 10, 28, 20, 0, tzinfo=timezone.utc)
    path = _write_session(char_dir, "s1", [
        {"role": "user", "content": "周五交房租",
         "created_at": day.isoformat(), "message_id": "m1"},
    ])
    record = digest.build_digests(
        [_turn("s1", "m1", "user", "周五交房租", day)], now=NOW, scales=("day",))[0]
    path.unlink()
    resolved = digest.resolve_turn_refs(record, char_dir)
    assert resolved and resolved[0]["found"] is False
    assert resolved[0]["content"] == ""


def test_warm_digests_are_injected_and_old_digests_are_not(tmp_path):
    """近期纪要进温层注入（硬字符上限）；过期纪要退冷、不注入但能查回。"""
    char_dir = tmp_path / "sessions" / "char"
    store = digest.DigestStore(char_dir)
    fresh = digest.build_digests(
        [_turn("s1", "m1", "user", "今天在改记忆模块的三层结构",
               NOW - timedelta(hours=2))],
        now=NOW, scales=("day",))[0]
    stale = digest.build_digests(
        [_turn("s1", "m9", "user", "很久以前聊过望远镜选购",
               NOW - timedelta(days=300))],
        now=NOW, scales=("day",))[0]
    store.save([fresh, stale])
    assert store.load()

    assert [record["id"] for record in store.warm(now=NOW)] == [fresh["id"]]
    warm_ids = [record["id"] for record in store.warm(now=NOW)]
    assert fresh["id"] in warm_ids
    assert stale["id"] not in warm_ids
    assert stale["id"] in [record["id"] for record in store.cold(now=NOW)]

    warm_text = digest.render_digest_block(store.warm(now=NOW))
    assert "记忆模块" in warm_text
    assert "望远镜" not in warm_text
    assert len(warm_text) <= digest.WARM_DIGEST_CHAR_LIMIT
    assert "望远镜" in digest.render_digest_block(store.search("望远镜选购", now=NOW))


def test_a_max_length_summary_still_fits_the_warm_block():
    """自洽性：一条**最长**摘要乘上条数上限 + 抬头，必须塞得进纪要段。

    这条是实测踩出来的：摘要上限 400、段上限 300 时 ``render_digest_block`` 恒返回
    空串——纪要生成了却永远进不了注入段，而且不报错。
    """
    record = {
        "id": "day:2026-10-30T00:00:00+08:00",
        "scale": "day",
        "period_start": "2026-10-30T00:00:00+08:00",
        "period_end": "2026-10-31T00:00:00+08:00",
        "summary": "字" * digest.DIGEST_SUMMARY_CHARS,
    }
    text = digest.render_digest_block([record] * digest.WARM_DIGEST_MAX)
    assert text
    assert "【近期纪要】" in text
    assert len(text) <= digest.WARM_DIGEST_CHAR_LIMIT
    # 单条也必须放得下（最坏情况下退化成"只有一条纪要"，而不是一条都没有）
    assert digest.render_digest_block([record])


def test_warm_digest_block_is_bounded_even_with_many_digests(tmp_path):
    """纪要块也必须是硬上限：200 条纪要的注入量不超过 30 条。"""
    char_dir = tmp_path / "sessions" / "char"
    store = digest.DigestStore(char_dir)
    records = []
    for index in range(200):
        moment = NOW - timedelta(days=index)
        records.extend(digest.build_digests(
            [_turn("s1", f"m{index}", "user", "第" + str(index) + "天聊的事情" + "细节" * 40,
                   moment)],
            now=NOW, scales=("day",)))
    store.save(records)
    small = digest.render_digest_block(store.warm(now=NOW)[:30])
    large = digest.render_digest_block(store.warm(now=NOW))
    assert len(large) <= digest.WARM_DIGEST_CHAR_LIMIT
    assert len(large) == len(small)


def test_digest_refresh_is_idempotent_and_never_touches_sessions(tmp_path):
    """刷新幂等（同一批会话重复刷新不新增纪要），且不改任何会话原文。"""
    char_dir = tmp_path / "sessions" / "char"
    day = datetime(2026, 10, 28, 20, 0, tzinfo=timezone.utc)
    path = _write_session(char_dir, "s1", [
        {"role": "user", "content": "周三有课",
         "created_at": day.isoformat(), "message_id": "m1"},
    ])
    before = path.read_bytes()
    store = digest.DigestStore(char_dir)
    first = store.refresh(now=NOW)
    second = store.refresh(now=NOW)
    assert first["digests"] == second["digests"]
    assert len(store.load()) == first["digests"]
    assert path.read_bytes() == before
    # 纪要目录是子目录：会话枚举不会把它当成一个会话
    assert (char_dir / digest.DIGEST_DIRNAME).is_dir()


def test_digest_store_is_ignored_by_memory_and_session_listing(tmp_path):
    """``.memory-digest/`` 与 ``memory.json`` 一样不污染会话枚举与记忆读取。"""
    from pet.chat.session_store import SessionStore

    root = tmp_path / "sessions"
    char_dir = root / "char"
    char_dir.mkdir(parents=True)
    _write_session(char_dir, "s1", [
        {"role": "user", "content": "嗨", "created_at": NOW.isoformat(),
         "message_id": "m1"},
    ])
    store = digest.DigestStore(char_dir)
    store.refresh(now=NOW)
    mem = ChatMemory(char_dir / "memory.json")
    mem.add("我不吃辣", layer="user")
    listed = SessionStore(tmp_path).list("char")
    assert [meta.session_id for meta in listed] == ["s1"]
    assert [entry["text"] for entry in mem.load()] == ["我不吃辣"]


# ==================================================================== 淘汰
def test_eviction_drops_one_off_content_before_a_long_term_fact(tmp_path):
    """淘汰不能只看日期：半年前的过敏事实留下，昨天的一次性话题先走。"""
    mem = ChatMemory(tmp_path / "memory.json", max_entries=3)
    _seed(mem, [
        _entry("我对花生过敏", layer="fact", source="auto", hits=1, days=180,
               entry_id="allergy"),
        _entry("昨天在聊换键盘", layer="topic", source="auto", hits=1, days=1,
               entry_id="keyboard"),
        _entry("在学做面包", layer="topic", source="auto", hits=1, days=2,
               entry_id="bread"),
    ])
    mem.add("新钉一句", layer="fact")
    kept = {entry["id"] for entry in mem.load()}
    assert "allergy" in kept
    assert "keyboard" not in kept or "bread" not in kept
    assert not {"keyboard", "bread"} <= kept


def test_eviction_never_drops_protected_before_ordinary_facts(tmp_path):
    """显式「记住」/ lesson / user 层是最后一档：普通事实先走。"""
    mem = ChatMemory(tmp_path / "memory.json", max_entries=3)
    _seed(mem, [
        _entry("手钉的偏好", layer="fact", source="manual", hits=1, days=400,
               entry_id="pinned"),
        _entry("别再删配置", layer="lesson", source="auto", hits=1, days=400,
               entry_id="lesson"),
        _entry("自动事实甲", layer="fact", source="auto", hits=1, days=400,
               entry_id="auto1"),
    ])
    mem.add("新钉一句", layer="fact")
    kept = {entry["id"] for entry in mem.load()}
    assert {"pinned", "lesson"} <= kept
    assert "auto1" not in kept


def test_eviction_weight_prefers_the_actually_used_entry():
    """淘汰权重看**真实命中**的新旧：常被召回的老条目比没人用的新条目更该留。"""
    recalled_often = _entry("我每周三去健身房", layer="fact", hits=9, days=300,
                            entry_id="used", last_hit_days=1)
    never_used = _entry("我每周三去健身房", layer="fact", hits=1, days=5,
                        entry_id="cold")
    assert (tiers.eviction_weight(recalled_often, NOW)
            > tiers.eviction_weight(never_used, NOW))
    assert (tiers.eviction_key(recalled_often, NOW)
            > tiers.eviction_key(never_used, NOW))


def test_eviction_bucket_order_is_cold_then_one_off_then_fact_then_protected():
    """四档淘汰顺序（低→先淘汰）：冷档 → 一次性 → 普通事实 → 受保护。"""
    cold = _entry("忘掉的旧事", layer="fact", days=1, archived=True, entry_id="cold")
    one_off = _entry("昨天的话题", layer="topic", days=1, entry_id="one-off")
    fact = _entry("普通事实", layer="fact", days=1, entry_id="fact")
    pinned = _entry("手钉", layer="fact", source="manual", days=1, entry_id="pinned")
    buckets = {entry["id"]: tiers.eviction_bucket(entry, NOW)
               for entry in (cold, one_off, fact, pinned)}
    assert buckets["cold"] < buckets["one-off"] < buckets["fact"] < buckets["pinned"]


# ==================================================================== 改口
def test_new_correction_beats_old_inference_in_injection(tmp_path):
    """用户改口：新的明确事实胜过旧推断（注入顺序 + 冷档）。"""
    old = _entry("我每天晚上10点整就上床睡觉休息", source="inferred", hits=40, days=60,
                 entry_id="old", keywords=["睡觉", "上床", "晚上"])
    new = _entry("我每天晚上11点整就上床睡觉休息", source="manual", hits=1, days=0,
                 entry_id="new", keywords=["睡觉", "上床", "晚上"])
    ranked = [entry["id"] for _score, entry in
              rank_entries([old, new], "晚上几点上床睡觉", now=NOW)]
    assert ranked == ["new"]
    assert tiers.tier_of(old, NOW, conflict=True) == "cold"


def test_new_correction_beats_old_inference_in_eviction(tmp_path):
    """改口也要在淘汰顺序上生效：旧推断先被挤走，纠正的那条留下。"""
    mem = ChatMemory(tmp_path / "memory.json", max_entries=3)
    _seed(mem, [
        _entry("我每天晚上10点整就上床睡觉休息", source="inferred", hits=40, days=60,
               entry_id="old"),
        _entry("我每天晚上11点整就上床睡觉休息", source="manual", hits=1, days=0,
               entry_id="new"),
        _entry("无关事实", source="auto", hits=1, days=90, entry_id="other"),
    ])
    mem.add("新钉一句", layer="fact")
    kept = {entry["id"] for entry in mem.load()}
    assert "new" in kept
    assert "old" not in kept


def test_explicit_remember_and_forget_have_top_priority(tmp_path):
    """显式「记住」直接进最高权威档，「忘掉」直接进冷档——两个方向都最高优先。"""
    mem = ChatMemory(tmp_path / "memory.json")
    remembered, created = mem.add("记住：我对花生过敏")
    assert created is True
    assert remembered["source"] == "manual"
    stored = mem.load()[0]
    assert tiers.tier_of(stored, NOW) == "warm"
    assert tiers.eviction_bucket(stored, NOW) == tiers.EVICTION_BUCKET_PROTECTED

    assert mem.apply_ops([{"op": "FORGET", "text": "我对花生过敏"}], source="manual")
    forgotten = mem.load()[0]
    assert tiers.tier_of(forgotten, NOW) == "cold"
    assert forgotten["archived_reason"] == "user_forget"
    assert not recall(mem.load(), "花生过敏", now=NOW).entries
    # 可逆：数据还在，恢复后重新可用
    assert mem.set_archived(forgotten["id"], False) is True
    assert recall(mem.load(), "花生过敏", now=NOW).entries


# ==================================================================== 向后兼容
def test_legacy_memory_file_without_new_fields_reads_and_classifies(tmp_path):
    """老数据目录照读：只有 v2a 之前字段的条目不许迁移、不许报错。"""
    mem = ChatMemory(tmp_path / "memory.json")
    legacy = [
        {"id": "L1", "text": "我不吃辣", "source": "manual",
         "created_at": (NOW - timedelta(days=200)).isoformat(),
         "updated_at": (NOW - timedelta(days=200)).isoformat(), "hits": 5},
        {"id": "L2", "text": "周三有课", "source": "auto",
         "created_at": (NOW - timedelta(days=3)).isoformat(),
         "updated_at": (NOW - timedelta(days=3)).isoformat(), "hits": 1},
    ]
    _seed(mem, legacy)
    before = mem.path.read_text(encoding="utf-8")
    entries = mem.load()
    assert [entry["layer"] for entry in entries] == ["fact", "fact"]
    assert tiers.tier_of(entries[0], NOW) == "warm"
    assert tiers.eviction_bucket(entries[0], NOW) == tiers.EVICTION_BUCKET_PROTECTED
    assert mem.path.read_text(encoding="utf-8") == before  # 读不写盘
    assert tiers.render_hot_block(entries, now=NOW) == ""  # fact 不进恒定段


def test_digest_store_absent_keeps_payload_byte_identical(tmp_path):
    """没有纪要目录时，payload 与今天逐字节一致（新功能零影响旧用户）。"""
    mem = ChatMemory(tmp_path / "sessions" / "char" / "memory.json")
    mem.add("我不吃辣", layer="user")
    payload = memory_payload(mem, True)
    assert "近期纪要" not in payload.text
    assert payload.digest_text == ""
