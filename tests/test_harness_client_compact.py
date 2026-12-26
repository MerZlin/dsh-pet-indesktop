# -*- coding: utf-8 -*-
"""`session.compact` 客户端与助手接线：真实线缆形状、结构化状态与失败。"""
from __future__ import annotations

import pytest

from pet.assistant import harness_session as session_mod
from pet.harness_client.client import (
    COMPACT_STATUSES,
    HarnessClient,
    SessionCompactResult,
)
from pet.harness_client.errors import HarnessProtocolError, HarnessRpcError


def _completed(params):
    return {
        "kind": "sessionCompact",
        "sessionId": params["sessionId"],
        "branchId": params.get("branchId") or "branch:main",
        "status": "completed",
        "summaryRef": {"blobId": "blob:sha256:" + "a" * 64,
                       "digest": "sha256:" + "a" * 64,
                       "totalBytes": 12, "durability": "fsynced"},
        "eventId": "event:compact-1",
        "sequence": 7,
        "contextRevision": 3,
        "reason": "manual",
        "eventRange": {"fromSequence": 1, "toSequence": 6},
        "summarySource": "model",
    }


def _client_with(request):
    client = HarnessClient.__new__(HarnessClient)
    calls = []

    def fake_request(method, params, timeout=None, **_kwargs):
        calls.append((method, dict(params), timeout))
        return request(params)

    client._request = fake_request
    return client, calls


def test_compact_sends_contract_params_and_parses_completed():
    client, calls = _client_with(_completed)
    result = client.compact_session("session:abc", "branch:beta", timeout=9.5)
    assert calls == [(
        "session.compact",
        {"sessionId": "session:abc", "branchId": "branch:beta"},
        9.5,
    )]
    assert isinstance(result, SessionCompactResult)
    assert result.status == "completed"
    assert result.session_id == "session:abc"
    assert result.branch_id == "branch:beta"
    assert result.event_id == "event:compact-1"
    assert result.sequence == 7
    assert result.context_revision == 3
    assert result.reason == "manual"
    assert result.event_range == (1, 6)
    assert result.summary_source == "model"
    assert result.summary_ref["digest"] == "sha256:" + "a" * 64

    client2, calls2 = _client_with(_completed)
    client2.compact_session("session:abc")
    assert calls2 == [("session.compact", {"sessionId": "session:abc"}, None)]


@pytest.mark.parametrize("status", ["empty", "alreadyRunning", "cancelled"])
def test_compact_parses_non_completed_statuses(status):
    client, _calls = _client_with(lambda params: {
        "kind": "sessionCompact",
        "sessionId": params["sessionId"],
        "status": status,
        "detail": "no legal boundary",
    })
    result = client.compact_session("session:abc")
    assert result.status == status
    assert result.detail == "no legal boundary"
    assert result.status in COMPACT_STATUSES


def test_compact_rejects_bad_ids_locally_without_a_request():
    client, calls = _client_with(_completed)
    with pytest.raises(ValueError):
        client.compact_session("not-namespaced")
    with pytest.raises(ValueError):
        client.compact_session("session:abc", "bad-branch")
    assert calls == []


@pytest.mark.parametrize("mutate", [
    lambda value: value.update(kind="other"),
    lambda value: value.update(status="weird"),
    lambda value: value.update(sequence=True),
    lambda value: value.update(sequence=0),
    lambda value: value.update(summaryRef="nope"),
    lambda value: value.update(eventRange={"fromSequence": 1}),
    lambda value: value.update(summarySource="unknown"),
    lambda value: value.update(sessionId="bad"),
    lambda value: value.update(detail=5),
])
def test_compact_rejects_malformed_wire_results(mutate):
    def response(params):
        value = _completed(params)
        mutate(value)
        return value

    client, _calls = _client_with(response)
    with pytest.raises(HarnessProtocolError):
        client.compact_session("session:abc")


def test_compact_busy_rpc_error_is_propagated_as_rpc_error():
    client = HarnessClient.__new__(HarnessClient)

    def fake_request(method, params, timeout=None, **_kwargs):
        assert method == "session.compact"
        raise HarnessRpcError(-32002, "protocol_violation", "branch busy",
                              {"runningTurnId": "turn:x"})

    client._request = fake_request
    with pytest.raises(HarnessRpcError) as caught:
        client.compact_session("session:abc", "branch:main")
    assert caught.value.code == -32002
    assert caught.value.data["runningTurnId"] == "turn:x"


class _CompactClient:
    def __init__(self, result=None):
        self.instance_id = "instance:test"
        self.instance_epoch = 1
        self.calls = []
        self.result = result or SessionCompactResult.from_wire(
            _completed({"sessionId": "session:abc", "branchId": "branch:main"}))

    def call(self, method, params, **_kwargs):
        assert method == "history.memorySources"
        self.calls.append((method, dict(params)))
        return {"kind": "historyMemorySources",
                "authority": {"available": True, "currentBranchId": "branch:main"},
                "sources": []}

    def compact_session(self, session_id, branch_id=None, *, timeout=None):
        self.calls.append(("session.compact", session_id, branch_id, timeout))
        return self.result


def test_harness_assistant_compact_uses_explicit_branch_and_resolves_default():
    assistant = session_mod.HarnessAssistant.__new__(session_mod.HarnessAssistant)
    assistant.profile_id = "profile:local"
    assistant.backend_id = "backend:local-harness"
    client = _CompactClient()
    assistant.client = lambda: client

    result = assistant.compact_session("sess-one", branch_id="branch:beta")
    assert result.status == "completed"
    assert client.calls == [
        ("session.compact", session_mod.session_token("sess-one"), "branch:beta", None),
    ]

    client.calls.clear()
    assistant.compact_session("session:abc")
    assert client.calls[0][0] == "history.memorySources"
    assert client.calls[1] == ("session.compact", "session:abc", "branch:main", None)
