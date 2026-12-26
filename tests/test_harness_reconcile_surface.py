# -*- coding: utf-8 -*-
"""D4.5-A1：未知副作用的**人工核对**在产品侧的全部判据（投影 + 入口 + 文案）。

裁决原文（`evidence/45/D4.5-ASTRA-DECISIONS-2026-11-13.md` §A1）：

* 恢复只收敛到 `unknown/manual_required`，不得自动写 `reconciled`；
* 人工确认只表示"用户已核对/我承担确认"，不得伪称 `committed`/`verified`，也不得重放；
* 产品必须显示待核对 operation、确认动作、解冻结果与**仍未知**的事实；
* 普通新消息不能隐式解冻旧 operation。

这里钉住的是产品侧的**说法**，不是 Harness 的机制（机制由
`crates/pet-harness/tests/manual_reconcile.rs` 证）：

1. 有未知操作时 `can_continue` 必须是 False，且视图**点名**是哪一件 operation；
2. 用户核对之后（durable 里出现带 `attestation=user_attested` 的 reconciled 记录）
   `can_continue` 才能变成 True，且"解冻"这件事必须能说清是谁核对的；
3. 用户说"已提交"不等于产品说"成功"：工具行仍是 `outcome_unknown`，另带一栏
   `userAttested`；说"仍未知"的操作必须一直列在 `unknown_facts` 里；
4. 「继续」那段事实（`continuation_text`）必须把"用户已核对"与"仍未知"分开写，
   并继续禁止重放。
"""

from __future__ import annotations

import hashlib

import pytest

from pet.assistant import harness_context as context_mod
from pet.assistant import harness_projection as proj

IDENTITY = {
    "profileId": "profile:p1",
    "instanceId": "instance:i1",
    "instanceEpoch": 7,
    "backendId": "backend:local-harness",
    "sessionId": "session:s1",
    "branchId": "branch:b1",
    "turnId": "turn:t1",
}
OPERATION = "operation:o1"


def durable(category, payload, sequence, **identity_over):
    identity = dict(IDENTITY)
    identity.update(identity_over)
    return {
        "eventId": f"event:e{sequence}-{category}",
        "schemaVersion": "g1-events-v1",
        "category": category,
        "identity": identity,
        "sequence": sequence,
        "watermark": {"stage": "published"},
        "recordedAt": "2026-02-01T10:00:03Z",
        "payload": payload,
    }


def tool_call(sequence, operation_id=OPERATION, name="exec.run"):
    return durable("tool_call", {
        "operationId": operation_id,
        "toolName": name,
        "toolImplementationVersion": "1",
        "argumentsDigest": "sha256:" + "a" * 64,
        "effectClass": "write",
        "target": {"targetKind": "file", "normalizedTarget": "C:/work/out.txt",
                   "versionState": "unknown"},
    }, sequence, operationId=operation_id)


def transition(sequence, to_state, from_state, *, operation_id=OPERATION, **reconcile):
    payload = {
        "operationId": operation_id,
        "fromState": from_state,
        "toState": to_state,
    }
    if reconcile:
        payload["reconcile"] = dict(reconcile)
    return durable("operation_transition", payload, sequence, operationId=operation_id)


def tool_result(sequence, outcome="outcome_unknown", *, operation_id=OPERATION):
    return durable("tool_result", {
        "operationId": operation_id,
        "outcome": outcome,
        "pairState": "audit_only" if outcome == "outcome_unknown" else "paired",
        "summary": "the process died while this operation was running",
    }, sequence, operationId=operation_id)


def terminal(sequence, *, side_effect_unknown=True, pending=("operation:o1",)):
    return durable("turn_terminal", {
        "turnId": "turn:t1",
        "terminalState": "failed",
        "reasonCodes": [{"code": "side_effect_unknown_unresolved",
                         "detail": "a started operation has no result"}],
        "quiescence": {"cancelRequested": False, "logicalResultSettled": True,
                       "executionQuiescent": False,
                       "sideEffectUnknown": side_effect_unknown},
        "pendingItems": list(pending),
        "finalizationAttempts": 0,
    }, sequence)


def user_attestation(sequence, resolved_state, *, note="I looked at the file myself",
                     evidence="workspace/out.txt", operation_id=OPERATION):
    return transition(
        sequence, "reconciled", "unknown", operation_id=operation_id,
        method="manual_required", resolvedState=resolved_state,
        note=note, evidenceRef=evidence, reconcileOwner="user",
        attestation="user_attested")


