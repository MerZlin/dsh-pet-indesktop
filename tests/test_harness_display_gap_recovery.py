# -*- coding: utf-8 -*-
"""D3：display 拒收 → 洞 → durable 正文恢复（产品接线，不是只测 helper）。

背景（`D1.7-ASTRA-RECHECK-2026-11-13.md` §P1-2「D3 测试增强」）：服务端的 display
lane 有双上界（单帧 `maxDisplaySnapshotBytes` + 整条 lane 的 `droppableBytes`），
超限拒收；被拒后客户端下一条 delta 的 `coversFromRevision` 会跨过被丢弃的 revision，
于是 `display_gap_detected` 出现。契约（`contracts/ipc-v1.md:184-201`）允许 display
丢帧，但只允许**由覆盖帧或 durable 重建**恢复——不许把洞两侧文本直接拼接。

这条用例走的是产品真实接线：

* `pet.harness_client.client.HarnessClient._dispatch`（读线程同一条入口）
* `pet.harness_client.projection.SessionProjection.apply_display/apply_durable`
* `pet.assistant.harness_projection.HarnessProjection`（界面读的那份投影）

只替换网络边界（`Transport`），因为这里要证明的是**投影与恢复判据**，不是管道本身
（管道由 `crates/pet-rpc/tests/pipe_flood.rs` 与 `protocol.rs` 的真实连接用例覆盖）。
"""
from __future__ import annotations

from pet.assistant import harness_projection as view_mod
from pet.harness_client import client as client_mod
from pet.harness_client.identity import SessionIdentity
from pet.harness_client.projection import DisplayGapNotice

PROFILE = "profile:d3-gap"
BACKEND = "backend:local-harness"
SESSION = "session:d3-gap"
BRANCH = "branch:main"
TURN = "turn:d3-gap-1"

PART_ONE = "前半段"
PART_TWO = "后半段"
MISSING = "被拒收的中段"
FULL = PART_ONE + MISSING + PART_TWO


class _FakeTransport:
    kind = "fake"
    started = True

    def __init__(self) -> None:
        self.frames: list = []
        self.closed = False

    def start(self) -> None:
        return None

    def send(self, payload) -> None:
        self.frames.append(payload)

    def close(self) -> None:
        self.closed = True


def _identity() -> SessionIdentity:
    return SessionIdentity(
        profile_id=PROFILE, backend_id=BACKEND, session_id=SESSION, branch_id=BRANCH
    )


def _wire_identity(turn_id: str | None = TURN) -> dict:
    wire = {
        "profileId": PROFILE,
        "instanceId": "instance:d3",
        "instanceEpoch": 1,
        "backendId": BACKEND,
        "sessionId": SESSION,
        "branchId": BRANCH,
    }
    if turn_id is not None:
        wire["turnId"] = turn_id
    return wire


def _client() -> tuple[client_mod.HarnessClient, list]:
    transport = _FakeTransport()
    client = client_mod.HarnessClient(transport, profile_id=PROFILE)
    client.hello = client_mod.HelloResult(
        protocol_version="ipc/1",
        min_protocol_version="ipc/1",
        max_protocol_version="ipc/1",
        instance_id="instance:d3",
        instance_epoch=1,
        profile_id=PROFILE,
        endpoint_id="endpoint:d3",
        endpoint_mode="windows-named-pipe",
        features_accepted=(),
        features_rejected=(),
    )
    published: list = []
    client.subscribe(published.append)
    return client, published


def _display_frame(revision: int, covers: int, text: str, *, mode: str = "delta",
                   complete: bool = False) -> dict:
    return {
        "method": "event",
        "params": {
            "class": "display",
            "identity": _wire_identity(None),
            "stream": "assistant_text",
            "revision": revision,
            "coversFromRevision": covers,
            "mode": mode,
            "text": text,
            "complete": complete,
        },
    }


def _durable_frame(sequence: int, category: str, payload: dict) -> dict:
    return {
        "method": "event",
        "params": {
            "class": "durable",
            "sequence": sequence,
            "envelope": {
                "category": category,
                "identity": _wire_identity(),
                "payload": payload,
            },
        },
    }


def _answer_payload(text: str) -> dict:
    return {
        "requestId": "request:d3-1",
        "providerId": "provider-a",
        "modelId": "model-a-1",
        "finishReason": "stop",
        "blocks": [{"kind": "text", "text": text, "truncated": False}],
    }


def _terminal_payload() -> dict:
    return {
        "turnId": TURN,
        "terminalState": "completed",
        "reasonCodes": [{"code": "completed_verified"}],
        "quiescence": {
            "cancelRequested": False,
            "logicalResultSettled": True,
            "executionQuiescent": True,
            "sideEffectUnknown": False,
        },
        "finalizationAttempts": 0,
    }


