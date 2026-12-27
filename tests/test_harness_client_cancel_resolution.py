# -*- coding: utf-8 -*-
"""D4.5-A6：客户端读取消裁决记录（`cancel_resolution`）的纯函数层。

裁决（`evidence/45/D4.5-A6-FINAL-BOUNDARIES-2026-11-14.md` §2）要求 `serve` 客户端
**读到与持久记录相同的 19 字段**、和回合关联、非取消回合不出现，并且"读不到"不能被
当成"没有问题"。这些断言全部不需要子进程：投影吃 durable 事件，客户端方法吃被替换的
`_request`，两者都不碰真实环境。
"""
from __future__ import annotations

import json

import pytest

from pet.harness_client import HarnessClient, HarnessProtocolError, HarnessRpcError
from pet.harness_client.projection import (
    AUDIT_CANCEL_RESOLUTION,
    CANCEL_RESOLUTION_CATEGORY,
    CANCEL_RESOLUTION_FIELDS,
    DurableEvent,
    EventIdentity,
    SessionProjection,
)

from tests.test_harness_client_support import make_identity

SESSION = "session:cancel-res"
BRANCH = "branch:main"
TURN = "turn:t-100"


def _identity(turn: str = TURN) -> EventIdentity:
    return EventIdentity(
        profile_id="profile:local",
        backend_id="backend:local-harness",
        session_id=SESSION,
        branch_id=BRANCH,
        instance_id="instance:i1",
        instance_epoch=1,
        turn_id=turn,
    )


def _record(**overrides) -> dict:
    """一份真实的 19 字段记录（取自 A6 的 cooperative 形状）。"""
    record = {
        "cancelReason": "user_stop",
        "requestedBy": "user",
        "requestedAt": "2026-11-14T03:00:00Z",
        "ackAt": "2026-11-14T03:00:00.400Z",
        "quiescentAt": "2026-11-14T03:00:04Z",
        "summaryKind": "deterministic_no_model",
        "modelCallsAfterCancel": 0,
        "finalizationAttemptsAfterCancel": 0,
        "toolResolutions": [
            {
                "operationId": "operation:op-1",
                "toolName": "fs.read",
                "effectClass": "read",
                "toolState": "committed_before_cancel",
                "outcome": "succeeded",
                "pairState": "paired",
                "syntheticResult": False,
                "executionQuiescent": True,
                "leaseReleased": True,
                "sideEffectUnknown": False,
                "reconcileRequired": False,
                "lateResultPolicy": "not_applicable",
                "quiescentAt": None,
            }
        ],
        "partialResultsDigest": "sha256:" + "a" * 64,
        "partialResultsRef": None,
        "logicalResultSettled": True,
        "executionQuiescent": True,
        "sideEffectUnknown": False,
        "gracefulWindowMs": 0,
        "forcedTermination": False,
        "cascadedChildTurns": 0,
        "reconcileOwner": "current_process",
        "partialFacts": ["operation:operation:op-1:succeeded:sha256:" + "b" * 64],
        "quiescenceAttested": True,
    }
    record.update(overrides)
    return record


def _durable(sequence: int, category: str, payload: dict, turn: str = TURN) -> DurableEvent:
    identity = _identity(turn)
    envelope = {
        "eventId": f"event:{sequence}",
        "schemaVersion": "g1-events-v1",
        "category": category,
        "identity": {
            "profileId": identity.profile_id,
            "backendId": identity.backend_id,
            "sessionId": identity.session_id,
            "branchId": identity.branch_id,
            "instanceId": identity.instance_id,
            "instanceEpoch": identity.instance_epoch,
            "turnId": identity.turn_id,
        },
        "sequence": sequence,
        "recordedAt": "2026-11-14T03:00:00.500Z",
        "payload": payload,
    }
    return DurableEvent(
        identity=identity,
        sequence=sequence,
        category=category,
        payload=payload,
        envelope=envelope,
    )


def _terminal(sequence: int, turn: str = TURN) -> DurableEvent:
    return _durable(
        sequence,
        "turn_terminal",
        {
            "turnId": turn,
            "terminalState": "cancelled",
            "reasonCodes": [{"code": "user_cancelled"}],
            "quiescence": {
                "cancelRequested": True,
                "logicalResultSettled": True,
                "executionQuiescent": True,
                "sideEffectUnknown": False,
            },
        },
        turn,
    )


# ------------------------------------------------------------------ 投影层
def test_projection_keeps_the_record_a_client_could_act_on():
    projection = SessionProjection(_identity().session())
    projection.apply_durable(_durable(1, "user_intent", {"text": "读文件然后跑长探针"}))
    projection.apply_durable(_terminal(2))
    projection.apply_durable(_durable(3, CANCEL_RESOLUTION_CATEGORY, _record()))

    entry = projection.cancel_resolution()
    assert entry is not None, "the record arrives after the terminal by design"
    assert entry["turnId"] == TURN
    assert entry["sequence"] == 3
    record = entry["record"]
    assert tuple(record.keys()).__contains__("partialFacts")
    for name in CANCEL_RESOLUTION_FIELDS:
        assert name in record, f"the client-visible record lost {name}"
    assert record["partialFacts"] == _record()["partialFacts"]
    assert record["toolResolutions"] == _record()["toolResolutions"]
    # 它不该被记成"迟到事件"：终态之后发布是设计，不是乱序。
    assert projection.issue_codes() == ()