def feed(projection, *messages):
    for message in messages:
        projection.apply(message)
    return projection


def unknown_projection():
    """一个"结果未知、还没人核对"的回合（重启后 Harness 留下的形状）。"""
    return feed(
        proj.HarnessProjection(),
        tool_call(1),
        transition(2, "started", "authorized"),
        tool_result(3),
        terminal(4),
    )


# ---------------------------------------------------------------- 未核对
def test_an_unknown_operation_names_itself_and_blocks_continuing():
    snap = unknown_projection().snapshot()
    assert snap.is_terminal
    assert snap.can_continue is False, "有未知操作时不许「继续」"
    assert snap.can_retry is False, "未知副作用永远不给自动重试"
    assert [item["operationId"] for item in snap.reconcile_pending] == [OPERATION]
    assert snap.reconcile_pending[0]["toolName"] == "exec.run"
    assert snap.reconcile_pending[0]["target"] == "C:/work/out.txt"
    assert snap.reconcile_pending[0]["turnId"] == "turn:t1"
    assert snap.pending_items == ("operation:o1",), "终态自己点名的待核对项要能显示"
    assert snap.reconcile_records == ()
    # 仍未知的事实：没人核对过，所以它就在"仍未知"里。
    assert snap.unknown_facts == (OPERATION,)
    assert snap.tools[0].outcome == "outcome_unknown"


def test_a_plain_new_message_does_not_unfreeze_anything_in_the_projection():
    # 新回合开始只是"另一条流量"，它不会替用户核对旧操作。
    p = unknown_projection()
    p.apply(durable("user_intent", {"submissionId": "submission:next",
                                    "intentKind": "user_message"}, 5))
    p.apply(durable("turn_terminal", {
        "turnId": "turn:t2", "terminalState": "completed",
        "reasonCodes": [{"code": "completed_verified", "detail": "verified"}],
        "verificationId": "verification:v1",
        "finalizationAttempts": 0,
    }, 6))
    snap = p.snapshot()
    assert snap.reconcile_records == (), "没有核对记录就是没有"
    assert OPERATION in snap.unknown_facts


# ---------------------------------------------------------------- 已核对
def test_a_user_attestation_unfreezes_continuing_but_never_claims_success():
    p = unknown_projection()
    p.apply(user_attestation(5, "committed"))
    snap = p.snapshot()
    assert snap.can_continue is True, "人核对过之后才允许继续"
    assert snap.can_retry is False, "核对不解除重试的禁令（重试会重放）"
    assert snap.reconcile_pending == ()
    record = snap.reconcile_records[0]
    assert record["operationId"] == OPERATION
    assert record["resolvedState"] == "committed"
    assert record["attestation"] == "user_attested"
    assert record["reconcileOwner"] == "user"
    assert record["note"] == "I looked at the file myself"
    # 用户说"已提交" ≠ 工具结果变成成功：outcome 仍是 outcome_unknown。
    row = snap.tools[0]
    assert row.outcome == "outcome_unknown", row
    assert row.user_attested == "committed", row
    assert "succeeded" not in row.as_dict().values()
    # 核对说"已提交"之后就不再是"仍未知"。
    assert snap.unknown_facts == ()


def test_a_reconcile_that_still_does_not_know_keeps_the_fact_unknown():
    p = unknown_projection()
    p.apply(user_attestation(5, "unknown", note="nothing on disk, cannot tell"))
    snap = p.snapshot()
    assert snap.can_continue is True, "用户承担了确认，可以继续"
    assert snap.unknown_facts == (OPERATION,), "但仍未知就是仍未知，不许抹掉"
    assert snap.reconcile_records[0]["resolvedState"] == "unknown"
    assert snap.tools[0].user_attested == "unknown"


def test_two_operations_need_two_attestations():
    p = feed(
        proj.HarnessProjection(),
        tool_call(1, operation_id="operation:o1"),
        tool_call(2, operation_id="operation:o2"),
        transition(3, "started", "authorized", operation_id="operation:o1"),
        transition(4, "started", "authorized", operation_id="operation:o2"),
        tool_result(5, operation_id="operation:o1"),
        tool_result(6, operation_id="operation:o2"),
        terminal(7, pending=("operation:o1", "operation:o2")),
    )
    p.apply(user_attestation(8, "committed", operation_id="operation:o1"))
    snap = p.snapshot()
    assert snap.can_continue is False, "还有一件没核对，就不能解冻"
    assert [item["operationId"] for item in snap.reconcile_pending] == ["operation:o2"]
    assert [record["operationId"] for record in snap.reconcile_records] == ["operation:o1"]
    p.apply(user_attestation(9, "not_executed", operation_id="operation:o2"))
    assert p.snapshot().can_continue is True