def test_a_rejected_display_frame_leaves_a_hole_that_only_a_snapshot_or_durable_closes():
    client, published = _client()
    projection = client.projection(_identity())

    client._dispatch(_display_frame(1, 1, PART_ONE))  # noqa: SLF001 - 读线程同一条入口
    client._dispatch(_display_frame(2, 2, PART_TWO))
    assert projection.display_text() == PART_ONE + PART_TWO
    assert projection.display_gap is False

    # 服务端在 writer 取空之后拒收了 rev 3..4（超 lane 预算），下一条 delta 从 5 起：
    # coversFromRevision=5 > 已收 revision 2 + 1 ⇒ 洞。
    client._dispatch(_display_frame(5, 5, MISSING))
    notices = [item for item in published if isinstance(item, DisplayGapNotice)]
    assert len(notices) == 1, published
    assert (notices[0].expected_from, notices[0].got) == (3, 5)

    assert projection.display_gap is True, "洞必须显式可见，不能只记在日志里"
    assert projection.needs_resync is True
    assert projection.display_text() == PART_ONE + PART_TWO, "洞两侧不许直接拼接"

    view = view_mod.HarnessProjection(projection).snapshot()
    assert view.stale is True, "durable 正文还没到，界面必须承认这段草稿不可信"
    assert view.needs_durable_fetch is True

    # durable 权威正文到达：可见正文换成它，草稿不再供文。
    client._dispatch(_durable_frame(1, "user_intent", {
        "submissionId": "submission:d3-1",
        "intentKind": "user_message",
        "sourceKind": "panel",
    }))
    client._dispatch(_durable_frame(2, "model_message", _answer_payload(FULL)))
    client._dispatch(_durable_frame(3, "turn_terminal", _terminal_payload()))

    assert projection.model_text == FULL
    assert projection.terminal_state == "completed"
    view = view_mod.HarnessProjection(projection).snapshot()
    assert view.body == FULL, view.body
    assert view.body_is_draft is False
    assert view.stale is False, "durable 正文到了，界面不该继续挂着'正在补齐'"
    assert view.display_text == PART_ONE + PART_TWO, "display 流本身仍是断的"

    # 洞仍然留在审计面里：事后能查到丢过哪些 revision（不是静默丢字）。
    assert "display_gap_detected" in projection.issue_codes()
    assert projection.display_gap is True

    # 回合已经终态：迟到的 display 帧只入审计，不许改写已经交付的正文
    # （`apply_display` 的 late 分支，既有口径，本批没有放宽）。
    late_before = projection.late_events
    client._dispatch(_display_frame(9, 1, "late lie", mode="snapshot", complete=True))
    assert projection.late_events == late_before + 1
    assert projection.display_text() == PART_ONE + PART_TWO, "迟到帧不许覆盖正文"
    assert projection.model_text == FULL
    assert projection.display_gap is True


def test_a_covering_snapshot_closes_the_hole_before_the_turn_ends():
    """回合还没结束时的第二条恢复路径：`coversFromRevision=1` 的快照重写整条流。"""
    client, _published = _client()
    projection = client.projection(_identity())
    client._dispatch(_display_frame(1, 1, PART_ONE))
    client._dispatch(_display_frame(5, 5, MISSING))
    assert projection.display_gap is True

    view = view_mod.HarnessProjection(projection).snapshot()
    assert view.stale is True

    client._dispatch(_display_frame(9, 1, FULL, mode="snapshot", complete=True))
    assert projection.display_gap is False
    assert projection.needs_resync is False
    assert projection.display_text() == FULL
    view = view_mod.HarnessProjection(projection).snapshot()
    assert view.stale is False
    assert view.display_text == FULL


def test_durable_fetch_closes_a_durable_sequence_hole():
    """durable 侧的洞由 `repair_gaps()` 拉取补齐：拉到的段按序应用，不跳过。"""
    client, _published = _client()
    projection = client.projection(_identity())
    client._dispatch(_durable_frame(1, "user_intent", {
        "submissionId": "submission:d3-1",
        "intentKind": "user_message",
        "sourceKind": "panel",
    }))
    # seq 3 先到，2 还没到：durable 洞。
    client._dispatch(_durable_frame(3, "turn_terminal", _terminal_payload()))
    assert projection.pending_gap == (2, 2)
    assert projection.terminal_state is None, "洞后面的终态不许当成当前终态"

    fetched: list[int] = []

    def fake_request(method, params, timeout=None):
        assert method == "event.fetch", method
        fetched.append(int(params["fromSequence"]))
        return {
            "kind": "fetch",
            "events": [
                {
                    "class": "durable",
                    "sequence": 2,
                    "envelope": {
                        "category": "model_message",
                        "identity": _wire_identity(),
                        "payload": _answer_payload(FULL),
                    },
                }
            ],
            "exhausted": True,
            "nextSequence": 3,
            "highWatermark": 3,
            "delivery": "durable",
        }

    client._request = fake_request  # noqa: SLF001 - 只替换一次网络边界
    client.repair_gaps(_identity())

    assert fetched == [2]
    assert projection.pending_gap is None
    assert projection.model_text == FULL
    assert projection.terminal_state == "completed"
