# -*- coding: utf-8 -*-
"""SPEC-v2c-dream §16 A 族：纯规则（无 I/O，最快的一层）。

覆盖 A1–A33：文本原语与关系四分类、三个谓词的互斥分工、两张全组合表
（表一 CF1–CF3 + 表二 M1–M25 = 28 行，参数 id 即行号）、winner 三分支、
字段守恒、计划确定性与上限、裁决集合（内容绑定 / 失效 / 有界 / 幂等）、
「冲突不落盘」、fact 封存判定式、扫描上限、候选全集与轮换可达性。
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from pet.chat.memory import ChatMemory
from pet.chat.memory_dream import (
    MAX_HINTS_PER_RUN,
    Decisions,
    HintRotation,
    apply_merge,
    build_plan,
    fact_should_archive,
    pick_winner,
    rel,
    should_hint_pair,
)
from pet.chat.memory_recall import (
    CONFLICT_OVERLAP,
    LEN_RATIO_MIN,
    PAIRWISE_SCAN_PER_LAYER,
    conflict_ids,
    conflict_key,
    content_conflict,
    detect_conflicts,
    keyword_jaccard,
    normalize_text,
    scan_scope,
    should_show_conflict,
    text_digest,
    text_key,
)
from pet.chat.memory_recall import _keyword_set as keyword_set

NOW = datetime(2026, 10, 23, 3, 0, tzinfo=timezone.utc)
_EARLY = "2026-09-01T00:00:00+00:00"
_LATE = "2026-10-01T00:00:00+00:00"

#: 四类文本关系的代表样本（A2–A9 与 A28 共用）。
TEXTS = {
    # 归一化后完全相等、逐字不同（空白差异）
    "exact": ("我每天晚上10点睡觉", "我每天晚上 10 点睡觉"),
    # 高重叠 + 数字不同 → 内容冲突
    "conflict": ("我每天晚上10点睡觉", "我每天晚上11点睡觉"),
    # 高重叠、无数字/否定/极性差异 → 近似重复
    "similar": ("我们下周三一起去看那个新上映的电影",
                "我们下周四一起去看那个新上映的电影"),
    # 毫无重叠
    "none": ("我每天早上六点起床跑步", "这个项目的截止日期定在下个月"),
}


def _entry(
    entry_id: str,
    text: str,
    *,
    layer: str = "fact",
    source: str = "auto",
    hits: int = 1,
    updated_at: str = _EARLY,
    created_at: str = _EARLY,
    archived: bool = False,
    last_hit_at: str | None = None,
    keywords: list[str] | None = None,
    **extra,
) -> dict:
    entry = {
        "id": entry_id,
        "text": text,
        "source": source,
        "layer": layer,
        "hits": hits,
        "created_at": created_at,
        "updated_at": updated_at,
        "archived": archived,
    }
    if last_hit_at is not None:
        entry["last_hit_at"] = last_hit_at
    if keywords is not None:
        entry["keywords"] = list(keywords)
    entry.update(extra)
    return entry


def _plan(entries, *, decisions=None, rotation=None, config=None, now=NOW):
    return build_plan(
        entries,
        now=now,
        config=config or {},
        decisions=decisions or Decisions(),
        rotation=rotation or HintRotation(),
    )


# ---------------------------------------------------------------- A1 文本原语
def test_a1_normalize_and_text_key():
    assert text_key("我不吃辣。") == text_key("我不吃辣")
    assert text_key("我不吃辣！") == text_key("我不吃辣")
    assert text_key(" 我不吃辣 ") == text_key("我不吃辣")
    assert text_key("我不  吃辣") == text_key("我不吃辣")
    # NFKC：全角数字/字母折叠成半角
    assert text_key("Ｖ４．４．０") == text_key("v4.4.0")
    # 数字与小节保留：10 点与 11 点是不同文本
    assert text_key("我10点睡") != text_key("我11点睡")
    assert text_key("我10点睡") == "我10点睡"
    # 版本号整串保留，不被拆成裸数字
    assert "v4.4.0" in normalize_text("版本 V4.4.0")
    assert normalize_text("　全角　空格　") == "全角空格"


# ---------------------------------------------------------------- A2/A3 精确重复
def test_a2_exact_duplicate_gets_auto_merge():
    a = _entry("a1", TEXTS["exact"][0], hits=3)
    b = _entry("a2", TEXTS["exact"][1], hits=1)
    assert rel(a, b) == "exact"
    plan = _plan([a, b])
    assert len(plan.merges) == 1
    assert plan.merges[0].origin == "exact"
    assert plan.merges[0].winner == "a1"          # hits 高者胜


def test_a3_normalized_equal_keeps_winner_text_verbatim():
    a = _entry("a1", TEXTS["exact"][0], hits=1)
    b = _entry("a2", TEXTS["exact"][1], hits=5)
    plan = _plan([a, b])
    assert len(plan.merges) == 1
    op = plan.merges[0]
    assert op.winner == "a2"
    entries = [a, b]
    winner = apply_merge(entries, op, now=NOW)
    # 落盘的永远是 winner 的原文，一个字都不改
    assert winner["text"] == TEXTS["exact"][1]
    assert winner["id"] == "a2"


# ---------------------------------------------------------------- A4 数字差异
def test_a4_different_number_is_conflict_not_merge():
    a = _entry("a1", TEXTS["conflict"][0])
    b = _entry("a2", TEXTS["conflict"][1])
    assert rel(a, b) == "conflict"
    assert content_conflict(a, b) is True
    assert should_show_conflict(a, b, now=NOW) is True
    assert should_hint_pair(a, b) is False
    scan = detect_conflicts([a, b], now=NOW)
    assert [(pair.a, pair.b, pair.reason) for pair in scan.pairs] == [
        ("a1", "a2", "number")]
    plan = _plan([a, b])
    assert plan.merges == [] and plan.hints == []


# ---------------------------------------------------------------- A5/A6 近似重复
def test_a5_similar_text_is_hint_not_merge():
    a = _entry("a1", TEXTS["similar"][0])
    b = _entry("a2", TEXTS["similar"][1])
    score = keyword_jaccard(keyword_set(a), keyword_set(b))
    assert score >= 0.6
    assert rel(a, b) == "similar"
    plan = _plan([a, b])
    assert plan.merges == []
    assert len(plan.hints) == 1


def test_a6_similar_hint_threshold_boundary():
    inside = ("我们去城市公园旁边那家川菜馆吃饭聊天散步看电影",
              "我们去城市公园旁边那家川菜馆吃饭聊天散步看风景")
    outside = ("我们去城市公园旁边那家川菜馆吃饭聊天散步看电影",
               "我们去城市公园旁边那家川菜馆吃饭聊天然后就回家睡觉觉")
    a1, b1 = _entry("a1", inside[0]), _entry("a2", inside[1])
    a2, b2 = _entry("a3", outside[0]), _entry("a4", outside[1])
    score_in = keyword_jaccard(keyword_set(a1), keyword_set(b1))
    score_out = keyword_jaccard(keyword_set(a2), keyword_set(b2))
    assert score_in >= 0.6, score_in
    assert score_out < 0.6, score_out
    assert should_hint_pair(a1, b1) is True
    assert should_hint_pair(a2, b2) is False


# ---------------------------------------------------------------- A7/A8 差异信号
def test_a7_negation_is_conflict_and_never_a_candidate():
    a = _entry("a1", "我一直以来都很喜欢吃辣椒炒肉")
    b = _entry("a2", "我一直以来都很不喜欢吃辣椒炒肉")
    assert content_conflict(a, b) is True
    assert detect_conflicts([a, b], now=NOW).pairs[0].reason == "negation"
    # 冲突优先：同一对不进候选合并（rel 互斥分类的结构性保证）
    assert should_hint_pair(a, b) is False
    assert _plan([a, b]).hints == []


def test_a8_polarity_pair_reason():
    a = _entry("a1", "我一直以来都很喜欢吃辣椒炒肉")
    b = _entry("a2", "我一直以来都很讨厌吃辣椒炒肉")
    assert content_conflict(a, b) is True
    assert detect_conflicts([a, b], now=NOW).pairs[0].reason == "polarity"


# ---------------------------------------------------------------- A9 跨层
def test_a9_cross_layer_same_text_has_no_qualification():
    a = _entry("a1", "我不吃辣", layer="fact")
    b = _entry("a2", "我不吃辣", layer="lesson")
    assert rel(a, b) == "none"
    assert content_conflict(a, b) is False
    assert should_show_conflict(a, b, now=NOW) is False
    assert should_hint_pair(a, b) is False
    plan = _plan([a, b])
    assert plan.merges == [] and plan.hints == []


# ---------------------------------------------------------------- A10/A11 lesson / manual
def test_a10_lesson_exact_duplicate_has_no_action():
    a = _entry("a1", TEXTS["exact"][0], layer="lesson")
    b = _entry("a2", TEXTS["exact"][1], layer="lesson")
    assert rel(a, b) == "exact"
    assert content_conflict(a, b) is False
    assert should_hint_pair(a, b) is False          # exact 同态不可候选（M12/M16）
    plan = _plan([a, b])
    assert plan.merges == [] and plan.hints == [] and plan.archives == []


def test_a11_two_manual_exact_duplicates_have_no_action_and_store_refuses(tmp_path):
    a = _entry("a1", TEXTS["exact"][0], source="manual")
    b = _entry("a2", TEXTS["exact"][1], source="manual")
    assert pick_winner([a, b]) is None              # 出口 A：manual 数 ≥ 2
    assert should_hint_pair(a, b) is False
    plan = _plan([a, b])
    assert plan.merges == [] and plan.hints == []

    # 就算强行构造 user_confirmed 的 MergeOp 提交，存储层也必须挡住（相 4 语义）
    module = pytest.importorskip("pet.chat.memory_dream")

    mem = ChatMemory(tmp_path / "memory.json")
    mem.path.write_text(json.dumps({"version": 1, "entries": [a, b]}), encoding="utf-8")
    forced = module.MergeOp(
        winner="a1", losers=("a2",), origin="user_confirmed", score=0.9,
        pair_key="x",
        expect=(module.entry_ref(a), module.entry_ref(b)),
    )
    forced_plan = module.DreamPlan(merges=[forced])
    result = mem.apply_dream(forced_plan, run_id="forced", now=NOW)
    assert result.ok is False and result.reason == "noop"
    assert result.skipped.get("manual") == 1
    assert len(mem.load_raw()) == 2


# ---------------------------------------------------------------- A12 manual + auto
def test_a12_manual_plus_auto_merges_with_manual_as_winner():
    a = _entry("a1", TEXTS["exact"][0], source="manual", hits=1,
               created_at=_EARLY, updated_at=_EARLY)
    b = _entry("a2", TEXTS["exact"][1], source="auto", hits=9,
               created_at=_LATE, updated_at=_LATE, last_hit_at=_LATE)
    plan = _plan([a, b])
    assert len(plan.merges) == 1
    op = plan.merges[0]
    assert op.winner == "a1"
    entries = [dict(a), dict(b)]
    winner = apply_merge(entries, op, now=NOW)
    # 身份与语义字段逐字不动
    assert winner["id"] == "a1"
    assert winner["text"] == a["text"]
    assert winner["layer"] == "fact"
    assert winner["source"] == "manual"
    assert winner["created_at"] == _EARLY
    # 守恒字段按盘上值重算
    assert winner["hits"] == 10
    assert winner["updated_at"] == _LATE
    assert winner["merged_from"] == ["a2"]
    # manual winner 不写 last_hit_at（dream 不维护 manual 活跃时间）
    assert "last_hit_at" not in winner


# ---------------------------------------------------------------- A13 winner 三分支
def test_a13_pick_winner_three_mutually_exclusive_branches():
    # 出口 A-1：manual 数 ≥ 2
    assert pick_winner([
        _entry("m1", "同一句话", source="manual"),
        _entry("m2", "同一句话", source="manual"),
    ]) is None
    # 出口 A-2：异态且封存方是 manual
    assert pick_winner([
        _entry("m1", "同一句话", source="manual", archived=True),
        _entry("a2", "同一句话", source="auto", archived=False),
    ]) is None
    # 出口 B：异态 → 活跃方胜（封存方的 hits 更高、updated_at 更新、id 更小也不看）
    sealed = _entry("a1", "同一句话", hits=99, updated_at=_LATE, archived=True)
    active = _entry("a2", "同一句话", hits=0, updated_at=_EARLY, archived=False)
    assert pick_winner([sealed, active]) == "a2"
    # 出口 C：同态 → manual → hits → updated_at → id
    assert pick_winner([
        _entry("a1", "同一句话", hits=9, updated_at=_LATE),
        _entry("m1", "同一句话", source="manual", hits=0, updated_at=_EARLY),
    ]) == "m1"
    assert pick_winner([
        _entry("a1", "同一句话", hits=2, updated_at=_EARLY),
        _entry("a2", "同一句话", hits=7, updated_at=_LATE),
    ]) == "a2"
    assert pick_winner([
        _entry("a1", "同一句话", hits=2, updated_at=_EARLY),
        _entry("a2", "同一句话", hits=2, updated_at=_LATE),
    ]) == "a2"
    assert pick_winner([
        _entry("a2", "同一句话", hits=2, updated_at=_LATE),
        _entry("a1", "同一句话", hits=2, updated_at=_LATE),
    ]) == "a1"
    # 三个出口互斥：异态时不会走到 hits 排序（否则 hits=99 的封存方会胜）
    assert pick_winner([sealed, active]) != "a1"


# ---------------------------------------------------------------- A14 无「更长者必胜」
def test_a14_no_longer_wins_rule():
    short = _entry("a1", "我不吃辣", hits=2, updated_at=_EARLY)
    long = _entry("a2", "我不吃辣但是能吃花椒", hits=2, updated_at=_LATE)
    assert pick_winner([short, long]) == "a2"       # updated_at 新者胜（不是"更长"）
    assert pick_winner([short, _entry("a2", long["text"], hits=2,
                                      updated_at="2026-08-01T00:00:00+00:00")]) == "a1"
    entries = [dict(short), dict(long)]
    op = _plan(entries).merges
    # 这两条不是精确重复 → 不自动合并（近似只提示）
    assert op == []


# ---------------------------------------------------------------- A15 字段守恒
def test_a15_field_conservation():
    winner = _entry("w", "同一句话", source="auto", hits=2, created_at=_EARLY,
                    updated_at=_EARLY, keywords=["同一", "一句"], last_hit_at=_EARLY,
                    merged_from=["old"])
    loser1 = _entry("l1", "同一句话", source="auto", hits=3, updated_at=_LATE,
                    last_hit_at=_LATE, keywords=["一句", "额外"], merged_from=["x"])
    loser2 = _entry("l2", "同一句话", source="auto", hits=1, updated_at=_EARLY,
                    keywords=["另一"])
    module = pytest.importorskip("pet.chat.memory_dream")
    op = module.MergeOp(winner="w", losers=("l1", "l2"), origin="exact", score=1.0,
                        pair_key="k", expect=(module.entry_ref(winner),
                                              module.entry_ref(loser1),
                                              module.entry_ref(loser2)))
    entries = [dict(winner), dict(loser1), dict(loser2)]
    result = apply_merge(entries, op, now=NOW)
    assert result["hits"] == 6
    assert result["updated_at"] == _LATE
    assert result["last_hit_at"] == _LATE
    assert result["created_at"] == _EARLY
    assert result["keywords"][:4] == ["同一", "一句", "额外", "另一"]
    # merged_from：本轮 loser 在前，winner 原有的其后，loser 继承的最旧
    assert result["merged_from"] == ["l1", "l2", "old", "x"]
    assert [entry["id"] for entry in entries] == ["w"]


# ---------------------------------------------------------------- A16 归档态异态
def test_a16_archive_state_mismatch_never_auto_merges():
    # 两条都是 auto：无自动合并，进候选提示，winner 指向活跃方
    sealed = _entry("a1", TEXTS["exact"][0], archived=True)
    active = _entry("a2", TEXTS["exact"][1], archived=False)
    plan = _plan([sealed, active])
    assert plan.merges == []
    assert len(plan.hints) == 1
    assert pick_winner([sealed, active]) == "a2"
    # 第三组：lesson 层同样输入 → 进候选提示且 winner 是活跃方（M13）
    sealed_lesson = _entry("l1", TEXTS["exact"][0], layer="lesson", archived=True)
    active_lesson = _entry("l2", TEXTS["exact"][1], layer="lesson", archived=False)
    assert should_hint_pair(sealed_lesson, active_lesson) is True
    assert pick_winner([sealed_lesson, active_lesson]) == "l2"


def test_a16_m7_sealed_manual_is_not_even_a_candidate():
    sealed_manual = _entry("m1", TEXTS["exact"][0], source="manual", archived=True)
    active_auto = _entry("a2", TEXTS["exact"][1], archived=False)
    assert pick_winner([sealed_manual, active_auto]) is None
    assert should_hint_pair(sealed_manual, active_auto) is False
    plan = _plan([sealed_manual, active_auto])
    assert plan.merges == [] and plan.hints == []


# ---------------------------------------------------------------- A17 计划确定性
def _mixed_library() -> list[dict]:
    return [
        _entry("a1", TEXTS["exact"][0], hits=2),
        _entry("a2", TEXTS["exact"][1], hits=1),
        _entry("a3", TEXTS["similar"][0]),
        _entry("a4", TEXTS["similar"][1]),
        _entry("a5", TEXTS["conflict"][0]),
        _entry("a6", TEXTS["conflict"][1]),
        _entry("a7", "我每天早上六点起床跑步", layer="lesson"),
    ]


def test_a17_plan_is_deterministic_and_inputs_are_explicit():
    entries = _mixed_library()
    first = _plan(entries)
    second = _plan(entries)
    assert first.merges == second.merges
    assert first.archives == second.archives
    assert first.hints == second.hints
    assert first.remaining_merges == second.remaining_merges
    assert first.rotation_after == second.rotation_after
    # 打乱输入顺序 → 结果相同（组排序 + id 兜底）
    shuffled = list(reversed(entries))
    third = _plan(shuffled)
    assert [op.winner for op in third.merges] == [op.winner for op in first.merges]
    assert [hint.key for hint in third.hints] == [hint.key for hint in first.hints]
    # 只换 decisions.ignored → 只有 hints 变，动作集一个字都不许变
    target = first.hints[0].key
    with_ignored = _plan(entries, decisions=Decisions(ignored=frozenset({target})))
    assert with_ignored.merges == first.merges
    assert with_ignored.archives == first.archives
    assert with_ignored.remaining_merges == first.remaining_merges
    assert [hint.key for hint in with_ignored.hints] != [hint.key for hint in first.hints]
    # 只换 rotation → 只有 hints 与 rotation_after 变
    rotation = HintRotation(round=5, shown={first.hints[0].key: 5})
    with_rotation = _plan(entries, rotation=rotation)
    assert with_rotation.merges == first.merges
    assert with_rotation.archives == first.archives
    assert with_rotation.remaining_merges == first.remaining_merges
    assert with_rotation.rotation_after.round == 6


# ---------------------------------------------------------------- A18 上限与剩余
def test_a18_merge_cap_and_remaining():
    entries = []
    for index in range(30):
        entries.append(_entry(f"a{index}_1", f"第{index}号精确重复的整句"))
        entries.append(_entry(f"a{index}_2", f"第{index}号精确重复的整句"))
    plan = _plan(entries)
    assert len(plan.merges) == 20
    assert plan.remaining_merges == 10


# ---------------------------------------------------------------- A19 winner 校验
def test_a19_bad_winner_is_rejected():
    module = pytest.importorskip("pet.chat.memory_dream")
    # manual 当 loser：不论 origin 都必须在第二段被否决
    manual = _entry("m1", TEXTS["exact"][0], source="manual")
    auto = _entry("a1", TEXTS["exact"][1], source="auto")
    bad = module.MergeOp(winner="a1", losers=("m1",), origin="user_confirmed",
                         score=1.0, pair_key="k",
                         expect=(module.entry_ref(manual), module.entry_ref(auto)))
    index = {"m1": manual, "a1": auto}
    assert module.verify_semantic(bad, index) == "manual"
    # 异态把封存方写成 winner 的组，pick_winner 不会产出它（防实现漂移）
    sealed = _entry("s1", TEXTS["exact"][0], archived=True)
    active = _entry("v1", TEXTS["exact"][1], archived=False)
    assert pick_winner([sealed, active]) != "s1"
    # build_plan 产出的每个 winner 都等于 pick_winner 的重算结果
    by_id = {entry["id"]: entry for entry in _mixed_library()}
    for op in _plan(_mixed_library()).merges:
        group = [by_id[entry_id] for entry_id in (op.winner, *op.losers)]
        assert pick_winner(group) == op.winner


# ---------------------------------------------------------------- A20/A21 重叠
def test_a20_one_id_only_in_one_merge():
    entries = [
        _entry("a1", TEXTS["exact"][0]),
        _entry("a2", TEXTS["exact"][1]),
        _entry("a3", TEXTS["exact"][0]),
        _entry("a4", TEXTS["similar"][0]),
        _entry("a5", TEXTS["similar"][1]),
    ]
    plan = _plan(entries)
    seen: set[str] = set()
    for op in plan.merges:
        members = {op.winner, *op.losers}
        assert not (members & seen)
        seen |= members
    # 提示对含 merge 成员 → 不出窗口
    for hint in plan.hints:
        assert hint.a not in seen and hint.b not in seen


def test_a21_overlap_matrix():
    # 1) ArchiveOp 目标 = merge 的 loser / winner → 丢弃该 ArchiveOp
    #    三个时间戳全给旧值：活跃时间口径是 max(last_hit_at, updated_at,
    #    created_at)（§11.1.1），只把前两个写成旧值而 created_at 留在近期，
    #    按 spec 就是"不算过期"——那正是 R2 要修的反例，不能拿来当封存样本。
    old = "2025-01-01T00:00:00+00:00"
    entries = [
        _entry("a1", TEXTS["exact"][0], hits=3, updated_at=old,
               created_at=old, last_hit_at=old),
        _entry("a2", TEXTS["exact"][1], hits=1, updated_at=old,
               created_at=old, last_hit_at=old),
    ]
    plan = _plan(entries)
    assert len(plan.merges) == 1
    assert plan.archives == []
    assert any(why == "overlap_merged" for _label, why in plan.skipped)
    # 2) 提示对含本轮封存目标 → 不出窗口
    stale = _entry("f1", "我住在城东的老小区里", updated_at=old,
                   created_at=old, last_hit_at=old)
    near = _entry("f2", "我住在城东的老小区", updated_at=_LATE, last_hit_at=_LATE)
    assert should_hint_pair(stale, near) is True
    plan2 = _plan([stale, near])
    assert [op.entry_id for op in plan2.archives] == ["f1"]
    assert plan2.hints == []


# ---------------------------------------------------------------- A22–A24 裁决
def test_a22_dismissed_hides_but_content_conflict_remains():
    a = _entry("a1", TEXTS["conflict"][0])
    b = _entry("a2", TEXTS["conflict"][1])
    key = conflict_key(a, b)
    dismissed = frozenset({key})
    assert content_conflict(a, b) is True
    assert should_show_conflict(a, b, now=NOW) is True
    assert should_show_conflict(a, b, now=NOW, dismissed=dismissed) is False
    assert detect_conflicts([a, b], now=NOW, dismissed=dismissed).pairs == ()
    assert conflict_ids([a], [a, b], now=NOW, dismissed=dismissed) == frozenset()


def test_a23_decision_auto_invalidated_by_content_change():
    a = _entry("a1", TEXTS["conflict"][0])
    b = _entry("a2", TEXTS["conflict"][1])
    key = conflict_key(a, b)
    changed = dict(b)
    changed["text"] = b["text"] + "，周末除外"
    assert conflict_key(a, changed) != key
    assert should_show_conflict(a, changed, now=NOW, dismissed=frozenset({key})) is True


def test_a24_conflict_key_stability_and_binding():
    a = _entry("a1", TEXTS["conflict"][0])
    b = _entry("a2", TEXTS["conflict"][1])
    assert conflict_key(a, b) == conflict_key(b, a)
    assert conflict_key(a, b) == conflict_key(dict(a), dict(b))
    mutated = dict(b)
    mutated["text"] = mutated["text"] + "呀"
    assert conflict_key(a, mutated) != conflict_key(a, b)
    # id 相同、文本不同 → key 不同
    twin = dict(a)
    twin["text"] = a["text"] + "呀"
    assert conflict_key(twin, b) != conflict_key(a, b)
    assert text_digest(a["text"]) == text_digest("  " + a["text"] + " ")


# ---------------------------------------------------------------- A25 裁决集合格式
def test_a25_decision_store_bounds_idempotence_and_format(tmp_path, caplog):
    from pet.chat.memory_dream import MAX_DECISIONS

    mem = ChatMemory(tmp_path / "memory.json")
    a = _entry("a1", TEXTS["conflict"][0])
    b = _entry("a2", TEXTS["conflict"][1])
    mem.path.write_text(json.dumps({"version": 1, "entries": [a, b]}), encoding="utf-8")
    key = conflict_key(a, b)
    pair = {"a": "a1", "b": "a2", "a_digest": text_digest(a["text"]),
            "b_digest": text_digest(b["text"])}
    assert mem.record_decision("dismissed", key, pair=pair, now=NOW) is True
    first = json.loads((mem.dream_dir / "dream-decisions.json").read_text(encoding="utf-8"))
    at_first = first["dismissed"][0]["at"]
    # 幂等：条数与 at 都不变
    assert mem.record_decision("dismissed", key, pair=pair, now=NOW) is True
    again = json.loads((mem.dream_dir / "dream-decisions.json").read_text(encoding="utf-8"))
    assert len(again["dismissed"]) == 1 and again["dismissed"][0]["at"] == at_first
    # 每条裁决行必须带齐六个字段
    for row in again["dismissed"] + again["ignored"]:
        assert set(row) == {"key", "a", "b", "a_digest", "b_digest", "at"}
    # 两个集合互不影响
    other = _entry("c1", TEXTS["similar"][0])
    other2 = _entry("c2", TEXTS["similar"][1])
    ignored_key = conflict_key(other, other2)
    assert mem.record_decision(
        "ignored", ignored_key,
        pair={"a": "c1", "b": "c2", "a_digest": text_digest(other["text"]),
              "b_digest": text_digest(other2["text"])}, now=NOW) is True
    decisions = mem.load_decisions()
    assert decisions.dismissed == frozenset({key})
    assert decisions.ignored == frozenset({ignored_key})
    assert MAX_DECISIONS == 500
    # 文件缺失/损坏 → 空集合 + 一条 warning
    (mem.dream_dir / "dream-decisions.json").write_text("{ not json", encoding="utf-8")
    caplog.clear()
    assert mem.load_decisions().is_empty() is True
    assert any("裁决" in record.message for record in caplog.records)


# ---------------------------------------------------------------- A26 冲突不落盘
_PAIR_POOL = "".join(dict.fromkeys(
    "天地玄黄宇宙洪荒日月盈昃辰宿列张寒来暑往秋收冬藏闰余成岁律吕调阳云腾致雨露结为霜"
    "金生丽水玉出昆冈剑号巨阙珠称夜光果珍李柰菜重芥姜海咸河淡鳞潜羽翔龙师火帝鸟官人皇"
    "始制文字乃服衣裳推位让国有虞陶唐吊民伐罪周发殷汤坐朝问道垂拱平章爱育黎首臣伏戎羌"
    "遐迩一体率宾归王鸣凤在竹白驹食场化被草木赖及万方盖此身发四大五常恭惟鞠养岂敢毁伤"
    "女慕贞洁男效才良知过必改得能莫忘罔谈彼短靡恃己长信使可复器欲难量墨悲丝染诗赞羔羊"
    "景行维贤克念作圣德建名立形端表正空谷传声虚堂习听祸因恶积福缘善庆尺璧非宝寸阴是竞"
))
_PAIR_FORBIDDEN = set("不没别勿无喜欢讨厌要能会吃开关想爱恨有需")


def _conflict_pairs(count: int = 25) -> list[tuple[dict, dict]]:
    """``count`` 对**互不重叠**的内容冲突（每对用互不相同的字短语做骨架）。

    对与对之间关键词零交集 ⟹ 跨对不会被判成冲突（B31-① 的样本前提）。
    """
    cleaned = [char for char in _PAIR_POOL if char not in _PAIR_FORBIDDEN]
    pairs = []
    for index in range(count):
        segment = "".join(cleaned[index * 8:(index + 1) * 8])
        assert len(segment) == 8, index
        pairs.append((
            _entry(f"a{index}", segment + "我喜欢", updated_at=_LATE),
            _entry(f"b{index}", segment + "我讨厌", updated_at=_LATE),
        ))
    return pairs


def test_a26_conflicts_are_never_persisted(tmp_path, monkeypatch):
    mem = ChatMemory(tmp_path / "memory.json")
    entries = [entry for pair in _conflict_pairs() for entry in pair]
    # 另加两条精确重复（更老的活跃时间）：让这次 run 有真实动作、从而写审计。
    entries += [_entry("z1", "完全重复的一句话内容", updated_at=_EARLY),
                _entry("z2", "完全重复的一句话内容", updated_at=_EARLY)]
    assert len(entries) == 52
    mem.path.write_text(json.dumps({"version": 1, "entries": entries}), encoding="utf-8")
    before_bytes = mem.path.read_bytes()
    writes: list[int] = []
    original_write = mem._write

    def counting_write(payload):
        writes.append(1)
        return original_write(payload)

    monkeypatch.setattr(mem, "_write", counting_write)
    scan = detect_conflicts(mem.load_raw(), now=NOW)
    # ① 25 对，没有"每轮 20 对"的上限（52 条库里扫描上限截到 50，截掉的正是
    #    那两条更老的重复条目，25 对仍在范围内）
    assert len(scan.pairs) == 25
    assert scan.coverage.per_layer["fact"] == (50, 52)
    # ② 连调 100 次结果逐字段相同（纯函数）
    first = scan.pairs
    for _ in range(100):
        assert detect_conflicts(mem.load_raw(), now=NOW).pairs == first
    # ③ 全程零写盘、memory.json 字节不变、.dream/ 不新增文件
    assert writes == []
    assert mem.path.read_bytes() == before_bytes
    assert not mem.dream_dir.exists()
    # ④ 跑一次完整 run：审计里没有 conflict 行，state 里没有冲突字段
    from pet.chat.memory_dream import run_once

    result = run_once(mem, config={}, now=NOW)
    assert result.ok is True
    assert result.committed.get("conflict") is None
    audit = (mem.dream_dir / "dream-audit.jsonl").read_text(encoding="utf-8")
    assert '"t": "conflict"' not in audit
    state = json.loads((mem.dream_dir / "dream-state.json").read_text(encoding="utf-8"))
    assert not any("conflict" in key for key in state)


# ---------------------------------------------------------------- A27 fact 封存判定
def test_a27_fact_archive_predicate():
    def at(days_ago: float, **kw) -> dict:
        stamp = (NOW - timedelta(days=days_ago)).isoformat()
        return _entry("f1", "我住在城东", created_at=stamp, updated_at=stamp, **kw)

    # 边界 >=：正好 120.0 天前 → 封存
    assert fact_should_archive(at(120.0), NOW) is True
    assert fact_should_archive(at(119.9), NOW) is False
    # hits 不是门槛：hits=0 但昨天刚被召回 → 不封存
    recalled = at(130, last_hit_at=(NOW - timedelta(days=1)).isoformat(), hits=0)
    assert fact_should_archive(recalled, NOW) is False
    # 活跃时间是三者**取最大**，不是"第一个可解析的"：last_hit_at 在 200 天前、
    # updated_at 是今天的条目，真实活跃时间是今天（取第一个值会误封它）
    reverse = _entry("f1", "我住在城东", created_at=_EARLY,
                     updated_at=NOW.isoformat(),
                     last_hit_at=(NOW - timedelta(days=200)).isoformat())
    assert fact_should_archive(reverse, NOW) is False
    # 三个时间戳全缺 → 不封存（宁可留着）
    assert fact_should_archive({"id": "x", "text": "t", "layer": "fact",
                                "source": "auto"}, NOW) is False
    # manual → 不封存；已 archived → 不产生动作
    assert fact_should_archive(at(200, source="manual"), NOW) is False
    assert fact_should_archive(at(200, archived=True), NOW) is False
    # 其它层 → 不产出 stale_fact
    for layer in ("lesson", "user", "topic"):
        assert fact_should_archive(at(900, layer=layer), NOW) is False


# ---------------------------------------------------------------- A28 全组合表
#: 表一（冲突显示）+ 表二（合并与候选提示）的 28 行，参数 id 即行号。
#: 每行：层（a/b）、manual（a/b）、归档态（a/b）、文本关系、
#: 以及四个谓词 + 计划动作 + winner 的期望值。
TABLE = [
    # 表一：CF1–CF3（rel == "conflict"）
    ("CF1", dict(layer="fact", manual=(0, 0), archived=(False, False), rel="conflict",
                 expect=dict(rel="conflict", content=True, show=True, hint=False,
                             merges=0, hints=0, winner="a1"))),
    ("CF2", dict(layer="fact", manual=(0, 0), archived=(True, False), rel="conflict",
                 expect=dict(rel="conflict", content=True, show=False, hint=False,
                             merges=0, hints=0, winner="a2"))),
    ("CF3", dict(layer=("fact", "lesson"), manual=(0, 0), archived=(False, False),
                 rel="exact",
                 expect=dict(rel="none", content=False, show=False, hint=False,
                             merges=0, hints=0, winner="a1"))),
    # 表二：M1–M25
    ("M1", dict(layer="fact", manual=(0, 0), archived=(False, False), rel="exact",
                expect=dict(rel="exact", content=False, show=False, hint=False,
                            merges=1, hints=0, winner="a1"))),
    ("M2", dict(layer="fact", manual=(0, 0), archived=(True, False), rel="exact",
                expect=dict(rel="exact", content=False, show=False, hint=True,
                            merges=0, hints=1, winner="a2"))),
    ("M3", dict(layer="fact", manual=(0, 0), archived=(False, False), rel="similar",
                expect=dict(rel="similar", content=False, show=False, hint=True,
                            merges=0, hints=1, winner="a1"))),
    ("M4", dict(layer="fact", manual=(0, 0), archived=(True, False), rel="similar",
                expect=dict(rel="similar", content=False, show=False, hint=True,
                            merges=0, hints=1, winner="a2"))),
    ("M5", dict(layer="fact", manual=(1, 0), archived=(False, False), rel="exact",
                expect=dict(rel="exact", content=False, show=False, hint=False,
                            merges=1, hints=0, winner="a1"))),
    ("M6", dict(layer="fact", manual=(1, 0), archived=(False, True), rel="exact",
                expect=dict(rel="exact", content=False, show=False, hint=True,
                            merges=0, hints=1, winner="a1"))),
    ("M7", dict(layer="fact", manual=(1, 0), archived=(True, False), rel="exact",
                expect=dict(rel="exact", content=False, show=False, hint=False,
                            merges=0, hints=0, winner=None))),
    ("M8", dict(layer="fact", manual=(1, 0), archived=(False, False), rel="similar",
                expect=dict(rel="similar", content=False, show=False, hint=True,
                            merges=0, hints=1, winner="a1"))),
    ("M9", dict(layer="fact", manual=(1, 0), archived=(False, True), rel="similar",
                expect=dict(rel="similar", content=False, show=False, hint=True,
                            merges=0, hints=1, winner="a1"))),
    ("M10", dict(layer="fact", manual=(1, 0), archived=(True, False), rel="similar",
                 expect=dict(rel="similar", content=False, show=False, hint=False,
                             merges=0, hints=0, winner=None))),
    ("M11", dict(layer="fact", manual=(1, 1), archived=(False, False), rel="exact",
                 expect=dict(rel="exact", content=False, show=False, hint=False,
                             merges=0, hints=0, winner=None))),
    ("M12", dict(layer="lesson", manual=(0, 0), archived=(False, False), rel="exact",
                 expect=dict(rel="exact", content=False, show=False, hint=False,
                             merges=0, hints=0, winner="a1"))),
    ("M13", dict(layer="lesson", manual=(0, 0), archived=(True, False), rel="exact",
                 expect=dict(rel="exact", content=False, show=False, hint=True,
                             merges=0, hints=1, winner="a2"))),
    ("M14", dict(layer="lesson", manual=(0, 0), archived=(False, False), rel="similar",
                 expect=dict(rel="similar", content=False, show=False, hint=True,
                             merges=0, hints=1, winner="a1"))),
    ("M15", dict(layer="lesson", manual=(0, 0), archived=(True, False), rel="similar",
                 expect=dict(rel="similar", content=False, show=False, hint=True,
                             merges=0, hints=1, winner="a2"))),
    ("M16", dict(layer="lesson", manual=(1, 0), archived=(False, False), rel="exact",
                 expect=dict(rel="exact", content=False, show=False, hint=False,
                             merges=0, hints=0, winner="a1"))),
    ("M17", dict(layer="lesson", manual=(1, 0), archived=(False, True), rel="exact",
                 expect=dict(rel="exact", content=False, show=False, hint=True,
                             merges=0, hints=1, winner="a1"))),
    ("M18", dict(layer="lesson", manual=(1, 0), archived=(True, False), rel="exact",
                 expect=dict(rel="exact", content=False, show=False, hint=False,
                             merges=0, hints=0, winner=None))),
    ("M19", dict(layer="lesson", manual=(1, 0), archived=(False, False), rel="similar",
                 expect=dict(rel="similar", content=False, show=False, hint=True,
                             merges=0, hints=1, winner="a1"))),
    ("M20", dict(layer="lesson", manual=(1, 0), archived=(False, True), rel="similar",
                 expect=dict(rel="similar", content=False, show=False, hint=True,
                             merges=0, hints=1, winner="a1"))),
    ("M21", dict(layer="lesson", manual=(1, 0), archived=(True, False), rel="similar",
                 expect=dict(rel="similar", content=False, show=False, hint=False,
                             merges=0, hints=0, winner=None))),
    ("M22", dict(layer="lesson", manual=(1, 1), archived=(False, False), rel="similar",
                 expect=dict(rel="similar", content=False, show=False, hint=False,
                             merges=0, hints=0, winner=None))),
    ("M23", dict(layer="user", manual=(0, 0), archived=(False, False), rel="similar",
                 expect=dict(rel="similar", content=False, show=False, hint=False,
                             merges=0, hints=0, winner="a1"))),
    ("M24", dict(layer=("fact", "lesson"), manual=(0, 0), archived=(False, False),
                 rel="similar",
                 expect=dict(rel="none", content=False, show=False, hint=False,
                             merges=0, hints=0, winner="a1"))),
    ("M25", dict(layer="fact", manual=(0, 0), archived=(False, False), rel="none",
                 expect=dict(rel="none", content=False, show=False, hint=False,
                             merges=0, hints=0, winner="a1"))),
]

_TABLE_IDS = [row[0] for row in TABLE]


def test_a28_table_row_count_is_28():
    assert len(TABLE) == 28
    assert len(set(_TABLE_IDS)) == 28
    assert set(_TABLE_IDS) == {
        "CF1", "CF2", "CF3", *{f"M{index}" for index in range(1, 26)}}


@pytest.mark.parametrize("row_id,spec", TABLE, ids=_TABLE_IDS)
def test_a28_full_combination_table(row_id, spec):
    """先断言四个谓词，再断言 build_plan 的动作与 winner（唯一裁决策源机检）。"""
    layers = spec["layer"]
    layer_a, layer_b = (layers, layers) if isinstance(layers, str) else layers
    manual_a, manual_b = spec["manual"]
    archived_a, archived_b = spec["archived"]
    text_a, text_b = TEXTS[spec["rel"]]
    a = _entry("a1", text_a, layer=layer_a,
               source="manual" if manual_a else "auto", archived=archived_a, hits=2)
    b = _entry("a2", text_b, layer=layer_b,
               source="manual" if manual_b else "auto", archived=archived_b, hits=1)
    expect = spec["expect"]

    assert rel(a, b) == expect["rel"], row_id
    assert content_conflict(a, b) is expect["content"], row_id
    assert should_show_conflict(a, b, now=NOW) is expect["show"], row_id
    assert should_hint_pair(a, b) is expect["hint"], row_id

    plan = _plan([a, b])
    assert len(plan.merges) == expect["merges"], row_id
    assert len(plan.hints) == expect["hints"], row_id
    if expect["merges"]:
        assert plan.merges[0].origin == "exact"
    winner = pick_winner([a, b])
    assert winner == expect["winner"], row_id


# ---------------------------------------------------------------- A29 冲突优先
def test_a29_conflict_beats_candidate_regardless_of_state():
    a = _entry("a1", TEXTS["conflict"][0])
    b = _entry("a2", TEXTS["conflict"][1])
    assert keyword_jaccard(keyword_set(a), keyword_set(b)) >= 0.6
    assert rel(a, b) == "conflict"
    assert should_hint_pair(a, b) is False
    # 与状态无关：改 archived / dismissal 都不改变分类
    sealed = dict(b, archived=True)
    assert rel(a, sealed) == "conflict"
    assert should_hint_pair(a, sealed) is False
    assert _plan([a, b]).hints == []


# ---------------------------------------------------------------- A30/A31 裁决生效
def test_a30_dismissed_full_chain_in_pure_layer():
    a = _entry("a1", TEXTS["conflict"][0], layer="user")
    b = _entry("a2", TEXTS["conflict"][1], layer="user")
    key = conflict_key(a, b)
    assert conflict_ids([a], [a, b], now=NOW) == frozenset({"a1", "a2"})
    dismissed = frozenset({key})
    assert conflict_ids([a], [a, b], now=NOW, dismissed=dismissed) == frozenset()
    from pet.chat.memory_recall import CONFLICT_HINT, render_user_snapshot

    text_with = render_user_snapshot([a, b], now=NOW)
    text_without = render_user_snapshot([a, b], now=NOW, dismissed=dismissed)
    assert CONFLICT_HINT in text_with
    assert CONFLICT_HINT not in text_without


def test_a31_ignored_blocks_hint_and_text_change_revives_it():
    from pet.chat.memory_dream import remaining_for

    a = _entry("a1", TEXTS["similar"][0])
    b = _entry("a2", TEXTS["similar"][1])
    key = conflict_key(a, b)
    plan = _plan([a, b], decisions=Decisions(ignored=frozenset({key})))
    assert plan.hints == []
    assert remaining_for(plan.remaining_merges, []) == plan.remaining_merges
    # 文本一改 → key 变 → 重新提示
    changed = dict(b, text=b["text"] + "呀")
    assert conflict_key(a, changed) != key
    assert should_hint_pair(a, changed) is True


# ---------------------------------------------------------------- A32 候选全集与轮换
_SKELETON = "我们每个周末都会一起去城市公园旁边那家很有名的川菜馆聚餐然后散步聊很久"
_TOKENS = [f"{'甲乙丙丁戊己庚辛壬癸'[index % 10]}{'春夏秋冬东南西北中'[index // 10]}"
           for index in range(50)]


def _wide_library(count: int = 50) -> list[dict]:
    return [_entry(f"x{index:02d}", _SKELETON + _TOKENS[index])
            for index in range(count)]


def test_a32_candidate_universe_is_full_and_window_rotates():
    entries = _wide_library()
    pairs_total = 50 * 49 // 2
    assert pairs_total == 1225
    # ① 候选全集：谓词通过的对数 == 1225，计划里没有第二层截断
    plan = _plan(entries)
    assert plan.coverage.truncated is False
    assert len(plan.hints) == MAX_HINTS_PER_RUN
    scores = [keyword_jaccard(keyword_set(left), keyword_set(right))
              for index, left in enumerate(entries) for right in entries[index + 1:]]
    assert min(scores) >= 0.6
    # ② 过滤先于窗口：给排序最前的 20 对写 ignored → 这 20 个 key 一个都不在窗口里
    first_keys = [hint.key for hint in plan.hints]
    second = _plan(entries, decisions=Decisions(ignored=frozenset(first_keys)))
    assert not (set(first_keys) & {hint.key for hint in second.hints})
    assert len(second.hints) == MAX_HINTS_PER_RUN
    # ③/④ 可达性：62 轮窗口并集 == 1225，且按真实算法断言新增/更新键
    assert -(-pairs_total // MAX_HINTS_PER_RUN) == 62
    rotation = HintRotation()
    seen: set[str] = set()
    new_counts: list[int] = []
    for _round in range(62):
        round_plan = _plan(entries, rotation=rotation)
        keys = [hint.key for hint in round_plan.hints]
        assert round_plan.rotation_after.round == rotation.round + 1
        new_counts.append(len(set(keys) - seen))
        seen |= set(keys)
        rotation = round_plan.rotation_after
    assert len(seen) == 1225
    assert new_counts[:61] == [20] * 61
    assert new_counts[61] == 5            # 最后一轮 5 条新增 + 15 条最早展示过的
    assert len(rotation.shown) == 1225
    # ⑤ 只换 rotation 时动作集不变（A17 的后半条在此重复一次）
    other = _plan(entries, rotation=HintRotation(round=3, shown={}))
    assert [op.winner for op in other.merges] == [op.winner for op in plan.merges]
    assert other.remaining_merges == plan.remaining_merges


def test_a32_capacity_exhaustion_degrades_reachability(monkeypatch):
    module = pytest.importorskip("pet.chat.memory_dream")
    monkeypatch.setattr(module, "MAX_HINT_HISTORY", 25)
    entries = _wide_library()
    rotation = HintRotation()
    covered: set[str] = set()
    growth: list[int] = []
    for _round in range(8):
        plan = _plan(entries, rotation=rotation)
        keys = {hint.key for hint in plan.hints}
        growth.append(len(covered | keys) - len(covered))
        covered |= keys
        rotation = plan.rotation_after
    assert len(covered) < 1225                     # 容量不足 → 覆盖不完整
    assert len(rotation.shown) <= 25
    # 饱和之后窗口全部落在已覆盖集合里（不再增长）——不许断言"新增为 0"
    assert growth[-3:] == [0, 0, 0]


# ---------------------------------------------------------------- A33 扫描上限
def test_a33_scan_scope_cap_and_reporting():
    entries = []
    for index in range(78):
        stamp = (NOW - timedelta(days=index)).isoformat()
        entries.append(_entry(f"f{index:02d}", f"我住在城东第{index}号小区",
                              updated_at=stamp, last_hit_at=stamp))
    for index in range(10):
        stamp = (NOW - timedelta(days=index)).isoformat()
        entries.append(_entry(f"u{index:02d}", f"我喜欢喝茶{index}",
                              layer="user", updated_at=stamp, last_hit_at=stamp))
    scanned, coverage = scan_scope(entries)
    assert coverage.per_layer["fact"] == (50, 78)
    assert coverage.per_layer["user"] == (10, 10)
    assert coverage.truncated is True
    # 入选的 50 条恰是按 (-last_activity, id) 排序的前 50
    expected = {f"f{index:02d}" for index in range(50)}
    assert {item for item in scanned if item.startswith("f")} == expected
    # 被截掉的条目 vs 范围内的条目：内容冲突也不产出（被上报的能力上限）
    outside = entries[60]
    inside = entries[0]
    assert content_conflict(inside, outside) is True
    assert len({pair.a for pair in detect_conflicts(entries, now=NOW).pairs}
               & {"f60", "f61"}) == 0
    # ④ 反证：把该层降到 50 条以内 → 不再截断
    small = entries[:50]
    _scanned_small, coverage_small = scan_scope(small)
    assert coverage_small.per_layer["fact"] == (50, 50)
    assert coverage_small.truncated is False
    # ⑤ 线性阶段不受上限影响：60 条同文本 fact 仍并成一组
    dupes = [_entry(f"d{index:02d}", "完全一样的一句话") for index in range(60)]
    plan = _plan(dupes)
    assert len(plan.merges) == 1
    assert len(plan.merges[0].losers) == 59


def test_a33_len_ratio_guard_rejects_containment():
    from pet.chat.memory_recall import length_ratio

    base = "我们每个周末都会一起去城市公园旁边那家很有名的川菜馆聚餐然后散步"
    longer = base + "，吃完饭之后还要去附近的咖啡店坐一会儿，然后再沿着河边慢慢走回家，最近完全不吃辣了"
    a = _entry("a1", base)
    b = _entry("a2", longer)
    # 关键词在 48 上限内大量重合，差异信号（否定）也成立——唯一挡住它的就是长度比
    assert keyword_jaccard(keyword_set(a), keyword_set(b)) >= CONFLICT_OVERLAP
    assert length_ratio(a, b) < LEN_RATIO_MIN
    assert content_conflict(a, b) is False