# ---------------------------------------------------------------- 视图同源
def test_the_projection_carries_the_reconcile_facts_and_nobody_claims_success():
    p = unknown_projection()
    p.apply(user_attestation(5, "committed"))
    snap = p.snapshot()
    assert snap.can_continue is True
    assert [record["operationId"] for record in snap.reconcile_records] == [OPERATION]
    assert snap.unknown_facts == ()
    assert snap.pending_items == ("operation:o1",)
    # 结论行只有一处真相（投影属性），job 记录跟着它；谁也不把用户的话说成成功。
    _assert_same_conclusion(snap)
    assert "succeeded" not in repr(snap.panel_view()["tools"])
    assert "succeeded" not in repr(snap.job_view())


def _assert_same_conclusion(snap):
    job = snap.job_view()
    assert job["summary"] == snap.summary
    assert job["reason_codes"] == list(snap.reason_codes)


# ---------------------------------------------------------------- 「继续」那段事实
def test_continuation_text_separates_attested_facts_from_still_unknown_ones():
    p = unknown_projection()
    p.apply(user_attestation(5, "committed", note="the out.txt is there"))
    text = context_mod.continuation_text(p.snapshot())
    assert "用户已核对" in text or "用户核对" in text
    assert "out.txt is there" in text or "已提交" in text
    # 措辞必须把"用户自述"与"产品验证"分开，且不许出现"已验证"这种伪称。
    assert "用户自述" in text
    assert "不要重放" in text or "不许重放" in text
    assert "已验证" not in text and "verified" not in text


def test_continuation_text_keeps_saying_a_fact_is_unknown():
    p = unknown_projection()
    p.apply(user_attestation(5, "unknown", note="nothing on disk"))
    text = context_mod.continuation_text(p.snapshot())
    assert "仍未知" in text or "未知" in text
    assert "不要重放" in text or "不许重放" in text


# ---------------------------------------------------------------- 机器证据 vs 用户自述
def machine_evidence(sequence, resolved_state, *, method="file_version_check",
                     evidence="file:C:/work/out.txt#sha256:" + "b" * 64,
                     operation_id=OPERATION):
    """机器只读核验关闭的形状：`reconcileOwner=current_process`，**没有** attestation。"""
    return transition(
        sequence, "reconciled", "unknown", operation_id=operation_id,
        method=method, resolvedState=resolved_state, evidenceRef=evidence,
        reconcileOwner="current_process")


def test_machine_evidence_and_a_user_attestation_are_never_the_same_claim():
    """机器关的与人关的必须能分开读：方法、判据、措辞三处都不许合并。"""
    p = unknown_projection()
    p.apply(machine_evidence(5, "not_executed"))
    snap = p.snapshot()
    row = snap.tools[0]
    assert row.machine_evidence == "file_version_check", row
    assert row.machine_evidence_ref.startswith("file:"), row
    assert row.user_attested == "", "机器核验不是用户自述，不许占用那一栏"
    record = snap.reconcile_records[0]
    assert record["method"] == "file_version_check"
    assert record["attestation"] == ""
    assert record["reconcileOwner"] == "current_process"
    assert snap.reconcile_pending == ()
    assert snap.can_continue is True
    assert snap.unknown_facts == ()

    text = context_mod.continuation_text(snap)
    assert "机器只读核验" in text, text
    assert "文件版本核对" in text, text
    assert "用户自述" not in text, "机器证据不许被说成用户自述：" + text
    assert "用户已核对" not in text, text
    assert "已验证" not in text and "verified" not in text


def test_a_user_attestation_is_not_reported_as_machine_evidence():
    p = unknown_projection()
    p.apply(user_attestation(5, "committed"))
    snap = p.snapshot()
    row = snap.tools[0]
    assert row.user_attested == "committed"
    assert row.machine_evidence == "", "人的话不许占用机器证据那一栏"
    text = context_mod.continuation_text(snap)
    assert "用户自述" in text, text
    assert "机器只读核验" not in text, text