def test_a_turn_that_was_not_cancelled_has_no_record():
    projection = SessionProjection(_identity().session())
    projection.apply_durable(_durable(1, "user_intent", {"text": "no tools"}))
    projection.apply_durable(_terminal(2))
    assert projection.cancel_resolution() is None


def test_an_owner_destroy_record_does_not_project_quiescence():
    projection = SessionProjection(_identity().session())
    projection.apply_durable(_terminal(1))
    projection.apply_durable(
        _durable(
            2,
            CANCEL_RESOLUTION_CATEGORY,
            _record(
                cancelReason="owner_destroy",
                requestedBy="owner_process",
                quiescenceAttested=False,
                executionQuiescent=False,
                reconcileOwner="next_start",
                quiescentAt=None,
            ),
        )
    )
    entry = projection.cancel_resolution()
    assert entry is not None
    assert entry["record"]["quiescenceAttested"] is False
    assert entry["record"]["executionQuiescent"] is False
    assert entry["record"]["reconcileOwner"] == "next_start"


def test_a_malformed_record_is_an_issue_not_an_answer():
    projection = SessionProjection(_identity().session())
    broken = _record()
    broken.pop("toolResolutions")
    projection.apply_durable(_terminal(1))
    projection.apply_durable(_durable(2, CANCEL_RESOLUTION_CATEGORY, broken))

    assert projection.cancel_resolution() is None
    assert AUDIT_CANCEL_RESOLUTION in projection.issue_codes()


# ------------------------------------------------------------------ 客户端层
def _client() -> HarnessClient:
    client = HarnessClient(transport=object())  # type: ignore[arg-type]
    client.hello = type(  # type: ignore[assignment]
        "Hello",
        (),
        {"instance_id": "instance:i1", "instance_epoch": 1},
    )()
    return client


def _fetch_page(events, *, from_sequence=1, exhausted=True, high=99):
    return {
        "kind": "fetch",
        "events": [
            {"sequence": event.sequence, "envelope": event.envelope} for event in events
        ],
        "nextSequence": from_sequence + max(len(events), 1),
        "highWatermark": high,
        "exhausted": exhausted,
    }


def test_client_reads_the_record_over_event_fetch(monkeypatch):
    client = _client()
    calls: list[tuple[str, dict]] = []

    def fake_request(method, params, timeout=None):
        calls.append((method, dict(params)))
        return _fetch_page(
            [
                _durable(1, "user_intent", {"text": "hi"}),
                _terminal(2),
                _durable(3, CANCEL_RESOLUTION_CATEGORY, _record()),
            ]
        )

    monkeypatch.setattr(client, "_request", fake_request)
    result = client.cancel_resolution(make_identity(SESSION), turn_id=TURN)
    assert result is not None
    assert result["record"]["cancelReason"] == "user_stop"
    assert result["eventId"] == "event:3"
    assert calls and calls[0][0] == "event.fetch"
    assert calls[0][1]["identity"]["sessionId"] == SESSION


def test_client_returns_none_only_after_a_complete_read(monkeypatch):
    client = _client()
    monkeypatch.setattr(
        client, "_request", lambda *a, **k: _fetch_page([_terminal(1)], high=1)
    )
    assert client.cancel_resolution(make_identity(SESSION), turn_id=TURN) is None


def test_a_failed_read_raises_instead_of_answering_none(monkeypatch):
    client = _client()

    def failing_request(*_args, **_kwargs):
        raise HarnessRpcError(-32010, "storage_unavailable", "store is gone")

    monkeypatch.setattr(client, "_request", failing_request)
    with pytest.raises(HarnessRpcError):
        client.cancel_resolution(make_identity(SESSION), turn_id=TURN)


def test_a_read_that_could_not_finish_is_not_an_absence(monkeypatch):
    client = _client()

    def never_finishes(*_args, **_kwargs):
        page = _fetch_page([], from_sequence=1, exhausted=False, high=500)
        page["nextSequence"] = 2
        return page

    monkeypatch.setattr(client, "_request", never_finishes)
    with pytest.raises(HarnessProtocolError):
        client.cancel_resolution(make_identity(SESSION), turn_id=TURN, max_pages=3)


def test_an_incomplete_record_on_the_wire_is_a_protocol_error(monkeypatch):
    client = _client()
    broken = _record()
    broken.pop("executionQuiescent")
    monkeypatch.setattr(
        client,
        "_request",
        lambda *a, **k: _fetch_page([_durable(1, CANCEL_RESOLUTION_CATEGORY, broken)]),
    )
    with pytest.raises(HarnessProtocolError):
        client.cancel_resolution(make_identity(SESSION), turn_id=TURN)


def test_the_record_of_another_turn_is_not_returned(monkeypatch):
    client = _client()
    monkeypatch.setattr(
        client,
        "_request",
        lambda *a, **k: _fetch_page(
            [_durable(1, CANCEL_RESOLUTION_CATEGORY, _record(), turn="turn:other")]
        ),
    )
    assert client.cancel_resolution(make_identity(SESSION), turn_id=TURN) is None


def test_the_method_refuses_to_guess_which_turn_it_is_about():
    client = _client()
    with pytest.raises(HarnessProtocolError):
        client.cancel_resolution(make_identity(SESSION))
