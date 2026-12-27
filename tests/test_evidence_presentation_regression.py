from types import SimpleNamespace

import pet.agent_headless as agent_headless
from pet.assistant import harness_projection as vp_mod
from pet.assistant import harness_session as hs
from pet.assistant import message_recall
from pet.harness_client import projection as cp

NAMESPACED_ID = {
    "profileId": "profile:p1",
    "instanceId": "instance:i1",
    "instanceEpoch": 7,
    "backendId": "backend:local-harness",
    "sessionId": "session:s1",
    "branchId": "branch:b1",
    "turnId": "turn:t1",
}


def _projector_with_full_note(full_text: str):
    sp = cp.SessionProjection()
    sp.apply_diagnostic(
        cp.DiagnosticUpdate(
            identity=cp.EventIdentity.from_wire(NAMESPACED_ID),
            kind="progress",
            note=full_text,
        )
    )
    return sp


class _FakeViewProjection:
    def __init__(self, snapshot):
        self._snapshot = snapshot

    def snapshot(self):
        return self._snapshot


def test_diagnostic_projection_keeps_full_note_alongside_bounded_preview():
    full_text = "Stop checkpoint (continue): " + ("水迹盆地深度与SSR菲涅尔权重细节" * 40)
    sp = _projector_with_full_note(full_text)
    expected_full = full_text.strip()

    assert len(sp.diagnostic_note) <= 160, "UI preview remains bounded (not a magic-number bump)"
    assert getattr(sp, "diagnostic_full_note", None) == expected_full, (
        "canonical projection must retain complete diagnostic note in structured state"
    )
    snap = sp.snapshot()
    assert snap.get("diagnosticFullNote") == expected_full, (
        "snapshot() dict must expose structured diagnosticFullNote"
    )

    ht = object.__new__(hs.HarnessTurn)
    ht.view_projection = _FakeViewProjection(
        vp_mod.Projection(turn_id="turn:t1", terminal_state="")
    )
    ht.canonical = lambda: sp
    view = ht._snapshot_with_checkpoint()
    assert view.note == expected_full[:160], "view.note stays compact preview for UI status row"
    assert getattr(view, "note_full", None) == expected_full, (
        "view snapshot carries complete note_full for JSONL/structured consumers"
    )

    ht.view_projection = _FakeViewProjection(
        vp_mod.Projection(
            turn_id="turn:t1",
            terminal_state="delivered_unverified",
            summary_detail="base detail",
        )
    )
    terminal_view = ht._snapshot_with_checkpoint()
    assert expected_full in (terminal_view.summary_detail or ""), (
        "terminal hover summary_detail expands to the complete checkpoint text, not 160 chars"
    )


def test_agent_headless_status_text_prefers_full_note():
    full_text = "Stop checkpoint (done): " + ("完整结论说明" * 80)
    preview = full_text[:160]
    view = SimpleNamespace(note=preview, note_full=full_text)
    helper = getattr(agent_headless, "_view_status_text", None)
    assert callable(helper), "agent_headless exposes _view_status_text for full status text"
    assert helper(view) == full_text
    legacy_view = SimpleNamespace(note="short note")
    assert helper(legacy_view) == "short note"


def test_message_recall_excludes_machine_notes_even_with_legacy_user_message_kind():
    machine_payload = {
        "intentKind": "user_message",
        "sourceKind": "cli",
        "applicationSource": {"machine": {"subtype": "progress-warning"}},
        "text": "Consecutive failure warning: fs.edit failed 3 times",
    }
    human_payload = {"intentKind": "user_message", "sourceKind": "cli", "text": "real human ask"}
    steering_payload = {"intentKind": "steering", "sourceKind": "integration", "text": "human steer"}

    assert message_recall._is_user_message(human_payload) is True
    assert message_recall._is_user_message(steering_payload) is False
    assert message_recall._is_user_message(machine_payload) is False, (
        "machine note carrying legacy intentKind=user_message must not be treated as human input"
    )

    events = [
        SimpleNamespace(
            category="user_intent",
            identity=SimpleNamespace(turn_id="turn:machine"),
            event_id="ev-machine",
            payload=machine_payload,
        ),
        SimpleNamespace(
            category="user_intent",
            identity=SimpleNamespace(turn_id="turn:human"),
            event_id="ev-human",
            payload=human_payload,
        ),
    ]
    intents = message_recall.intents(events)
    assert [item.turn_id for item in intents] == ["turn:human"], (
        "message_recall.intents lists human user messages only, never machine progress warnings"
    )
