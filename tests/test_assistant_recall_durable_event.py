# -*- coding: utf-8 -*-
"""消息撤回：真实 `DurableEvent` 的锚点 id 在信封 `eventId` 里（不在事件属性上）。

修前 `message_recall` 只读 `event.event_id`：真实投影事件没有这个属性，于是
`intents()` 返回空、`anchor_event()` 返回 `None`，不显式传 `anchor_event_id`
就永远召不回。本文件钉住：

1. `durable_from_envelope` 构造的真实 `user_intent` 能被读出身份与锚点；
2. 历史测试替身（只有 `event_id` 属性、没有信封）仍然兼容；
3. 插话（`intentKind=steering`）仍被排除，同一回合只取首条用户消息；
4. 公共缝：`recall_message()` 不显式传 `anchor_event_id` 时，真实投影里的
   `envelope["eventId"]` 会被送到 `turn.recall`。
"""

from __future__ import annotations

from types import SimpleNamespace

from pet.assistant import message_recall as recall_mod  # noqa: E402
from pet.harness_client.projection import DurableEvent, durable_from_envelope  # noqa: E402
from tests.test_assistant_message_recall import _FakeRecorder, _panel  # noqa: E402


_IDENTITY = {
    "profileId": "profile:test",
    "backendId": "backend:test",
    "sessionId": "session:test",
    "branchId": "branch:main",
}


def _envelope(category, turn_id, sequence, event_id, payload=None):
    return {
        "eventId": event_id,
        "schemaVersion": "g1-events-v1",
        "category": category,
        "identity": dict(_IDENTITY, turnId=turn_id),
        "sequence": sequence,
        "watermark": {"stage": "published"},
        "recordedAt": "2026-12-14T10:00:00Z",
        "payload": payload if payload is not None else {},
    }


def _durable(category, turn_id, sequence, event_id, payload=None) -> DurableEvent:
    return durable_from_envelope(_envelope(category, turn_id, sequence, event_id, payload))


def _user_intent(turn_id, sequence, event_id, *, kind="user_message", preview="发错的这一句"):
    return _durable("user_intent", turn_id, sequence, event_id,
                    {"intentKind": kind, "preview": preview})


def test_real_durable_user_intent_exposes_its_envelope_event_id():
    event = _user_intent("turn:t1", 2, "event:real-intent")
    assert isinstance(event, DurableEvent)
    assert not hasattr(event, "event_id"), "真实 DurableEvent 只有信封，没有 event_id 属性"

    listed = recall_mod.intents([event])
    assert len(listed) == 1, listed
    assert listed[0].turn_id == "turn:t1"
    assert listed[0].event_id == "event:real-intent"
    assert listed[0].text == "发错的这一句"

    anchor = recall_mod.anchor_event([event], "turn:t1")
    assert anchor is not None
    assert anchor["eventId"] == "event:real-intent"
    assert anchor["sequence"] == 2
    assert anchor["payload"] == {"intentKind": "user_message", "preview": "发错的这一句"}


def test_legacy_event_double_with_event_id_attribute_still_works():
    legacy = SimpleNamespace(
        category="user_intent",
        event_id="event:legacy",
        sequence=4,
        identity=SimpleNamespace(turn_id="turn:legacy"),
        payload={"preview": "旧替身的话"},
    )
    listed = recall_mod.intents([legacy])
    assert [item.event_id for item in listed] == ["event:legacy"], listed
    anchor = recall_mod.anchor_event([legacy], "turn:legacy")
    assert anchor is not None and anchor["eventId"] == "event:legacy"


def test_envelope_event_id_takes_priority_when_both_shapes_exist():
    event = SimpleNamespace(
        category="user_intent",
        event_id="event:legacy-should-lose",
        envelope={"eventId": "event:envelope-wins"},
        sequence=6,
        identity=SimpleNamespace(turn_id="turn:both"),
        payload={"preview": "两套都有"},
    )
    listed = recall_mod.intents([event])
    assert [item.event_id for item in listed] == ["event:envelope-wins"], listed
    anchor = recall_mod.anchor_event([event], "turn:both")
    assert anchor is not None and anchor["eventId"] == "event:envelope-wins"


def test_steering_is_still_excluded_and_each_turn_uses_its_first_user_message():
    events = [
        _user_intent("turn:t1", 2, "event:t1-first", preview="第一轮"),
        _user_intent("turn:t2", 3, "event:t2-steer", kind="steering", preview="插话"),
        _user_intent("turn:t2", 4, "event:t2-first", preview="第二轮"),
        _user_intent("turn:t2", 5, "event:t2-second", preview="第二轮重复"),
    ]

    listed = recall_mod.intents(events)
    assert [(item.turn_id, item.event_id) for item in listed] == [
        ("turn:t1", "event:t1-first"),
        ("turn:t2", "event:t2-first"),
    ], listed

    anchor = recall_mod.anchor_event(events, "turn:t2")
    assert anchor is not None
    assert anchor["eventId"] == "event:t2-first", "插话不是这一轮用户消息的锚点"


def test_recall_message_without_explicit_anchor_reads_envelope_event_id(tmp_path):
    recall_mod.reset_in_flight()
    try:
        events = [
            _user_intent("turn:t1", 2, "event:from-envelope", preview="发错的这一句"),
            _durable("turn_terminal", "turn:t1", 3, "event:terminal",
                     {"terminalState": "completed"}),
        ]
        client = _FakeRecorder(events=events, blob="发错的这一句")
        panel, _lane, written, _config = _panel(tmp_path, client=client)

        outcome = recall_mod.recall_message(panel, turn_id="turn:t1")

        assert outcome.ok is True, outcome
        assert ("turn.recall", "turn:t1", "event:from-envelope") in client.calls, client.calls
        assert written["text"] == "发错的这一句"
    finally:
        recall_mod.reset_in_flight()
