# -*- coding: utf-8 -*-
"""Harness 事件 → UI 只读投影（`pet.assistant.harness_projection`）的回归。

口径来源都是契约原文，不是本文件的发明：

* 正文/思考分流与 supersede 算术：`contracts/ipc-v1.md` §6（C3/C4/C5/C8/C10）；
* 终态四值、原因码注册表、四视图同摘要：`contracts/turn-lifecycle.md` L1–L6；
* 事件载荷形状：`contracts/events.schema.json`；
* 显示帧样本与"权威正文"逐字节取自 `contracts/fixtures/ipc/traffic-classes.json`
  （`d-rev1`…`d-rev4-delta` / `d-rev4-snapshot`），摘要是 `sha256:` + 文本哈希，
  与 fixture 里的 `textDigest` 同一算法。样本抄在本文件里而不是去读 Harness 仓库：
  产品测试不能依赖另一个仓库的路径存在。

两个"不许自欺"的判据在这里被钉住：

1. display 丢了一帧而没有覆盖式快照 → 必须 stale + 请求 durable 补齐，**文本不许
   拼接**（fixture 那条反例文本正好少三个字符，人眼极难发现）；
2. 终态正文只能由 durable 重建；display 与 durable 不一致时展示 durable 并报差异，
   job 记录终态必须 `note=""` + `progressState="ended"`（L6 的 `prj-job-running`）。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
from pathlib import Path

import pytest

from pet.assistant import harness_projection as proj
from pet.assistant import jobs as jobs_mod
from pet.assistant import terminal_report
from pet.chat import terminal_reason as reason
from pet.harness_client import projection as canonical_projection
from tests.test_harness_client_support import harness_binary

IDENTITY = {
    "profileId": "profile:p1",
    "instanceId": "instance:i1",
    "instanceEpoch": 7,
    "backendId": "backend:local-harness",
    "sessionId": "session:s1",
    "branchId": "branch:b1",
    "turnId": "turn:t1",
}

#: `traffic-classes.json::authoritativeText`，逐字节。
AUTHORITATIVE = "The report is regenerated and the test suite passes."


# ---------------------------------------------------------------- 构造器
def durable(category, payload, sequence, **identity_over):
    """一条 durable 事件封套（字段集按 events.schema.json）。"""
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


def display(revision, covers, text, *, mode="delta", complete=False, stream=proj.STREAM_ANSWER,
            dropped=0, purpose=None):
    """一条 display 帧（摘要按 textDigest = sha256(text) 算，故意与产品实现无关）。

    `purpose` 不给就不写这个字段：老帧没有它，那正是"缺省读成 answer"要守的形状。
    """
    frame = {
        "class": "display",
        "identity": dict(IDENTITY),
        "stream": stream,
        "mode": mode,
        "revision": revision,
        "coversFromRevision": covers,
        "text": text,
        "textDigest": "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest(),
        "complete": complete,
        "droppedSinceLast": dropped,
    }
    if purpose is not None:
        frame["purpose"] = purpose
    return frame


def model_message(sequence, blocks, *, finish="stop", request_id="request:r1"):
    return durable("model_message", {
        "requestId": request_id,
        "providerId": "provider-a",
        "modelId": "model-a-1",
        "finishReason": finish,
        "blocks": blocks,
    }, sequence)


def text_message(sequence, text, *, finish="stop", request_id="request:r1"):
    return model_message(
        sequence, [{"kind": "text", "text": text, "truncated": finish == "length"}],
        finish=finish, request_id=request_id)


def reasoning_message(sequence, thinking, *, finish="length", request_id="request:r1"):
    return model_message(
        sequence, [{"kind": "reasoning_text", "text": thinking, "portable": True}],
        finish=finish, request_id=request_id)


def terminal(sequence, state, codes, **over):
    payload = {
        "turnId": "turn:t1",
        "terminalState": state,
        "reasonCodes": codes,
        "quiescence": {"cancelRequested": False, "logicalResultSettled": True,
                       "executionQuiescent": True, "sideEffectUnknown": False},
        "finalizationAttempts": 0,
    }
    payload.update(over)
    return durable("turn_terminal", payload, sequence)


def tool_call(sequence, operation_id, name="read_file", effect="read", target="/tmp/a.txt"):
    return durable("tool_call", {
        "operationId": operation_id,
        "toolName": name,
        "toolImplementationVersion": "1.0.0",
        "argumentsDigest": "sha256:" + "a" * 64,
        "effectClass": effect,
        "target": {"targetKind": "file", "normalizedTarget": target},
    }, sequence)


def transition(sequence, operation_id, to_state, from_state="none"):
    return durable("operation_transition", {
        "operationId": operation_id,
        "fromState": from_state,
        "toState": to_state,
    }, sequence)


def tool_result(sequence, operation_id, outcome, **over):
    payload = {"operationId": operation_id, "outcome": outcome, "pairState": "paired"}
    payload.update(over)
    return durable("tool_result", payload, sequence)


def feed(projection, *messages):
    for message in messages:
        projection.apply(message)
    return projection


# ---------------------------------------------------------------- 投影摘要的共用判据
def _assert_one_summary(snap):
    """job 的结论行、原因码、摘要必须与投影属性逐项相同（L5）。"""
    job = snap.job_view()
    assert job["summary"] == snap.summary
    assert job["reason_codes"] == list(snap.reason_codes)
    assert job["projection_digest"] == snap.projection_digest
    assert job["progress_state"] == snap.progress_state


# ---------------------------------------------------------------- reasoning-only + length
def test_reasoning_only_length_recovers_with_the_single_downgrade():
    """只有思考 + `length` → 一次受控降级拿到正文 → 完成（`turn:t-005` 的现场）。"""
    p = proj.HarnessProjection()
    feed(p,
         durable("user_intent", {"submissionId": "submission:s1"}, 1),
         reasoning_message(2, "我先看报告，再看测试。"),
         # attemptIndex=1：唯一一次降级，正文这才出现。
         text_message(3, AUTHORITATIVE, request_id="request:r2"),
         terminal(4, proj.TERMINAL_COMPLETED, [{"code": "completed_verified"}],
                  verificationId="verification:v1", finalizationAttempts=1))
    snap = p.snapshot()
    assert snap.body == AUTHORITATIVE
    assert snap.body_is_draft is False
    # 思考与正文分流：思考只进思考那一栏，正文里没有它。
    assert "我先看报告" in snap.reasoning
    assert "我先看报告" not in snap.answer_text
    # 默认收起：思考那一栏的档位记在投影上（默认 False），思考正文本身照旧记着。
    assert p.reasoning_expanded is False
    assert snap.finalization_attempts == 1
    assert snap.reason_codes == (reason.REASON_NORMAL_END,)
    assert snap.summary == "完成"
    _assert_one_summary(snap)


def test_reasoning_only_length_exhausted_never_claims_completion():
    """两次都只有思考（`turn:t-006`）→ 没有可读答案，必须说"被截断"，不许说"完成"。"""
    codes = [
        {"code": "length_limit_exhausted",
         "detail": "both finalization attempts ended at the output limit", "retryable": True},
        {"code": "reasoning_only_no_text",
         "detail": "reasoning blocks were returned, text blocks were zero"},
    ]
    p = proj.HarnessProjection()
    feed(p,
         durable("user_intent", {"submissionId": "submission:s1"}, 1),
         reasoning_message(2, "第一次思考", request_id="request:r1"),
         reasoning_message(3, "第二次思考", request_id="request:r2"),
         terminal(4, proj.TERMINAL_FAILED, codes,
                  verificationId=None, finalizationAttempts=1))
    snap = p.snapshot()
    assert snap.body == ""
    assert snap.answer_text == ""            # 没有正文可显示，也不许拿思考顶上去
    assert snap.terminal_state == proj.TERMINAL_FAILED
    assert snap.outcome == "failed"
    assert snap.reason_codes == (reason.REASON_OUTPUT_TRUNCATED,)
    assert snap.summary == "输出被截断"
    assert snap.summary != "完成"
    # 原始码与 detail 原样保留：界面 tooltip 要能说清是哪两条事实。
    assert [entry["code"] for entry in snap.harness_reason_codes] == [
        "length_limit_exhausted", "reasoning_only_no_text"]
    _assert_one_summary(snap)
    assert snap.job_view()["status"] == jobs_mod.STATUS_FAILED
    assert snap.job_view()["error"]


def test_retry_after_length_failure_is_single_shot():
    """失败可重试，但只给一次：点过之后不许再点（一次降级，不许循环重试）。"""
    p = proj.HarnessProjection()
    feed(p,
         reasoning_message(1, "只有思考"),
         terminal(2, proj.TERMINAL_FAILED,
                  [{"code": "length_limit_exhausted", "detail": "limit", "retryable": True}],
                  finalizationAttempts=1))
    assert p.snapshot().can_retry is True
    assert p.mark_retry_requested() is True
    assert p.snapshot().can_retry is False
    assert p.mark_retry_requested() is False


def test_unknown_side_effect_never_offers_retry():
    """副作用未知：重试等于重放未知副作用，任何情况都不给这个按钮。"""
    p = proj.HarnessProjection()
    feed(p,
         tool_call(1, "operation:o1"),
         transition(2, "operation:o1", "started"),
         tool_result(3, "operation:o1", "outcome_unknown", pairState="audit_only"),
         terminal(4, proj.TERMINAL_FAILED,
                  [{"code": "side_effect_unknown_unresolved", "detail": "no evidence",
                    "retryable": True}],
                  quiescence={"cancelRequested": False, "logicalResultSettled": True,
                              "executionQuiescent": True, "sideEffectUnknown": True}))
    snap = p.snapshot()
    assert snap.can_retry is False
    assert snap.tools[0].can_retry is False
    assert snap.reason_codes == (reason.REASON_PENDING_PLAN,)


# ---------------------------------------------------------------- 取消
def _cancelled_projection(attempts=0):
    p = proj.HarnessProjection()
    feed(p,
         durable("user_intent", {"submissionId": "submission:s1"}, 1),
         reasoning_message(2, "先看一眼", finish="stop"),
         terminal(3, proj.TERMINAL_CANCELLED,
                  [{"code": "user_cancelled", "detail": "stop pressed before finalization"}],
                  finalizationAttempts=attempts,
                  quiescence={"cancelRequested": True, "logicalResultSettled": True,
                              "executionQuiescent": True, "sideEffectUnknown": False}))
    return p


def test_user_cancel_never_calls_finalization():
    """用户取消：`finalizationAttempts=0`，取消之后到的模型输出只入审计。"""
    p = _cancelled_projection()
    snap = p.snapshot()
    assert snap.terminal_state == proj.TERMINAL_CANCELLED
    assert snap.finalization_attempts == 0
    assert snap.reason_codes == (reason.REASON_USER_STOPPED,)
    assert snap.summary == "已停下"
    # job：取消 + 说明清空 + 进度结束（不许停在"正在组织回答"）。
    job = snap.job_view()
    assert job["status"] == jobs_mod.STATUS_CANCELLED
    assert job["note"] == ""
    assert job["cancel_reason"] == "user_stop"
    assert job["progress_state"] == proj.PROGRESS_ENDED
    _assert_one_summary(snap)

    # 取消之后又来了一次"最终化"模型调用：这是禁止的，投影只入审计、正文不变。
    p.apply(text_message(4, "取消之后才生成的答案"))
    after = p.snapshot()
    assert after.body == ""
    assert after.finalization_attempts == 0
    assert after.terminal_state == proj.TERMINAL_CANCELLED
    assert proj.ISSUE_LATE in after.issues
    assert any(item["kind"] == proj.ISSUE_LATE for item in after.audit)


def test_cancelled_with_a_finalization_attempt_is_reported_not_laundered():
    """`cancelled` + attempts=1 是合同违例（L2）：说出来，不改写成"完成"。"""
    snap = _cancelled_projection(attempts=1).snapshot()
    assert snap.terminal_state == proj.TERMINAL_CANCELLED
    assert proj.ISSUE_TERMINAL_CONTRADICTION in snap.issues
    assert snap.summary == "已停下"


def test_cancel_receipt_never_pretends_physical_quiescence():
    """取消已受理但进程还没停：终态是 `cancelled`，静止是另一个布尔（§7.1）。"""
    p = proj.HarnessProjection()
    feed(p,
         tool_call(1, "operation:o1", name="run_command", effect="execute"),
         transition(2, "operation:o1", "started"),
         terminal(3, proj.TERMINAL_CANCELLED,
                  [{"code": "quiescence_pending", "detail": "child still alive"}],
                  finalizationAttempts=0,
                  quiescence={"cancelRequested": True, "logicalResultSettled": True,
                              "executionQuiescent": False, "sideEffectUnknown": False}))
    snap = p.snapshot()
    assert snap.terminal_state == proj.TERMINAL_CANCELLED
    assert snap.quiescence["executionQuiescent"] is False
    assert snap.progress_state == proj.PROGRESS_ENDED   # 逻辑收口
    assert snap.can_cancel is False                     # 已经取消了，不再给按钮
    assert snap.finalization_attempts == 0


def test_completed_without_verification_is_reported():
    p = proj.HarnessProjection()
    feed(p, terminal(1, proj.TERMINAL_COMPLETED, [{"code": "completed_verified"}],
                     verificationId=None))
    snap = p.snapshot()
    assert proj.ISSUE_TERMINAL_CONTRADICTION in snap.issues
    assert snap.terminal_state == proj.TERMINAL_COMPLETED


# ---------------------------------------------------------------- 重复与迟到
def test_replayed_durable_events_are_idempotent():
    """重启补齐会重放已经处理过的事件：正文/工具行/结论都不许翻倍。"""
    events = [
        durable("user_intent", {"submissionId": "submission:s1"}, 1),
        tool_call(2, "operation:o1"),
        transition(3, "operation:o1", "started"),
        tool_result(4, "operation:o1", "succeeded", summary="tests passed"),
        text_message(5, AUTHORITATIVE),
        terminal(6, proj.TERMINAL_COMPLETED, [{"code": "completed_verified"}],
                 verificationId="verification:v1", finalizationAttempts=1),
    ]
    p = proj.HarnessProjection()
    feed(p, *events)
    first = p.snapshot()
    feed(p, *events)                      # 同一批再来一遍
    second = p.snapshot()
    assert second.body == first.body == AUTHORITATIVE
    assert second.summary == first.summary
    assert second.reason_codes == first.reason_codes
    assert second.projection_digest == first.projection_digest
    assert len(second.tools) == 1
    assert second.tools[0].outcome == "succeeded"
    assert proj.ISSUE_DUPLICATE in second.issues


def test_tool_result_without_tool_call_carries_identity_from_its_payload():
    p = proj.HarnessProjection()
    feed(p, durable("tool_result", {
        "operationId": "operation:o1",
        "outcome": "not_started",
        "pairState": "paired",
        "errorClass": "invalid_input",
        "toolName": "exec.run",
        "target": {"targetKind": "command", "normalizedTarget": "C:/outside/file"},
    }, 1))
    row = p.snapshot().tools[0]
    assert row.tool_name == "exec.run"
    assert row.target == "C:/outside/file"
    assert row.error_class == "invalid_input"
    assert row.outcome == "not_started"


def test_tool_result_without_identity_keeps_empty_fields():
    p = proj.HarnessProjection()
    feed(p, tool_result(1, "operation:old", "failed", summary="legacy"))
    row = p.snapshot().tools[0]
    assert row.tool_name == ""
    assert row.target == ""
    assert row.outcome == "failed"


def test_tool_result_with_empty_tool_name_or_none_target_stays_empty():
    p = proj.HarnessProjection()
    feed(p, durable("tool_result", {
        "operationId": "operation:o1",
        "outcome": "failed",
        "pairState": "paired",
        "toolName": "",
        "target": None,
    }, 1))
    row = p.snapshot().tools[0]
    assert row.tool_name == ""
    assert row.target == ""

    p2 = proj.HarnessProjection()
    feed(p2, durable("tool_result", {
        "operationId": "operation:o2",
        "outcome": "not_started",
        "pairState": "paired",
        "toolName": "exec.run",
        "target": {"targetKind": "command"},
    }, 1))
    row2 = p2.snapshot().tools[0]
    assert row2.tool_name == "exec.run"
    assert row2.target == ""


def test_tool_result_identity_is_a_fallback_and_stays_bounded():
    p = proj.HarnessProjection()
    feed(p,
         tool_call(1, "operation:o1", name="fs.write", target="/tmp/a.txt"),
         tool_result(2, "operation:o1", "failed",
                     toolName="other.tool",
                     target={"targetKind": "file", "normalizedTarget": "/tmp/b.txt"}))
    row = p.snapshot().tools[0]
    assert row.tool_name == "fs.write"
    assert row.target == "/tmp/a.txt"

    bounded = proj.HarnessProjection()
    feed(bounded, durable("tool_result", {
        "operationId": "operation:o2",
        "outcome": "not_started",
        "pairState": "paired",
        "toolName": "t" * 200,
        "target": {"targetKind": "command", "normalizedTarget": "x" * 600},
    }, 1))
    row = bounded.snapshot().tools[0]
    assert len(row.tool_name) == 128
    assert len(row.target) == 512


def test_late_events_after_terminal_are_audit_only():
    """终态之后到达的事件只做对账材料：正文、终态、job 都不动。"""
    p = proj.HarnessProjection()
    feed(p,
         tool_call(1, "operation:o1"),
         transition(2, "operation:o1", "started"),
         text_message(3, AUTHORITATIVE),
         terminal(4, proj.TERMINAL_COMPLETED, [{"code": "completed_verified"}],
                  verificationId="verification:v1", finalizationAttempts=1))
    before = p.snapshot()
    feed(p,
         tool_result(9, "operation:o1", "failed", lateNotice=True,
                     pairState="audit_only", errorClass="timeout"),
         display(1, 1, "迟到的流式文本", mode="snapshot", complete=True))
    after = p.snapshot()
    assert after.body == before.body == AUTHORITATIVE
    assert after.terminal_state == before.terminal_state
    assert after.summary == before.summary
    assert after.job_view()["note"] == ""
    kinds = [item["kind"] for item in after.audit]
    assert proj.ISSUE_LATE in kinds


# ---------------------------------------------------------------- 长流
def _long_stream(projection, *frames):
    for frame in frames:
        projection.apply(frame)
    return projection


FRAME_1 = ("The report is ", 1, 1)
FRAME_2 = ("regenerated and ", 2, 2)
FRAME_3 = ("the test suite ", 3, 3)
FRAME_4 = ("passes.", 4, 4)


def test_long_stream_delta_assembly_matches_the_authoritative_text():
    p = proj.HarnessProjection()
    _long_stream(
        p,
        display(1, 1, FRAME_1[0]),
        display(2, 2, FRAME_2[0]),
        display(3, 3, FRAME_3[0]),
        display(4, 4, FRAME_4[0], complete=True),
    )
    snap = p.snapshot()
    assert snap.display_text == AUTHORITATIVE
    # 没有 durable 正文之前，它是草稿：显示可以，不许当答案。
    assert snap.body == ""
    assert snap.body_is_draft is True
    assert snap.answer_text == AUTHORITATIVE
    assert snap.stale is False


def test_dropped_revision_superseded_by_snapshot_loses_no_character():
    """rev3 被丢、rev4 是全量快照 → 无洞、文本完整（唯一合法的丢弃形态，C3）。"""
    p = proj.HarnessProjection()
    _long_stream(
        p,
        display(1, 1, FRAME_1[0]),
        display(2, 2, FRAME_2[0]),
        display(4, 1, AUTHORITATIVE, mode="snapshot", complete=True, dropped=1),
    )
    snap = p.snapshot()
    assert snap.display_text == AUTHORITATIVE
    assert len(snap.display_text) == len(AUTHORITATIVE)
    assert snap.stale is False
    assert proj.ISSUE_DISPLAY_GAP not in snap.issues
    # 洞由 canonical 判定：快照覆盖之后它也确实闭合了（不只是界面看起来没洞）。
    assert p.projection.display_gap is False
    assert p.projection.pending_gap is None


def test_dropped_revision_without_supersede_is_stale_and_not_spliced():
    """rev3 被丢、rev4 只是增量 → 报洞 + 请 durable 补齐，**绝不**拼出缺字的句子。"""
    p = proj.HarnessProjection()
    _long_stream(
        p,
        display(1, 1, FRAME_1[0]),
        display(2, 2, FRAME_2[0]),
        display(4, 4, FRAME_4[0], complete=True),   # 洞：少了 revision 3
    )
    snap = p.snapshot()
    # 拼上去会得到 "The report is regenerated and passes."（少了三个字符的现场）
    assert snap.display_text == "The report is regenerated and "
    assert snap.display_text != "The report is regenerated and passes."
    assert snap.stale is True
    assert proj.ISSUE_DISPLAY_GAP in snap.issues
    # 补齐请求是**连接侧**的事（`client.repair_gaps` → `event.fetch`）；投影只说
    # 洞在哪、还能不能信，不发请求（否则界面与客户端会各补一次）。
    assert p.projection.display_gap is True
    assert snap.needs_durable_fetch is True
    assert snap.resync_required is True

    # 哪条流在补齐要能单独看出来（三条流的洞互不相干）。
    streams = {item["stream"]: item for item in snap.panel_view()["streams"]}
    assert streams[proj.STREAM_ANSWER]["stale"] is True
    assert streams[proj.STREAM_ANSWER]["holes"] == [3]
    assert streams[proj.STREAM_REASONING]["stale"] is False

    # durable 正文补上以后，可见文本不再依赖那条有洞的流。
    p.apply(text_message(1, AUTHORITATIVE))
    healed = p.snapshot()
    assert healed.body == AUTHORITATIVE
    assert healed.stale is False
    assert healed.display_text == "The report is regenerated and "


def test_rejoin_with_snapshot_only_is_complete():
    """重连只收到最新快照（coversFromRevision=1）：不需要任何早期帧。"""
    p = proj.HarnessProjection()
    p.apply(display(4, 1, AUTHORITATIVE, mode="snapshot", complete=True, dropped=3))
    snap = p.snapshot()
    assert snap.display_text == AUTHORITATIVE
    assert snap.stale is False


def test_duplicate_display_frame_is_not_doubled():
    p = proj.HarnessProjection()
    _long_stream(
        p,
        display(1, 1, FRAME_1[0]),
        display(2, 2, FRAME_2[0]),
        display(2, 2, FRAME_2[0]),          # 至少一次投递的重复帧
        display(3, 3, FRAME_3[0]),
        display(4, 4, FRAME_4[0], complete=True),
    )
    snap = p.snapshot()
    assert snap.display_text == AUTHORITATIVE
    assert proj.ISSUE_DUPLICATE in snap.issues


def test_corrupt_display_frame_is_rejected_instead_of_projected():
    """文本与 `textDigest` 对不上 = 这批字节不可信，不许当投影用。"""
    frame = display(1, 1, "half a sentence", mode="snapshot")
    frame["textDigest"] = "sha256:" + "b" * 64
    p = proj.HarnessProjection()
    p.apply(frame)
    snap = p.snapshot()
    assert snap.display_text == ""
    assert proj.ISSUE_DISPLAY_DIGEST in snap.issues


# ---------------------------------------------------------------- 终态对账
def test_terminal_body_is_rebuilt_from_durable_and_reconciled():
    """终态正文由 durable 重建；display 与 durable 不一致时报差异、用 durable。"""
    wrong = "The report is regenerated and the test suite failed."
    p = proj.HarnessProjection()
    _long_stream(p,
                 display(1, 1, "The report is ", mode="snapshot"),
                 display(2, 1, wrong, mode="snapshot", complete=True))
    p.apply(text_message(1, AUTHORITATIVE))
    p.apply(terminal(2, proj.TERMINAL_COMPLETED, [{"code": "completed_verified"}],
                     verificationId="verification:v1", finalizationAttempts=1))
    snap = p.snapshot()
    assert snap.body == AUTHORITATIVE
    assert snap.answer_text == AUTHORITATIVE          # 不显示 display 的那一版
    assert proj.ISSUE_DISPLAY_TEXT in snap.issues
    mismatch = [item for item in snap.audit if item["kind"] == proj.ISSUE_DISPLAY_TEXT]
    assert mismatch and mismatch[0]["detail"]["durableChars"] == len(AUTHORITATIVE)


def test_display_text_without_durable_answer_stays_a_draft():
    """只有 display 正文、durable 没有对应消息：草稿就是草稿，不许升格（C8）。"""
    p = proj.HarnessProjection()
    p.apply(display(1, 1, AUTHORITATIVE, mode="snapshot", complete=True))
    p.apply(terminal(2, proj.TERMINAL_FAILED,
                     [{"code": "provider_error", "detail": "stream died"}],
                     finalizationAttempts=1))
    snap = p.snapshot()
    assert snap.body == ""
    assert snap.body_is_draft is True
    assert proj.ISSUE_ANSWER_MISSING in snap.issues


# --------------------------------------------------- 压缩摘要不进正文（purpose）
#: 压缩回合里模型为被切掉的那段写的摘要。它与答案在同一条 `assistant_text` 上逐字节
#: 没有区别，所以判据只能是帧上的 `purpose`（`ipc.schema.json::displayEventFrameParams`）。
SUMMARY_DRAFT = '{"unfinished":["the cut\'s own words"]}'


def test_a_compacted_turn_shows_the_answer_only_and_reports_no_mismatch():
    """压缩过的回合：气泡里没有摘要器的话，完成时也不许误报 `display_text_mismatch`。

    修前的两个后果都在这里钉住：①回合进行中气泡里的草稿含摘要文本；②草稿（摘要+答案）
    与 durable 正文永远不等 ⇒ 每个压缩回合都多报一条一致性告警。

    帧序按**今天**的线缆形状写：每个模型请求各自从 revision 1 开始（`StreamingSink`
    每次请求新建）。哪天线缆改成一条流单调计数，这条用例的帧序号要跟着改 —— 判据
    （摘要不进正文、不参与对账）不变。
    """
    p = proj.HarnessProjection()
    # 压缩请求先说话。每个模型请求的 revision 各从 1 开始（`StreamingSink` 每次请求新建），
    # 所以摘要先占住 1..2 的时候，答案自己的 1..N 还在后面。
    _long_stream(
        p,
        display(1, 1, SUMMARY_DRAFT, purpose=canonical_projection.PURPOSE_COMPACTION_SUMMARY),
        display(2, 2, SUMMARY_DRAFT + " tail",
                purpose=canonical_projection.PURPOSE_COMPACTION_SUMMARY),
    )
    snap = p.snapshot()
    assert SUMMARY_DRAFT not in snap.display_text, "回合进行中的气泡不许出现摘要器的话"
    assert SUMMARY_DRAFT not in snap.draft
    assert snap.draft == "", "摘要不是草稿正文"

    _long_stream(
        p,
        display(1, 1, FRAME_1[0]),
        display(2, 2, FRAME_2[0]),
        display(3, 3, FRAME_3[0]),
        display(4, 4, FRAME_4[0], complete=True),
    )
    p.apply(text_message(1, AUTHORITATIVE))
    p.apply(terminal(2, proj.TERMINAL_COMPLETED, [{"code": "completed_verified"}],
                     verificationId="verification:v1", finalizationAttempts=1))
    snap = p.snapshot()
    assert SUMMARY_DRAFT not in snap.display_text
    assert snap.display_text == AUTHORITATIVE, "草稿就是答案本身，一位不多"
    assert snap.body == AUTHORITATIVE
    assert snap.answer_text == AUTHORITATIVE
    assert proj.ISSUE_DISPLAY_TEXT not in snap.issues, "压缩回合不再误报对账差异"


def test_an_ordinary_turn_draft_is_unchanged_by_the_purpose_field():
    """反向：普通回合的草稿一位不变，而且 `answer` 的草稿照样参与对账（防过度封堵）。"""
    without = proj.HarnessProjection()
    stated = proj.HarnessProjection()
    for frame in (display(1, 1, FRAME_1[0]), display(2, 2, FRAME_2[0]),
                  display(3, 3, FRAME_3[0]), display(4, 4, FRAME_4[0], complete=True)):
        without.apply(frame)
        stated.apply(dict(frame, purpose=canonical_projection.PURPOSE_ANSWER))
    for projection in (without, stated):
        snap = projection.snapshot()
        assert snap.display_text == AUTHORITATIVE
        assert snap.draft == AUTHORITATIVE
        assert snap.body_is_draft is True
        assert snap.stale is False
    assert stated.snapshot() == without.snapshot(), "同一批字节，两种写法必须同一份投影"

    # `answer` 的草稿仍然要跟 durable 正文对账：真的不一致就仍然报差异。
    lying = proj.HarnessProjection()
    _long_stream(lying,
                 display(1, 1, "The report is ", mode="snapshot",
                         purpose=canonical_projection.PURPOSE_ANSWER),
                 display(2, 1, "The report is regenerated and the test suite failed.",
                         mode="snapshot", complete=True,
                         purpose=canonical_projection.PURPOSE_ANSWER))
    lying.apply(text_message(1, AUTHORITATIVE))
    lying.apply(terminal(2, proj.TERMINAL_COMPLETED, [{"code": "completed_verified"}],
                         verificationId="verification:v1", finalizationAttempts=1))
    snap = lying.snapshot()
    assert snap.answer_text == AUTHORITATIVE
    assert proj.ISSUE_DISPLAY_TEXT in snap.issues


@pytest.mark.parametrize("state,codes,expected_status", [
    (proj.TERMINAL_COMPLETED, [{"code": "completed_verified"}], jobs_mod.STATUS_DONE),
    (proj.TERMINAL_FAILED, [{"code": "internal_error", "detail": "boom"}],
     jobs_mod.STATUS_FAILED),
    (proj.TERMINAL_CANCELLED, [{"code": "user_cancelled", "detail": "stop"}],
     jobs_mod.STATUS_CANCELLED),
    (proj.TERMINAL_BUDGET, [{"code": "budget_tokens", "detail": "tokens exhausted"}],
     jobs_mod.STATUS_FAILED),
])
def test_terminal_clears_job_note_for_every_terminal_state(state, codes, expected_status):
    """L6：面板与 job 终态 `progressState=ended`，`note` 必须清空。"""
    over = {"verificationId": "verification:v1"} if state == proj.TERMINAL_COMPLETED else {}
    p = proj.HarnessProjection()
    feed(p,
         durable("user_intent", {"submissionId": "submission:s1"}, 1),
         tool_call(2, "operation:o1"),
         transition(3, "operation:o1", "started"),
         display(1, 1, "写到一半", stream=proj.STREAM_ANSWER),
         terminal(4, state, codes, finalizationAttempts=1, **over))
    snap = p.snapshot()
    job = snap.job_view()
    assert job["status"] == expected_status
    assert job["note"] == ""
    assert job["progress_state"] == proj.PROGRESS_ENDED
    assert snap.progress_state == proj.PROGRESS_ENDED
    # 运行期那一份必须是运行态的，否则这条断言等于没测。
    assert snap.note == ""


def test_running_job_reports_activity_not_a_finished_answer():
    p = proj.HarnessProjection()
    feed(p,
         durable("user_intent", {"submissionId": "submission:s1"}, 1),
         tool_call(2, "operation:o1"),
         transition(3, "operation:o1", "started"))
    job = p.snapshot().job_view()
    assert job["status"] == jobs_mod.STATUS_RUNNING
    assert job["note"]
    assert job["progress_state"] == proj.PROGRESS_RUNNING
    assert job["progress"] is None      # 没有百分比就不编一个


# ---------------------------------------------------------------- 思考偏好
def test_reasoning_is_collapsed_by_default_and_the_preference_survives():
    p = proj.HarnessProjection()
    p.apply(display(1, 1, "第一步：", stream=proj.STREAM_REASONING))
    p.apply(display(2, 2, "先看报告。", stream=proj.STREAM_REASONING))
    snap = p.snapshot()
    assert snap.reasoning == "第一步：先看报告。"
    assert p.reasoning_expanded is False

    p.set_reasoning_expanded(True)
    assert p.reasoning_expanded is True
    # 展开偏好跨增量保持：后续思考照常累积进同一份推理。
    p.apply(display(3, 3, "然后跑测试。", stream=proj.STREAM_REASONING))
    assert p.snapshot().reasoning == "第一步：先看报告。然后跑测试。"
    # 新投影带着记下来的偏好重建（重连/重开）：偏好不落盘也不丢。
    assert proj.HarnessProjection(reasoning_expanded=True).reasoning_expanded is True
    p.set_reasoning_expanded(False)
    assert p.reasoning_expanded is False
    # 收起只是显示档位，思考正文本身不因此丢失。
    assert p.snapshot().reasoning == "第一步：先看报告。然后跑测试。"


def test_durable_reasoning_replaces_the_display_copy_instead_of_doubling():
    p = proj.HarnessProjection()
    p.apply(display(1, 1, "先看报告。", stream=proj.STREAM_REASONING))
    p.set_reasoning_expanded(True)
    p.apply(reasoning_message(1, "先看报告。", finish="stop"))
    assert p.snapshot().reasoning == "先看报告。"


# ---------------------------------------------------------------- 工具进度/审批
def test_tool_progress_approval_and_failure_are_consistent():
    p = proj.HarnessProjection()
    feed(p,
         tool_call(1, "operation:o1", name="write_file", effect="write"),
         transition(2, "operation:o1", "authorized", from_state="intent"),
         durable("permission_decision", {
             "requestId": "request:perm1",
             "decision": "ask",
             "decisionReason": "config_ask",
             "ruleSource": "policy_config",
             "permissionRevision": 3,
             "hardGuard": {"evaluated": True, "verdict": "ask", "ruleIds": []},
             "targetBinding": {"normalizedTarget": "/tmp/a.txt",
                               "toolImplementationVersion": "1.0.0",
                               "operationId": "operation:o1"},
         }, 3),
         {"jsonrpc": "2.0", "method": "approval.request", "params": {
             "identity": dict(IDENTITY), "requestId": "request:perm1",
             "approvalRevision": 1, "expiresAt": "2026-02-01T10:05:00Z",
             "targetDigest": "sha256:" + "c" * 64,
             "summary": "写文件 /tmp/a.txt", "options": ["allow", "deny"],
             "notificationId": "notification:n1"}})
    snap = p.snapshot()
    assert snap.tools[0].state == "authorized"
    assert snap.tools[0].needs_approval is True
    assert len(snap.pending_approvals) == 1
    assert snap.note == proj.NOTE_APPROVAL
    assert snap.can_cancel is True

    # 重连重投同一条审批：同一个 notificationId 只算一条（K7）。
    p.apply({"jsonrpc": "2.0", "method": "approval.request", "params": {
        "identity": dict(IDENTITY), "requestId": "request:perm1",
        "approvalRevision": 1, "expiresAt": "2026-02-01T10:05:00Z",
        "targetDigest": "sha256:" + "c" * 64,
        "summary": "写文件 /tmp/a.txt", "options": ["allow", "deny"],
        "notificationId": "notification:n1", "redelivered": True}})
    assert len(p.snapshot().pending_approvals) == 1

    # 用户允许 → 审批消失，工具继续跑；随后失败（timeout）→ 行上给出"可重试"。
    p.apply(durable("permission_decision", {
        "requestId": "request:perm1", "decision": "allow",
        "decisionReason": "user_approval", "ruleSource": "user_approval",
        "permissionRevision": 4,
        "hardGuard": {"evaluated": True, "verdict": "allow", "ruleIds": []},
        "targetBinding": {"normalizedTarget": "/tmp/a.txt",
                          "toolImplementationVersion": "1.0.0",
                          "operationId": "operation:o1"},
        "approval": {"approvalId": "approval:a1", "responseKind": "approved",
                     "respondedBy": "user", "respondedAt": "2026-02-01T10:01:00Z",
                     "permissionRevision": 4},
    }, 4))
    p.apply(transition(5, "operation:o1", "started", from_state="authorized"))
    p.apply(tool_result(6, "operation:o1", "failed", errorClass="timeout",
                        summary="写超时"))
    snap = p.snapshot()
    assert snap.pending_approvals == ()
    assert snap.tools[0].approval == proj.APPROVAL_APPROVED
    assert snap.tools[0].outcome == "failed"
    assert snap.tools[0].can_retry is True


# ---------------------------------------------------------------- 诊断帧
def test_diagnostic_frames_never_touch_the_body():
    p = proj.HarnessProjection()
    p.apply(display(1, 1, "正文的一部分", mode="snapshot"))
    p.apply({"class": "diagnostic", "identity": dict(IDENTITY), "kind": "progress",
             "percent": 40, "droppedSinceLast": 3, "note": "read_file"})
    snap = p.snapshot()
    assert snap.display_text == "正文的一部分"
    assert snap.percent == 40
    assert snap.job_view()["progress"] == 0.4

    # 结构上 diagnostic 没有 text 字段（C6）：真带来一个也不许进正文。
    p.apply({"class": "diagnostic", "identity": dict(IDENTITY), "kind": "log",
             "percent": None, "droppedSinceLast": 0, "text": "不该出现在正文里"})
    after = p.snapshot()
    assert after.display_text == "正文的一部分"
    assert "不该出现在正文里" not in after.answer_text
    assert proj.ISSUE_DIAGNOSTIC_TEXT in after.issues
    assert after.percent == 40          # None 不覆盖已有读数，也不清零


# ---------------------------------------------------------------- 摘要与摘要指纹
def test_projection_digest_matches_the_contract_vectors():
    """`g1-cjson-v1` 摘要：`turn-lifecycle.json::digestVectors` 两条向量原样复算。"""
    assert proj._cjson_digest({
        "turnId": "turn:t-001", "terminalState": "completed",
        "reasonCodes": [{"code": "completed_verified"}],
    }) == "sha256:6568e611bdfe8d145eccda61e7c86ae202e96984ed1e54917266f9765b7aaa62"
    assert proj._cjson_digest({
        "turnId": "turn:t-003", "terminalState": "cancelled",
        "reasonCodes": [{"code": "user_cancelled", "detail": "stop"}],
    }) == "sha256:a3563694c70443b14fd717a0ae5955a7893150be354f19f82a0f2649fdede8ea"


def test_all_views_reproduce_one_digest_and_one_code_order():
    p = proj.HarnessProjection()
    feed(p, terminal(1, proj.TERMINAL_FAILED, [
        {"code": "tool_policy_denied", "detail": "policy"},
        {"code": "user_cancelled", "detail": "stop"},
    ], finalizationAttempts=1))
    snap = p.snapshot()
    # 主码按产品唯一的裁决顺序挑：用户停下排在被拦下之前。
    assert snap.reason_codes == (reason.REASON_USER_STOPPED, reason.REASON_TOOL_DENIED)
    _assert_one_summary(snap)
    assert snap.projection_digest == proj._cjson_digest({
        "turnId": "turn:t1",
        "terminalState": proj.TERMINAL_FAILED,
        "reasonCodes": [{"code": "tool_policy_denied", "detail": "policy"},
                        {"code": "user_cancelled", "detail": "stop"}],
    })
    # 少一条码 = 另一个摘要：这就是"视图自己算一遍"会漂的可机器判据。
    assert snap.projection_digest != proj._cjson_digest({
        "turnId": "turn:t1",
        "terminalState": proj.TERMINAL_FAILED,
        "reasonCodes": [{"code": "user_cancelled", "detail": "stop"}],
    })


@pytest.mark.parametrize("code,expected", [
    ("completed_verified", reason.REASON_NORMAL_END),
    ("reasoning_only_no_text", reason.REASON_OUTPUT_TRUNCATED),
    ("user_cancelled", reason.REASON_USER_STOPPED),
    # 不是用户按的停止：说"你要我停的"就是假话，一律落"没做成"。
    ("parent_cancelled", reason.REASON_FAILED),
    ("owner_destroyed", reason.REASON_FAILED),
    ("system_timeout", reason.REASON_FAILED),
    ("quiescence_pending", reason.REASON_PENDING_PLAN),
    # 收尾阶段超时没有交出答案，不能说"按已有资料收尾"。
    ("finalization_timeout", reason.REASON_FAILED),
    ("side_effect_unknown_unresolved", reason.REASON_PENDING_PLAN),
    # 判据没判过 ≠ 判据判过没通过（D4.5-A8）：前者落"这一轮没做成"就是假失败。
    ("verification_inconclusive", reason.REASON_VERIFICATION_INCONCLUSIVE),
    # 提交里**没有**判据（第五终态）也不是上面那一格：两档各有自己的码（2026-12-10）。
    ("delivered_without_criteria", reason.REASON_DELIVERED_WITHOUT_CRITERIA),
    ("tool_policy_denied", reason.REASON_TOOL_DENIED),
    ("budget_wall_clock", reason.REASON_TIME_EXHAUSTED),
    # 流看门狗判停：与"我们自己到点了"和"别的什么原因失败了"都分开（见下一条用例）。
    ("stream_idle_timeout", reason.REASON_STREAM_IDLE),
])
def test_harness_reason_codes_map_to_the_product_vocabulary(code, expected):
    assert proj.product_reason_codes([{"code": code}]) == (expected,)


# ------------------------------------------------- 两个"没人判过"的码不许压成一个（2026-12-10）
#
# 修前 `verification_inconclusive`（`failed`，有判据、判不出来）与
# `delivered_without_criteria`（`delivered_unverified`，提交里根本没有判据）映射成**同一个**
# 产品码 `turn_verification_inconclusive`，而终态直接来自 Harness 的 `terminalState`。
# 于是同一个产品码在同一条臂里既对应 `failed` 又对应 `delivered_unverified`：落盘的
# `reasonCodes` 解释不了终端为什么两样。下面三条把这件事钉死：码分开、终态由码解释得回来、
# 原始码不许上用户可见那一行。
UNJUDGED_TERMINALS = (
    ("verification_inconclusive", proj.TERMINAL_FAILED),
    ("delivered_without_criteria", proj.TERMINAL_DELIVERED_UNVERIFIED),
)
#: 两个码各带一句 Harness 原话（真实记录里就有 `detail`，摘要要把它一起绑住）。
UNJUDGED_DETAIL = "no criterion judged this turn"


def _unjudged_snapshot(raw: str, state: str, detail: str = UNJUDGED_DETAIL):
    """一条只带一个原因码的终态事件 → 投影（正文走 durable，不靠 display 草稿）。"""
    projection = proj.HarnessProjection()
    feed(projection, text_message(1, "答复正文"),
         terminal(2, state, [{"code": raw, "detail": detail}]))
    return projection.snapshot()


def _unjudged_digest(raw: str, state: str, detail: str = UNJUDGED_DETAIL) -> str:
    """手工重算的规范摘要：摘要里必须**原样**带着原始码，终态才解释得回来。"""
    return proj._cjson_digest({
        "turnId": "turn:t1",
        "terminalState": state,
        "reasonCodes": [{"code": raw, "detail": detail}],
    })


def test_each_unjudged_code_keeps_its_own_terminal_and_its_own_product_code():
    """① 两个原始码各带各自的终态/产品码/措辞：终态与码一致，且码能反向认出原始码。"""
    seen = {}
    for raw, state in UNJUDGED_TERMINALS:
        snap = _unjudged_snapshot(raw, state)
        # 终态照抄 Harness，投影一个字都不改写（这也是"码必须解释终态"的前提）。
        assert snap.terminal_state == state
        # 原始码 → 产品码走唯一那份映射，产品码不是空、也不是"状态未知"。
        assert snap.reason_codes == (proj.HARNESS_REASON_MAP[raw],), (raw, snap.reason_codes)
        code = snap.reason_codes[0]
        assert code in reason.REASONS, code
        assert code in reason.TERMINATION_ORDER, code
        # 码 → 措辞：两个码**各有各的一句**（压成一个码就必然共用一句）。
        text = terminal_report.state_text_for(code)
        assert text, code
        assert text not in seen, f"{code} 与 {seen[text]} 共用同一句「{text}」"
        seen[text] = code
        # 原始码仍在记录里（原始数组一字不改）：终态因此解释得回来。
        assert [dict(entry)["code"] for entry in snap.harness_reason_codes] == [raw]
        # 落盘的那份规范摘要把原始码一起绑住：换掉原始码就是另一个摘要。
        assert snap.projection_digest == _unjudged_digest(raw, state), raw
    # 反向：两个 (终态, 产品码) 组合互不相同——同一份记录里"码 + 终态"就够定位原始码。
    pairs = {snap.terminal_state: snap.reason_codes[0]
             for snap in (_unjudged_snapshot(raw, state) for raw, state in UNJUDGED_TERMINALS)}
    assert pairs == {proj.TERMINAL_FAILED: reason.REASON_VERIFICATION_INCONCLUSIVE,
                     proj.TERMINAL_DELIVERED_UNVERIFIED: reason.REASON_DELIVERED_WITHOUT_CRITERIA}
    # 也留在"没人判过"这一族里（中性收口：不许被说成没做成、也不许给「再跑一次」）。
    for code in pairs.values():
        assert terminal_report.is_inconclusive(code), code
        assert terminal_report.is_failure_code(code) is False, code


def test_no_product_code_spans_two_terminal_states_without_one_harness_code_behind_it():
    """② 同一个产品码不许在两个终态之间来回，除非引擎自己就这么说。

    判据由**机器生成的**码表驱动（`pet-harness reason-codes` 的快照；用例里先断言它与实时
    导出一致，不建在腐烂的表上），不手抄一份：某个产品码横跨两个终态时，必须有一条原始码
    自己就登记在这两个终态下（`side_effect_unknown_unresolved` 在 cancelled 与 failed 都有，
    所以 `turn_pending_plan` 跨两个终态是引擎的歧义，不是我们丢的信息）。

    唯一的例外是那个**泛化桶** `turn_failed`：它的措辞不含任何具体断言（「这一轮没做成」），
    而 `owner_destroyed` / `parent_cancelled` 这些码本来就没有诚实的产品档可落（见
    `HARNESS_REASON_MAP` 的注释）。例外集合钉成**恰好这一格**，新出现的跨终态码必须
    自己带一条桥接的原始码，不许蹭这一格。
    """
    payload = _snapshot_payload()
    terminals = payload["terminals"]
    # 快照的码集必须与实时导出（没有二进制时是快照自己）一致：这份判据不许建在腐烂的表上。
    assert _codes_in(payload, str(_SNAPSHOT)) == _registered_reason_codes()

    terminals_of_raw: dict[str, set[str]] = {}
    raws_of_product: dict[str, set[str]] = {}
    terminals_of_product: dict[str, set[str]] = {}
    for state, raws in terminals.items():
        for raw in raws:
            terminals_of_raw.setdefault(raw, set()).add(state)
            product = proj.product_reason_codes([{"code": raw}])[0]
            raws_of_product.setdefault(product, set()).add(raw)
            terminals_of_product.setdefault(product, set()).add(state)

    generic_bucket = {reason.REASON_FAILED}
    offenders = []
    for product, states in sorted(terminals_of_product.items()):
        if len(states) < 2:
            continue
        bridged = any(terminals_of_raw[raw] >= states for raw in raws_of_product[product])
        if not bridged and product not in generic_bucket:
            offenders.append((product, sorted(states), sorted(raws_of_product[product])))
    assert offenders == [], (
        "这些产品码横跨两个终态，却没有任何一条原始码同时登记在这两个终态下："
        f"{offenders}；要么把它拆成两个产品码，要么让它落到泛化桶")


def test_the_user_visible_unjudged_line_never_leaks_the_raw_code():
    """③ 原始码只进明细/工具提示：状态行与结论行说的是人话，不是 `verification_inconclusive`。"""
    for raw, state in UNJUDGED_TERMINALS:
        snap = _unjudged_snapshot(raw, state)
        code = snap.reason_codes[0]
        visible = (snap.summary, terminal_report.state_text_for(code),
                   terminal_report.conclusion_for(code), terminal_report.headline_for(code))
        for text in visible:
            for token in (raw, "delivered_without_criteria", "verification_inconclusive",
                          "turn_", "inconclusive", "criteria", "spec"):
                assert token not in text, f"原始码/内部术语漏到了用户可见行：{text!r}（{token}）"
        # 明细与工具提示**可以**读原话——这一段就是排查入口，只是不许当第一行。
        assert snap.projection_digest == _unjudged_digest(raw, state), raw
        joined = " ".join(visible)
        assert ("已答复" in joined or "结果待确认" in joined), visible
        assert "核验" not in joined and "判据" not in joined, visible


#: 注册表的唯一对外形态：`pet-harness reason-codes` 打出的这个 schema。
_REASON_REGISTRY_COMMAND = "reason-codes"
_REASON_REGISTRY_SCHEMA = "pet-harness.reason-codes/1"


def _registry_payload(text: str, source: str) -> dict:
    """一条 `reason-codes` 输出 → 对象；不是 JSON 或 schema 不对就判红，不猜。"""
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as error:
        raise AssertionError(f"{source} 不是 JSON：{error}") from error
    assert isinstance(payload, dict), f"{source} 应该是 JSON 对象，实际 {type(payload).__name__}"
    assert payload.get("schema") == _REASON_REGISTRY_SCHEMA, (
        f"{source} 的 schema 是 {payload.get('schema')!r}，本文件只认 {_REASON_REGISTRY_SCHEMA!r}")
    return payload


def _codes_in(payload: dict, source: str) -> set[str]:
    """`terminals` 里每个终态一组码 → 码集合；空组、非字符串码都判红。"""
    terminals = payload.get("terminals")
    assert isinstance(terminals, dict) and terminals, f"{source} 缺 terminals 对象"
    codes: set[str] = set()
    for terminal, listed in terminals.items():
        assert isinstance(listed, list) and listed, f"{source} 的 {terminal} 不是非空数组"
        for code in listed:
            assert isinstance(code, str) and code, f"{source} 的 {terminal} 里有非字符串码"
            codes.add(code)
    return codes


#: 随仓库提交的机器生成快照：没有二进制时的兜底（`scripts/ci_harness_registry.py --snapshot`）。
PROJECT_ROOT = Path(__file__).resolve().parents[1]
_SNAPSHOT = PROJECT_ROOT / "tests" / "fixtures" / "harness_reason_codes.json"


def _snapshot_payload() -> dict:
    assert _SNAPSHOT.is_file(), (
        f"兜底快照 {_SNAPSHOT} 不在：跑 `python scripts/ci_harness_registry.py --snapshot "
        f"{_SNAPSHOT.relative_to(PROJECT_ROOT).as_posix()}` 生成并提交")
    payload = _registry_payload(_SNAPSHOT.read_text(encoding="utf-8"), str(_SNAPSHOT))
    provenance = payload.get("provenance")
    assert isinstance(provenance, dict) and provenance.get("command"), (
        f"{_SNAPSHOT} 缺 provenance.command：快照要说得清是哪条命令生成的")
    return payload


def _registered_reason_codes(*, lookup=harness_binary):
    """问二进制：这个 build 会写哪些终态原因码；没有二进制就读随包的机器生成快照。

    真源是可执行文件本身（`pet-harness reason-codes`）。有二进制时**必须**用实时导出，
    并与快照逐一比对——不一致就是快照腐烂，判红并提示重新生成；没有二进制时用快照，
    这样三端（含没有 Harness 的托管 runner）都能核对，而不是跳过。手抄一份映射表仍是
    禁止的：快照由命令生成、带 provenance，并且只要引擎在就用引擎纠正它。

    `PET_HARNESS_REASON_REGISTRY` 指向同一条命令写出的 JSON 时走文件（CI 供给脚本用它
    把"本次核对的注册表"作为可复现参数传进来）；指错仍是判红。
    """
    explicit = os.environ.get("PET_HARNESS_REASON_REGISTRY")
    if explicit:
        source = Path(explicit)
        assert source.is_absolute() and source.is_file(), f"无效的 reason-code 注册表：{source}"
        return _codes_in(_registry_payload(source.read_text(encoding="utf-8"), str(source)),
                         str(source))
    binary = lookup()
    if binary is None:
        return _codes_in(_snapshot_payload(), str(_SNAPSHOT))
    completed = subprocess.run(
        [str(binary), _REASON_REGISTRY_COMMAND],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60)
    where = f"{binary} {_REASON_REGISTRY_COMMAND}"
    assert completed.returncode == 0, (
        f"{where} 退出码 {completed.returncode}：{completed.stderr.strip()!r}；"
        "旧构建没有这个导出，重建 pet-harness")
    live = _codes_in(_registry_payload(completed.stdout, where), where)
    snapshot = _codes_in(_snapshot_payload(), str(_SNAPSHOT))
    assert live == snapshot, (
        f"快照与实时导出不一致：只在快照里 {sorted(snapshot - live)}，"
        f"只在引擎里 {sorted(live - snapshot)}；"
        "跑 `python scripts/ci_harness_registry.py --snapshot "
        "tests/fixtures/harness_reason_codes.json` 刷新并提交")
    return live


def test_every_registered_harness_reason_code_has_a_product_mapping():
    """Harness 的码表按终态封闭（`pet-harness reason-codes`）：一个都不许漏。

    二进制在正文里取一次再传进去：取证清单按调用认证据，写在 `_registered_reason_codes`
    的默认参数里只是一个绑定，这条用例会从清单里静默掉出去。
    """
    binary = harness_binary()
    assert set(proj.HARNESS_REASON_MAP) == _registered_reason_codes(lookup=lambda: binary)


def test_a_missing_binary_falls_back_to_the_committed_snapshot(monkeypatch):
    """没有二进制时读机器生成快照：守卫跟着仓库走，不随一台机器的缺席消失。"""
    monkeypatch.delenv("PET_HARNESS_REASON_REGISTRY", raising=False)
    codes = _registered_reason_codes(lookup=lambda: None)
    assert codes == _codes_in(_snapshot_payload(), str(_SNAPSHOT))
    assert "stream_idle_timeout" in codes


def test_the_committed_snapshot_carries_provenance_and_no_secrets():
    """快照要能自证是哪条命令生成的；provenance 里不许有密钥或本机绝对路径。"""
    payload = _snapshot_payload()
    provenance = payload["provenance"]
    assert provenance["command"] == "pet-harness reason-codes"
    assert provenance.get("generatedAt") or (provenance.get("engine") or {}).get("sha256")
    text = json.dumps(provenance).lower()
    for forbidden in ("api_key", "apikey", "secret", "password", "bearer", "authorization"):
        assert forbidden not in text, f"provenance 里不该出现 {forbidden!r}"
    assert ":\\" not in json.dumps(provenance), "provenance 不该带本机绝对路径"


def test_an_explicit_registry_that_does_not_exist_is_red(tmp_path, monkeypatch):
    """把真源指错是人的错：不许降级成"这台机器没二进制"的兜底。"""
    monkeypatch.setenv("PET_HARNESS_REASON_REGISTRY", str(tmp_path / "reason-codes.json"))
    with pytest.raises(AssertionError, match="无效的 reason-code 注册表"):
        _registered_reason_codes()


def test_the_snapshot_override_reads_the_same_registry_as_the_binary(tmp_path, monkeypatch):
    """快照是命令的输出，不是第二份码表：两条路径必须读出同一组码。"""
    binary = harness_binary()
    assert binary is not None, "这条用例与主守卫一样要求真实二进制"
    completed = subprocess.run(
        [str(binary), _REASON_REGISTRY_COMMAND],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60)
    assert completed.returncode == 0, completed.stderr
    snapshot = tmp_path / "reason-codes.json"
    snapshot.write_text(completed.stdout, encoding="utf-8")
    monkeypatch.setenv("PET_HARNESS_REASON_REGISTRY", str(snapshot))
    assert _registered_reason_codes() == _registered_reason_codes(lookup=lambda: binary)


@pytest.mark.parametrize("text, fragment", [
    ("not json", "不是 JSON"),
    ('{"schema": "pet-harness.reason-codes/0", "terminals": {"failed": ["x"]}}', "只认"),
    (f'{{"schema": "{_REASON_REGISTRY_SCHEMA}", "terminals": {{}}}}', "缺 terminals"),
    (f'{{"schema": "{_REASON_REGISTRY_SCHEMA}", "terminals": {{"failed": []}}}}',
     "不是非空数组"),
    (f'{{"schema": "{_REASON_REGISTRY_SCHEMA}", "terminals": {{"failed": [1]}}}}',
     "非字符串码"),
])
def test_a_malformed_export_is_red(text, fragment):
    """形状不对的导出不许被当成一份空码表——那会让"一个都不许漏"恒真。"""
    with pytest.raises(AssertionError, match=fragment):
        _codes_in(_registry_payload(text, "test"), "test")


def test_the_idle_watchdog_code_is_recognised_end_to_end():
    """`stream_idle_timeout` 喂进来：**不许**再落进「状态未知」，两句话都要是人话。

    这是"同一版本自己发的东西自己不认识"那种缺陷：Harness 的流看门狗判停之后写下这个码，
    而产品侧没写它的映射，于是状态行变成「状态未知 · 没有可识别的结论」+ 一句"建议升级
    助手"——同一屏上 job 说"失败"、状态行说"不认识原因"。判据取**整条投影**（不是只测
    映射表）：面板/气泡/job 读的就是这一份。
    """
    p = proj.HarnessProjection()
    feed(p, terminal(1, proj.TERMINAL_FAILED, [{"code": "stream_idle_timeout"}]))
    snap = p.snapshot()

    assert reason.REASON_STATE_UNKNOWN not in snap.reason_codes, (
        f"本版本自己写的码被当成了认不出：{snap.reason_codes}")
    assert snap.reason_codes[0] == reason.REASON_STREAM_IDLE

    state, headline = snap.summary, terminal_report.headline_for(snap.reason_codes[0])
    # 状态行说清"被中断 + 网络那头没响应"，不许出现任何内部码/术语
    for text in (state, headline):
        assert text, "状态行与结论行都不许是空串"
        assert "状态未知" not in text
        for token in ("stream_idle_timeout", "idle", "timeout", "turn_", "reasoncode"):
            assert token not in text.lower(), f"内部术语漏到了界面上：{text}"
    # 状态行 / 结论行都是**人话**：说得出发生了什么，而不只说"没做成"
    assert "网络" in state and "中断" in state, state
    assert "网络" in headline and "中断" in headline, headline
    # 认得出的码不该触发"升级助手"那段排查话术
    assert terminal_report.unknown_code_detail(snap.harness_reason_codes) != snap.summary_detail
    # 结局仍按终态如实说：这一轮没做成（不是完成，也不是停下）
    assert snap.delivery_status == proj.DELIVERY_FAILED
    assert snap.outcome == "failed"
    assert snap.summary_kind == "failed"
    _assert_one_summary(snap)


def test_the_idle_watchdog_code_is_not_worded_as_a_time_budget_end():
    """它与"我们自己的时间用完了"是两件事：那一档说"已按现有资料回答"，这一档没答复。"""
    idle = terminal_report.state_text_for(reason.REASON_STREAM_IDLE)
    assert idle != terminal_report.state_text_for(reason.REASON_TIME_EXHAUSTED)
    assert idle != terminal_report.state_text_for(reason.REASON_FAILED)
    # 每一档的状态行都两两不同（`_TEXTS` 的唯一性由终态码表那一批钉住，这里钉这一档）
    known = {code: terminal_report.state_text_for(code) for code in reason.REASONS}
    assert list(known.values()).count(idle) == 1


def test_lifecycle_record_finalization_block_is_read_as_attempts():
    """`finalization.attempts`（生命周期记录形状）与 `finalizationAttempts` 同义。"""
    p = proj.HarnessProjection()
    p.apply(durable("turn_terminal", {
        "turnId": "turn:t1",
        "terminalState": proj.TERMINAL_CANCELLED,
        "reasonCodes": [{"code": "user_cancelled", "detail": "stop"}],
        "finalization": {"attempts": 1, "phaseRequired": True, "phaseCompleted": True},
        "quiescence": {"cancelRequested": True, "logicalResultSettled": True,
                       "executionQuiescent": True, "sideEffectUnknown": False},
    }, 1))
    snap = p.snapshot()
    assert snap.finalization_attempts == 1
    assert proj.ISSUE_TERMINAL_CONTRADICTION in snap.issues


# ---------------------------------------------------------------- 健壮性
def test_unknown_shapes_are_audited_instead_of_guessed():
    p = proj.HarnessProjection()
    assert p.apply(None) is False
    assert p.apply({}) is False
    assert p.apply({"method": "no.such.method", "params": {}}) is False
    assert p.apply({"class": "display", "identity": dict(IDENTITY)}) is False
    snap = p.snapshot()
    assert snap.body == ""
    assert snap.audit                       # 都留下了对账材料
    assert snap.phase == proj.PHASE_IDLE


def test_events_from_another_session_are_ignored():
    p = proj.HarnessProjection()
    p.apply(text_message(1, "第一轮的正文"))
    p.apply(durable("model_message", {
        "requestId": "request:r2", "providerId": "provider-a", "modelId": "model-a-1",
        "finishReason": "stop", "blocks": [{"kind": "text", "text": "别的会话"}],
    }, 2, sessionId="session:other"))
    snap = p.snapshot()
    assert snap.body == "第一轮的正文"
    assert proj.ISSUE_FOREIGN in snap.issues


def test_resync_notice_discards_the_display_draft_but_keeps_durable_truth():
    p = proj.HarnessProjection()
    p.apply(text_message(1, "已经落库的正文"))
    p.apply(display(1, 1, "草稿", mode="snapshot"))
    p.apply({"jsonrpc": "2.0", "method": "server.notice", "params": {
        "kind": "cursor_expired", "detail": "retention", "resync": "full_required"}})
    snap = p.snapshot()
    assert snap.resync_required is True
    assert snap.display_text == ""
    assert snap.body == "已经落库的正文"
    # 全量重同步是**连接侧**的处置（`client.resync` / `repair_gaps`）；投影只报"这份
    # 投影现在不能信"，并如实说明草稿已经丢掉、durable 正文还在。
    assert p.projection.resync_required is True
    assert p.projection.display_gap is False


def test_audit_and_tool_rows_are_bounded():
    """投影是旁路：畸形流不许把内存/界面撑爆（两个上限各一条判据）。"""
    p = proj.HarnessProjection()
    for index in range(proj.AUDIT_LIMIT + 20):
        p.apply({"method": f"no.such.method.{index}", "params": {}})
    assert len(p.snapshot().audit) == proj.AUDIT_LIMIT

    q = proj.HarnessProjection()
    for index in range(proj.MAX_TOOL_ROWS + 5):
        q.apply(tool_call(index + 1, f"operation:o{index}"))
    rows = q.snapshot().tools
    assert len(rows) == proj.MAX_TOOL_ROWS
    assert rows[-1].operation_id == f"operation:o{proj.MAX_TOOL_ROWS + 4}"


def test_reconciled_operation_stops_saying_outcome_unknown():
    """"结果未知"被核对清了就按事实落地；未知那档才不许重试，核对过的不一样。"""
    p = proj.HarnessProjection()
    feed(p,
         tool_call(1, "operation:o1", name="write_file", effect="write"),
         transition(2, "operation:o1", "started"),
         tool_result(3, "operation:o1", "outcome_unknown", pairState="audit_only"))
    unknown = p.snapshot()
    assert unknown.tools[0].outcome == "outcome_unknown"
    assert unknown.tools[0].can_retry is False

    p.apply(durable("operation_transition", {
        "operationId": "operation:o1",
        "fromState": "unknown",
        "toState": "reconciled",
        "reconcile": {"method": "file_version_check", "resolvedState": "not_executed"},
    }, 4))
    reconciled = p.snapshot()
    assert reconciled.tools[0].state == "reconciled"
    assert reconciled.tools[0].outcome == "not_started"
    assert reconciled.tools[0].can_retry is True
    assert any(item["kind"] == "reconciled" for item in reconciled.audit)


def test_snapshot_is_immutable_and_independent_of_later_events():
    p = proj.HarnessProjection()
    p.apply(text_message(1, "第一段"))
    frozen = p.snapshot()
    p.apply(text_message(2, "第一段第二版"))
    assert frozen.body == "第一段"
    assert p.snapshot().body == "第一段第二版"
    with pytest.raises(Exception):
        frozen.body = "改不动"      # frozen dataclass：调用方改不了投影


# ---------------------------------------------------------------- 单一折叠（R2-Wiring）
def _wiring_events():
    return [
        durable("user_intent", {"submissionId": "submission:s1"}, 1),
        tool_call(2, "operation:o1", name="write_file", effect="write"),
        transition(3, "operation:o1", "started"),
        tool_result(4, "operation:o1", "succeeded", summary="wrote it"),
        text_message(5, AUTHORITATIVE),
        terminal(6, proj.TERMINAL_COMPLETED, [{"code": "completed_verified"}],
                 verificationId="verification:v1", finalizationAttempts=1),
    ]


def test_the_view_does_not_fold_events_of_its_own():
    """R2-Wiring：折叠只有一处（canonical），视图只产说法。

    同一批线缆消息，一路经 canonical（`apply_wire`）再建视图，一路经视图的
    `apply()`（它只是转发），两条路的正文/工具行/摘要/摘要指纹必须逐字相同。
    若哪天有人在视图里又写一遍覆盖算术或去重，这条会立刻红——那正是"两套投影"的
    入场信号。
    """
    direct_canonical = canonical_projection.SessionProjection()
    for message in _wiring_events():
        canonical_projection.apply_wire(direct_canonical, message)
    direct = proj.HarnessProjection(direct_canonical).snapshot()

    through_view = proj.HarnessProjection()
    for message in _wiring_events():
        through_view.apply(message)
    snapshot = through_view.snapshot()

    assert snapshot.projection_digest == direct.projection_digest
    assert snapshot.body == direct.body == AUTHORITATIVE
    assert snapshot.summary == direct.summary
    assert snapshot.tools == direct.tools
    assert snapshot.streams == direct.streams
    assert snapshot.issues == direct.issues


def test_gap_detection_and_fetch_belong_to_the_connection_side_only():
    """洞的判定与补齐请求在连接侧；表现层没有第二套折叠入口，也没有第二套补洞。"""
    view = proj.HarnessProjection()
    for name in ("apply_durable", "apply_display", "apply_diagnostic",
                 "take_fetch_request", "_streams", "_seen"):
        assert not hasattr(view, name), f"表现层不该有 {name}（那是连接侧的折叠）"
    # 它唯一的事件入口是转发给 canonical。
    assert view.apply(display(1, 1, "x")) is True
    assert view.projection.display_text() == "x"
    # 洞由 canonical 报告，视图只是读出来。
    view.apply(display(3, 3, "z"))
    assert view.projection.display_gap is True
    assert view.snapshot().needs_durable_fetch is True
