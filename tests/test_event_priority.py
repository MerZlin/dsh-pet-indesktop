# -*- coding: utf-8 -*-
"""跨来源事件四档优先级仲裁：判据 + 语义表 + 队列行为。

对应缺口：多来源事件（聊天 / harness / 任务 / 桌宠镜像）没有统一仲裁，产品里只有
`assistant_mirror.PRIORITY_*` 那一套**动画**优先级。本文件钉住
`pet/agent_link/event_priority.py` 的四档：

1. 四档各至少一条正向判据（判据只看事件的 method/subject）；
2. 两维合起来才成立的那几处（turn / mirror 命名空间），单看任一维都会读错档；
3. 边界一：**不可合并的档被误合并要红**（①②同 subject 也必须各自成条、保序）；
4. 边界二：**未知事件不许默认成最高档**（判不出来就是 None + 明确拒收）；
5. 与三档动画优先级的关系：取值 0/1/2 一字未改，本模块不持有它们。
"""

from __future__ import annotations

import pytest

import pet.agent_link.assistant_mirror as assistant_mirror
from pet.agent_link import event_priority as ep
from pet.agent_link.event_priority import (
    TIER_LIGHT,
    TIER_PRESENTATION,
    TIER_SAFE_POINT,
    TIER_URGENT,
    TIERS,
)


# ---------------------------------------------------------------- 夹具
def _queue():
    return ep.EventPriorityQueue(clock=lambda: 0.0)


# ---------------------------------------------------------------- ① 正向判据
@pytest.mark.parametrize("method,subject", [
    ("harness.cancel", ""),
    ("cancel.resolution", ""),
    ("turn.cancelled", ""),
    ("event", "turn.terminated"),
    ("event", "turn.stopped"),
    ("turn.state", "stopped"),
])
def test_urgent_receipts_are_classified_urgent(method, subject):
    """① 取消/终止回执：方法名或 subject 一维说出来就算。"""
    verdict = ep.classify(method, subject)
    assert verdict.tier == TIER_URGENT
    assert verdict.why, "命中的规则必须留下理由，报告要能复述"


# ---------------------------------------------------------------- ② 正向判据
@pytest.mark.parametrize("method,subject", [
    ("event", "tool.result"),
    ("tool.result", ""),
    ("approval.request", ""),
    ("event", "state.transition"),
    ("event", "question.request"),
    ("turn.state", "tool.result"),
])
def test_tool_results_and_state_transitions_are_safe_point(method, subject):
    """② 工具结果 / 状态迁移 / 审批与提问。"""
    assert ep.classify(method, subject).tier == TIER_SAFE_POINT


# ---------------------------------------------------------------- ③ 正向判据
@pytest.mark.parametrize("method,subject", [
    ("event", "progress"),
    ("progress.update", ""),
    ("event", "tokens"),
    ("turn.state", "progress"),
    ("heartbeat", ""),
])
def test_progress_readings_are_light(method, subject):
    """③ 进度/计数/用量读数。"""
    assert ep.classify(method, subject).tier == TIER_LIGHT


# ---------------------------------------------------------------- ④ 正向判据
@pytest.mark.parametrize("method,subject", [
    ("mirror.state", "working"),
    ("pet.anim", ""),
    ("event", "anim"),
    ("chat.delta", ""),
    ("event", "idle"),
])
def test_animation_and_ambient_state_are_presentation(method, subject):
    """④ 动画/环境态/流式文本。"""
    assert ep.classify(method, subject).tier == TIER_PRESENTATION


