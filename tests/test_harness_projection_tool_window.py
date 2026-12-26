# -*- coding: utf-8 -*-
"""H0-F07：展示窗口不许改写业务事实（`pet.assistant.harness_projection`）。

缺陷原文（`evidence/45/H0-A3-MATRIX-AUDIT-2026-11-15.md::F07`）：超过 64 条工具行时
最早的 slot 被删掉，而"还没人核对的未知操作"、"已核对记录"、"结论行的计数"三件业务
事实**都是从剩下的那 64 条算出来的** ⇒ 早期未知操作 + 64 条后续操作可以在界面上
整条消失，`can_continue` 于是由「已被裁掉的事实集合」放行。这不是界面好不好看，
是**核对门失真**：结果未知的写操作没人核对过，界面却说"可以继续"。

修法必须是「事实集合与展示窗口分离」：pending/reconcile/计数从**完整**权威状态算，
只裁 `tools` 这一份展示窗口，并且把"共 N 条，展示最近 M 条"如实说出来。

验收覆盖（总账 F07 验收列）：第 1 / 64 / 65 / 129 条未知操作。
"""

from __future__ import annotations

import pytest

from pet.assistant import harness_projection as proj

#: 总账点名的四个位置：窗口内第一条、窗口内最后一条、窗口外第一条、整轮最后一条。
_UNKNOWN_POSITIONS = (1, 64, 65, 129)
_TOTAL_OPERATIONS = 129


def _durable(category, payload, sequence):
    return {
        "eventId": f"event:e{sequence}-{category}",
        "schemaVersion": "g1-events-v1",
        "category": category,
        "identity": {
            "profileId": "profile:p1",
            "instanceId": "instance:i1",
            "instanceEpoch": 7,
            "backendId": "backend:local-harness",
            "sessionId": "session:s1",
            "branchId": "branch:b1",
            "turnId": "turn:t1",
        },
        "sequence": sequence,
        "watermark": {"stage": "published"},
        "recordedAt": "2026-02-01T10:00:03Z",
        "payload": payload,
    }


def _operation_id(index: int) -> str:
    return f"operation:o{index}"


def _tool_call(sequence, index: int):
    return _durable("tool_call", {
        "operationId": _operation_id(index),
        "toolName": "fs.write",
        "toolImplementationVersion": "1.0.0",
        "argumentsDigest": "sha256:" + "a" * 64,
        "effectClass": "write",
        "target": {"targetKind": "file", "normalizedTarget": f"/tmp/f{index}.txt"},
    }, sequence)


def _tool_result(sequence, index: int, outcome: str):
    payload = {"operationId": _operation_id(index), "outcome": outcome}
    if outcome == "outcome_unknown":
        # 契约：`outcome_unknown` 只能配 `audit_only`。
        payload["pairState"] = "audit_only"
    else:
        payload["pairState"] = "paired"
    return _durable("tool_result", payload, sequence)


def _reconcile(sequence, index: int, resolved: str):
    return _durable("operation_transition", {
        "operationId": _operation_id(index),
        "fromState": "unknown",
        "toState": "reconciled",
        "reconcile": {
            "method": "file_version_check",
            "resolvedState": resolved,
            "reconcileOwner": "current_process",
            "evidenceRef": "file:/tmp/a.txt#sha256:deadbeef",
        },
    }, sequence)


def _terminal(sequence, code: str = "verification_failed"):
    return _durable("turn_terminal", {
        "turnId": "turn:t1",
        "terminalState": "failed",
        "reasonCodes": [{"code": code}],
        "quiescence": {"cancelRequested": False, "logicalResultSettled": True,
                       "executionQuiescent": True, "sideEffectUnknown": True},
        "finalizationAttempts": 0,
    }, sequence)


def _feed_operations(count: int, *, unknown_at=None, failed_at=None,
                     reconcile_at=None, reconcile_state="committed"):
    """铺 `count` 条带结果的工具调用；`*_at` 给出"第几条"（1 起）的特殊形态。"""
    p = proj.HarnessProjection()
    sequence = 1
    for index in range(1, count + 1):
        p.apply(_tool_call(sequence, index))
        sequence += 1
        if index == unknown_at:
            p.apply(_tool_result(sequence, index, "outcome_unknown"))
        elif index == failed_at:
            p.apply(_tool_result(sequence, index, "failed"))
        else:
            p.apply(_tool_result(sequence, index, "succeeded"))
        sequence += 1
    if reconcile_at is not None:
        p.apply(_reconcile(sequence, reconcile_at, reconcile_state))
        sequence += 1
    p.apply(_terminal(sequence))
    return p


# ---------------------------------------------------------------- 未知事实不随窗口消失
@pytest.mark.parametrize("unknown_at", _UNKNOWN_POSITIONS)
def test_an_unknown_operation_survives_the_display_window(unknown_at):
    """第 1/64/65/129 条的未知操作，都要留在**事实**里（窗口只裁展示）。"""
    snap = _feed_operations(_TOTAL_OPERATIONS, unknown_at=unknown_at).snapshot()

    # 展示窗口照旧是有界的（这条缺陷不是"把上限调大"）。
    assert len(snap.tools) == proj.MAX_TOOL_ROWS == snap.tools_shown
    assert snap.tools_total == _TOTAL_OPERATIONS
    assert snap.tools_omitted == _TOTAL_OPERATIONS - proj.MAX_TOOL_ROWS

    pending = [str(item.get("operationId") or "") for item in snap.reconcile_pending]
    assert pending == [_operation_id(unknown_at)], (
        f"第 {unknown_at} 条的未知操作没有出现在待核对事实里：{pending}")
    assert snap.unknown_facts == (_operation_id(unknown_at),)
    item = snap.reconcile_pending[0]
    assert item["toolName"] == "fs.write", "待核对项要能点名工具"
    assert item["target"] == f"/tmp/f{unknown_at}.txt", "待核对项要能点名目标"
    assert item["turnId"] == "turn:t1", "待核对项要能点名回合"