# ---------------------------------------------------------------- 档位语义表
def test_the_four_tiers_carry_the_declared_semantics():
    """四档的语义表自身要自洽，且与「谁可以顶掉谁」双向一致。"""
    assert set(TIERS) == {TIER_URGENT, TIER_SAFE_POINT, TIER_LIGHT, TIER_PRESENTATION}
    assert len(TIERS) == 4

    for tier in TIERS:
        rule = ep.TIER_RULES[tier]
        assert rule.tier == tier
        assert rule.label and rule.summary, f"{tier} 必须有一句人话"
        assert rule.delivery in (
            ep.DELIVERY_IMMEDIATE, ep.DELIVERY_SAFE_POINT, ep.DELIVERY_WINDOW)

    # ①②：不合并、不可丢、保序；③④：合并、可丢、不保序。
    for tier in (TIER_URGENT, TIER_SAFE_POINT):
        assert ep.mergeable(tier) is False
        assert ep.droppable(tier) is False
        assert ep.keeps_order(tier) is True
    for tier in (TIER_LIGHT, TIER_PRESENTATION):
        assert ep.mergeable(tier) is True
        assert ep.droppable(tier) is True
        assert ep.keeps_order(tier) is False
        assert ep.TIER_RULES[tier].window_s > 0

    # ①立刻、②安全点、③④窗口。
    assert ep.TIER_RULES[TIER_URGENT].delivery == ep.DELIVERY_IMMEDIATE
    assert ep.TIER_RULES[TIER_SAFE_POINT].delivery == ep.DELIVERY_SAFE_POINT
    assert ep.TIER_RULES[TIER_LIGHT].delivery == ep.DELIVERY_WINDOW
    assert ep.TIER_RULES[TIER_PRESENTATION].delivery == ep.DELIVERY_WINDOW

    # ④ 谁也顶不动；① 不可被任何人顶掉（同档不算顶掉）。
    assert ep.TIER_RULES[TIER_PRESENTATION].preempts == frozenset()
    for tier in TIERS:
        assert ep.may_preempt(tier, TIER_URGENT) is False

    # 声明与函数两个方向一致：表里写着能顶 ⇒ 函数为真，反之亦然。
    for incoming in TIERS:
        for pending in TIERS:
            declared = pending in ep.TIER_RULES[incoming].preempts
            assert ep.may_preempt(incoming, pending) is declared


# ---------------------------------------------------------------- 两维
def test_the_turn_namespace_is_decided_by_method_and_subject_together():
    """同一个 ``turn.state``，三种 subject 三个档——单看任一维都会读错。"""
    assert ep.classify("turn.state", "stopped").tier == TIER_URGENT
    assert ep.classify("turn.state", "progress").tier == TIER_LIGHT
    assert ep.classify("turn.state", "tool.result").tier == TIER_SAFE_POINT
    assert ep.classify("turn.state", "").tier == TIER_SAFE_POINT


def test_mirror_stop_is_presentation_not_a_cancel_receipt():
    """同一个 ``stopped``：镜像那边是回待机（④），真回执在 harness 那边（①）。"""
    mirror = ep.classify("mirror.state", "stopped")
    receipt = ep.classify("event", "turn.stopped")
    assert mirror.tier == TIER_PRESENTATION
    assert receipt.tier == TIER_URGENT
    assert mirror.tier != receipt.tier


def test_subject_may_ride_inside_json_rpc_params():
    """信封方法（``event``）允许把 subject 写在 params 里。"""
    assert ep.classify_event(
        {"method": "event", "params": {"subject": "tool.result"}}).tier == TIER_SAFE_POINT
    # 统一事件协议把方法名写在 event 上：那一维按 method 对待。
    assert ep.classify_event({"event": "cancel.resolution"}).tier == TIER_URGENT


# ---------------------------------------------------------------- 边界一：不可合并
def test_two_urgent_receipts_of_the_same_subject_are_never_merged():
    """① 同 subject、同内容的两条回执也必须各自成条（按 subject 合并就红）。"""
    queue = _queue()
    first = queue.submit_fields("event", "turn.stopped", payload="a", now=0.0)
    second = queue.submit_fields("event", "turn.stopped", payload="b", now=0.01)
    assert first.outcome == ep.OUTCOME_QUEUED
    assert second.outcome == ep.OUTCOME_QUEUED

    assert queue.pending()[TIER_URGENT] == 2
    drained = queue.drain(now=0.02)
    assert [entry.tier for entry in drained] == [TIER_URGENT, TIER_URGENT]
    assert [entry.count for entry in drained] == [1, 1]
    assert [entry.payload for entry in drained] == ["a", "b"]

    stats = queue.stats()
    assert stats["merged"] == 0
    assert stats["dropped_by_tier"][TIER_URGENT] == 0


def test_safe_point_events_keep_their_order_and_are_never_merged():
    """② 一批工具结果：条数不减、先后不乱。"""
    queue = _queue()
    for payload in ("open", "read", "write"):
        assert queue.submit_fields("event", "tool.result", payload=payload,
                                   now=0.0).outcome == ep.OUTCOME_QUEUED

    # 非安全点：一条都不出（②等安全点）。
    assert queue.drain(now=0.1) == []
    drained = queue.drain(now=0.1, at_safe_point=True)
    assert [entry.payload for entry in drained] == ["open", "read", "write"]
    assert queue.stats()["merged"] == 0


def test_urgent_leaves_without_a_safe_point():
    """①不等安全点：立刻就能出去。"""
    queue = _queue()
    queue.submit_fields("harness.cancel", "", payload="stop-now", now=0.0)
    drained = queue.drain(now=0.0)
    assert len(drained) == 1
    assert drained[0].tier == TIER_URGENT


def test_two_progress_readings_do_merge_keeping_the_newest():
    """反证：③ 同 subject 就是合并（否则上面两条"不许合并"的用例没有对照）。"""
    queue = _queue()
    queue.submit_fields("event", "progress", payload="10%", now=0.0)
    second = queue.submit_fields("event", "progress", payload="40%", now=0.1)
    assert second.outcome == ep.OUTCOME_MERGED
    assert queue.pending()[TIER_LIGHT] == 1

    drained = queue.drain(now=0.3)
    assert len(drained) == 1
    assert drained[0].count == 2
    assert drained[0].payload == "40%"
    assert queue.stats()["merged"] == 1


def test_presentation_merges_inside_the_window_and_replaces_after_it():
    queue = _queue()
    queue.submit_fields("mirror.state", "working", payload="忙", now=0.0)
    assert queue.drain(now=1.0) == []          # 窗口未到：合并不等于立刻出队
    queue.submit_fields("mirror.state", "working", payload="还在忙", now=1.0)
    merged = queue.drain(now=ep.PRESENTATION_WINDOW_S + 0.1)
    assert len(merged) == 1
    assert merged[0].count == 2
    assert merged[0].payload == "还在忙"

    # 窗口外的旧值 = "最旧那条"，被丢弃（③④ 可丢最旧）。
    queue.submit_fields("event", "progress", payload="old", now=0.0)
    queue.submit_fields("event", "progress", payload="new", now=ep.LIGHT_WINDOW_S + 1.0)
    assert queue.stats()["dropped_by_tier"][TIER_LIGHT] == 1
    assert queue.pending()[TIER_LIGHT] == 1


def test_a_stale_presentation_slot_is_evicted_by_a_real_receipt():
    """同 subject：真正的停止回执逐出镜像那条待发的"回待机"。"""
    queue = _queue()
    queue.submit_fields("mirror.state", "stopped", payload="mirror-idle", now=0.0)
    assert queue.pending()[TIER_PRESENTATION] == 1

    result = queue.submit_fields("event", "stopped", payload="real-receipt", now=0.1)
    assert result.tier == TIER_URGENT
    assert result.evicted_tier == TIER_PRESENTATION
    assert queue.pending()[TIER_PRESENTATION] == 0
    assert queue.stats()["dropped_by_tier"][TIER_PRESENTATION] == 1


def test_nothing_evicts_a_pending_safe_point_event():
    """②不可丢：④ 同 subject 也挤不掉它（只能排在它后面）。"""
    queue = _queue()
    queue.submit_fields("tool.result", "", payload="result", now=0.0)
    queue.submit_fields("mirror.state", "tool.result", payload="anim", now=0.1)
    assert queue.pending()[TIER_SAFE_POINT] == 1
    assert queue.stats()["dropped_by_tier"][TIER_SAFE_POINT] == 0

    drained = queue.drain(now=0.2, at_safe_point=True)
    assert [entry.tier for entry in drained] == [TIER_SAFE_POINT, TIER_PRESENTATION]


# ---------------------------------------------------------------- 边界二：未知
@pytest.mark.parametrize("method,subject", [
    ("foo.bar", "baz"),
    ("whatever", ""),
    ("event", ""),          # 信封方法没有 subject：判不出来，不猜
    ("event", None),
    (None, None),           # 两维都空
])
def test_unclassified_events_are_never_given_a_tier(method, subject):
    verdict = ep.classify(method, subject)
    assert verdict.tier != TIER_URGENT
    assert verdict.tier is None
    assert verdict.reason in (ep.REASON_UNKNOWN_EVENT, ep.REASON_MISSING_FIELDS)


def test_one_dimension_alone_can_still_be_declared_a_match():
    """反证：单维命中是**已声明**的判据，不是"默认成最高档"。

    只有 subject ``cancel`` 时落 ①，是因为 :data:`ep.RULES` 里有一条明写了它；
    这与"判不出来就默认最高档"是两件事——判不出来的那些见上一条用例（``None``）。
    """
    verdict = ep.classify("", "cancel")
    assert verdict.tier == TIER_URGENT
    assert verdict.why


def test_a_missing_method_and_subject_says_so():
    assert ep.classify("", "").reason == ep.REASON_MISSING_FIELDS
    assert ep.classify_event({}).reason == ep.REASON_MISSING_FIELDS
    assert ep.classify("unknown.method", "").reason == ep.REASON_UNKNOWN_EVENT