@pytest.mark.parametrize("unknown_at", _UNKNOWN_POSITIONS)
def test_the_continue_gate_reads_the_facts_not_the_window(unknown_at):
    """核对门：只要还有没人核对的未知操作，`can_continue` 就必须是 False。"""
    snap = _feed_operations(_TOTAL_OPERATIONS, unknown_at=unknown_at).snapshot()
    assert snap.can_continue is False, (
        f"第 {unknown_at} 条的未知操作被裁剪挤出记忆之后，界面就放行了「继续」")


def test_the_window_is_described_as_a_window():
    """展示窗口要如实说"共 N 条，展示最近 M 条"（不假装这就是全部）。"""
    snap = _feed_operations(_TOTAL_OPERATIONS, unknown_at=1).snapshot()
    assert snap.tools_window_note == (
        f"共 {_TOTAL_OPERATIONS} 条，展示最近 {proj.MAX_TOOL_ROWS} 条")
    window = snap.panel_view()["tools_window"]
    assert window["total"] == _TOTAL_OPERATIONS
    assert window["shown"] == proj.MAX_TOOL_ROWS
    assert window["omitted"] == _TOTAL_OPERATIONS - proj.MAX_TOOL_ROWS
    assert window["note"] == snap.tools_window_note


def test_a_window_that_holds_everything_says_nothing_about_omission():
    """没超过窗口时不许冒出一句"共 3 条，展示最近 3 条"式的噪音。"""
    snap = _feed_operations(3).snapshot()
    assert snap.tools_total == snap.tools_shown == 3
    assert snap.tools_omitted == 0
    assert snap.tools_window_note == ""


# ---------------------------------------------------------------- 已核对记录同理
def test_reconcile_records_of_an_evicted_operation_stay_readable():
    """已核对记录也是事实：它被裁掉之后用户再也看不到"谁核对过第 1 条"。"""
    p = _feed_operations(_TOTAL_OPERATIONS, unknown_at=1, reconcile_at=1)
    snap = p.snapshot()
    records = [str(record.get("operationId") or "") for record in snap.reconcile_records]
    assert records == [_operation_id(1)], records
    assert snap.reconcile_records[0]["resolvedState"] == "committed"
    assert snap.reconcile_records[0]["method"] == "file_version_check"
    # 核对过就不再拦「继续」（解冻只看"这一件有没有人核对过"）。
    assert snap.reconcile_pending == ()
    assert snap.can_continue is True


def test_reconciling_to_unknown_still_counts_as_an_unknown_fact():
    """核对结论就是"仍未知"：不拦继续，但事实留在 `unknown_facts` 里。"""
    p = _feed_operations(_TOTAL_OPERATIONS, unknown_at=1, reconcile_at=1,
                        reconcile_state="unknown")
    snap = p.snapshot()
    assert snap.can_continue is True
    assert snap.unknown_facts == (_operation_id(1),)


# ---------------------------------------------------------------- 结论行的计数也读事实
def test_the_conclusion_is_built_from_the_full_fact_set_not_the_display_window():
    """结论行读的是**完整**事实集合，不是屏上那 64 行。

    修前这条用例的载体是 `budget_consecutive_failures → turn_tool_failed`
    （「已回答 · N 个工具失败」）。那个映射本身就是一条假原因：Harness 判停的理由是
    "同一类失败连续出现"，它数的是**分类连续次数**，与"有几个工具失败"是两件事
    （分类还可能是服务商/权限/判据）。所以那个原始码现在有自己的一格
    （`tests/test_assistant_terminal_budget_shapes.py`），句子不再带工具计数。

    用例的**正题**（展示窗口不改写业务事实）因此改用同一份 wiring 上仍然可判据的那
    两件事：第 1 条失败只在完整集合里，屏上那 64 行一条失败都没有。
    """
    p = proj.HarnessProjection()
    sequence = 1
    for index in range(1, _TOTAL_OPERATIONS + 1):
        p.apply(_tool_call(sequence, index))
        sequence += 1
        p.apply(_tool_result(sequence, index,
                             "failed" if index == 1 else "succeeded"))
        sequence += 1
    p.apply(_terminal(sequence, code="budget_consecutive_failures"))
    snap = p.snapshot()
    assert not any(row.operation_id == _operation_id(1) for row in snap.tools), (
        "前提：第 1 条确实已经掉出展示窗口")
    # 这一格说的是 Harness 判停的那个形状上限（不是"N 个工具失败"，见上）。
    assert snap.summary == "已按现有资料回答 · 同类失败连续出现", snap.summary
    # 事实集合仍是完整的：那次失败只在完整集合里数得到，窗口里一次都没有。
    assert snap.tools_total == _TOTAL_OPERATIONS
    assert proj._tool_counts(snap.tools_all)["failed"] == 1
    assert proj._tool_counts(snap.tools)["failed"] == 0