def test_unknown_events_are_refused_visibly_and_never_enter_a_lane():
    queue = _queue()
    result = queue.submit({"method": "foo.bar", "subject": "baz"}, now=0.0)
    assert result.accepted is False
    assert result.tier is None
    assert result.outcome == ep.OUTCOME_REFUSED
    assert result.reason == ep.REASON_UNKNOWN_EVENT

    assert queue.pending() == {tier: 0 for tier in TIERS}
    assert queue.drain(now=0.0) == []
    stats = queue.stats()
    assert stats["refused"] == 1
    assert stats["accepted"] == 0
    assert stats["reasons"][ep.REASON_UNKNOWN_EVENT] == 1
    assert set(stats["reasons"]) == ep.SUBMIT_REASONS


def test_an_unknown_event_cannot_displace_a_pending_urgent():
    """边界二的要害：未知事件不但不进档，也不能把①挤出去。"""
    queue = _queue()
    queue.submit_fields("harness.cancel", "", payload="receipt", now=0.0)
    refused = queue.submit({"method": "???", "subject": "???"}, now=0.1)
    assert refused.accepted is False
    assert queue.pending()[TIER_URGENT] == 1
    drained = queue.drain(now=0.2)
    assert [entry.payload for entry in drained] == ["receipt"]


# ---------------------------------------------------------------- 自报无效
def test_caller_reported_priority_and_tier_are_ignored():
    """判据只认 method/subject：事件里自报的 priority/tier 一个都不读。"""
    escalated = {
        "method": "mirror.state",
        "subject": "working",
        "priority": assistant_mirror.PRIORITY_SALIENT,
        "tier": TIER_URGENT,
        "urgency": "emergency",
    }
    assert ep.classify_event(escalated).tier == TIER_PRESENTATION

    queue = _queue()
    assert queue.submit(escalated, now=0.0).tier == TIER_PRESENTATION


def test_the_three_animation_priorities_are_untouched():
    """三档动画优先级的取值一字未改，且本模块不持有它们（两个轴不绑死）。"""
    assert (assistant_mirror.PRIORITY_AMBIENT,
            assistant_mirror.PRIORITY_RESULT,
            assistant_mirror.PRIORITY_SALIENT) == (0, 1, 2)
    assert [name for name in vars(ep) if name.startswith("PRIORITY_")] == []


# ---------------------------------------------------------------- 队列读数
def test_a_mixed_batch_keeps_the_four_lane_order():
    """一次混合入队：非安全点只有①出；安全点上②在前、③在后。"""
    queue = _queue()
    queue.submit_fields("event", "progress", payload="p", now=0.0)
    queue.submit_fields("event", "tool.result", payload="t", now=0.0)
    queue.submit_fields("harness.cancel", "", payload="c", now=0.0)

    assert [entry.payload for entry in queue.drain(now=0.0)] == ["c"]

    both = queue.drain(now=0.1, at_safe_point=True)
    assert [entry.tier for entry in both] == [TIER_SAFE_POINT, TIER_LIGHT]
    assert queue.stats()["pending"] == {tier: 0 for tier in TIERS}


def test_stats_keep_a_fixed_key_set_and_reset_clears_it():
    queue = _queue()
    keys = set(queue.stats())
    queue.submit_fields("event", "progress", payload="p", now=0.0)
    queue.submit_fields("event", "progress", payload="p2", now=0.1)
    queue.submit({"method": "nope"}, now=0.1)
    assert set(queue.stats()) == keys

    queue.reset()
    stats = queue.stats()
    assert stats["submitted"] == 0
    assert stats["accepted"] == 0
    assert stats["merged"] == 0
    assert stats["pending"] == {tier: 0 for tier in TIERS}
    assert stats["reasons"] == {code: 0 for code in ep.SUBMIT_REASONS}


def test_an_undrained_urgent_lane_refuses_instead_of_dropping(monkeypatch):
    """内存闸门：宁可拒收（可见）也不许静默丢掉一条回执。"""
    monkeypatch.setattr(ep, "MAX_URGENT_LANE", 2)
    queue = _queue()
    assert queue.submit_fields("harness.cancel", "", payload="a", now=0.0).accepted
    assert queue.submit_fields("harness.cancel", "", payload="b", now=0.0).accepted
    overflow = queue.submit_fields("harness.cancel", "", payload="c", now=0.0)

    assert overflow.accepted is False
    assert overflow.reason == ep.REASON_LANE_FULL
    assert queue.pending()[TIER_URGENT] == 2
    assert [entry.payload for entry in queue.drain(now=0.0)] == ["a", "b"]
