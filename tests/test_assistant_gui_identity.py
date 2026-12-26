# -*- coding: utf-8 -*-
"""共享 GUI 安全本地身份 helper 与 invalidate worker 行为。"""
from __future__ import annotations

import os
import threading

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication  # noqa: E402

from pet.assistant import gui_identity, harness_digest, message_recall  # noqa: E402
from pet.assistant import harness_session as session_mod  # noqa: E402
from pet.config import Config  # noqa: E402
from pet.harness_client import SessionIdentity  # noqa: E402

app = QApplication.instance() or QApplication([])

PROFILE = "profile:local"
BACKEND = "backend:local-harness"
MAIN = session_mod.BRANCH_DEFAULT
FORK = "branch:gui-helper-fork"


class _Assistant:
    profile_id = PROFILE
    backend_id = BACKEND

    def __init__(self, config):
        self.config = config
        self.identity_calls = 0

    def identity(self, *_args, **_kwargs):
        self.identity_calls += 1
        raise AssertionError("GUI-safe helper must not call assistant.identity()")


class _Client:
    instance_id = "instance:gui-identity"
    instance_epoch = 1
    profile_id = PROFILE
    backend_id = BACKEND
    failure = None

    def __init__(self):
        self.calls = []

    def call(self, method, params):
        self.calls.append((method, dict(params or {}), threading.get_ident()))
        return {"kind": "historyInvalidated", "invalidated": True}


def _config(tmp_path):
    return Config(base=tmp_path / "config-root")


def test_explicit_branch_including_main_wins_over_registry_and_known_turn(tmp_path, monkeypatch):
    monkeypatch.setattr(message_recall, "_MEMORY_BRANCHES", {})
    monkeypatch.setattr(message_recall, "_UNSAVED", set())
    config = _config(tmp_path)
    assistant = _Assistant(config)
    session = session_mod.session_token("local-a")
    assert message_recall.remember_branch(config, session, FORK)
    known = SessionIdentity(PROFILE, BACKEND, session, FORK)
    lane = type("Lane", (), {
        "turn": type("Turn", (), {"client": None, "identity": known})(),
        "_history_pager": None,
    })()
    explicit_main = gui_identity.local_identity(
        assistant, "local-a", branch_id=MAIN, lane=lane, client=None)
    explicit_fork = gui_identity.local_identity(
        assistant, "local-a", branch_id=FORK, lane=lane, client=None)
    assert explicit_main.branch_id == MAIN
    assert explicit_fork.branch_id == FORK
    assert assistant.identity_calls == 0


def test_target_session_is_never_replaced_by_selected_owner(tmp_path, monkeypatch):
    monkeypatch.setattr(message_recall, "_MEMORY_BRANCHES", {})
    monkeypatch.setattr(message_recall, "_UNSAVED", set())
    config = _config(tmp_path)
    assistant = _Assistant(config)
    target = session_mod.session_token("local-a")
    other = session_mod.session_token("local-b")
    client = _Client()
    other_identity = SessionIdentity(PROFILE, BACKEND, other, FORK)
    lane = type("Lane", (), {
        "turn": type("Turn", (), {"client": client, "identity": other_identity})(),
        "_history_pager": None,
    })()
    resolved = gui_identity.local_identity(
        assistant, "local-a", lane=lane, client=client)
    assert resolved.session_id == target
    assert resolved.branch_id == MAIN
    assert resolved != other_identity
    assert gui_identity.lane_known_identity(lane, target, client=client) is None


def test_known_turn_identity_used_only_for_its_own_session(tmp_path, monkeypatch):
    monkeypatch.setattr(message_recall, "_MEMORY_BRANCHES", {})
    monkeypatch.setattr(message_recall, "_UNSAVED", set())
    config = _config(tmp_path)
    assistant = _Assistant(config)
    session = session_mod.session_token("local-a")
    client = _Client()
    known = SessionIdentity(PROFILE, BACKEND, session, FORK)
    lane = type("Lane", (), {
        "turn": type("Turn", (), {"client": client, "identity": known})(),
        "_history_pager": None,
        "_selected_branch": lambda self, _session: FORK,
    })()
    resolved = gui_identity.local_identity(
        assistant, "local-a", lane=lane, client=client)
    assert resolved == known
    assert assistant.identity_calls == 0


def test_offline_registry_used_when_no_lane_identity(tmp_path, monkeypatch):
    monkeypatch.setattr(message_recall, "_MEMORY_BRANCHES", {})
    monkeypatch.setattr(message_recall, "_UNSAVED", set())
    config = _config(tmp_path)
    assistant = _Assistant(config)
    session = session_mod.session_token("local-a")
    assert message_recall.remember_branch(config, session, FORK)
    resolved = gui_identity.local_identity(assistant, "local-a")
    assert resolved.session_id == session
    assert resolved.branch_id == FORK
    assert assistant.identity_calls == 0


def _offline_assistant(config):
    assistant = session_mod.HarnessAssistant.__new__(session_mod.HarnessAssistant)
    assistant.config = config
    assistant.profile_id = PROFILE
    assistant.backend_id = BACKEND
    return assistant


def test_whitespace_branch_normalization_is_shared_with_history_identity(tmp_path, monkeypatch):
    monkeypatch.setattr(message_recall, "_MEMORY_BRANCHES", {})
    monkeypatch.setattr(message_recall, "_UNSAVED", set())
    config = _config(tmp_path)
    assistant = _offline_assistant(config)
    raw = "  local-fork  "
    normalized = gui_identity.normalize_branch(raw)
    assert normalized == gui_identity.normalize_branch("local-fork")
    identity = assistant.identity("local-a", branch_id=raw)
    assert identity.branch_id == normalized


def test_blank_spaced_and_explicit_main_branches_share_one_identity_and_draft_key(
        tmp_path, monkeypatch):
    from pet.assistant.turn_queue import ComposerOwner

    monkeypatch.setattr(message_recall, "_MEMORY_BRANCHES", {})
    monkeypatch.setattr(message_recall, "_UNSAVED", set())
    config = _config(tmp_path)
    assistant = _offline_assistant(config)
    session = session_mod.session_token("local-a")
    identities = [
        assistant.identity("local-a"),
        assistant.identity("local-a", branch_id=MAIN),
        assistant.identity("local-a", branch_id="  branch:main  "),
        assistant.identity("local-a", branch_id=""),
        assistant.identity("local-a", branch_id="   "),
    ]
    assert {item.branch_id for item in identities} == {MAIN}
    keys = {ComposerOwner(session, item.branch_id).draft_key for item in identities}
    assert len(keys) == 1


def test_explicit_main_still_wins_over_remembered_branch_after_normalization(
        tmp_path, monkeypatch):
    monkeypatch.setattr(message_recall, "_MEMORY_BRANCHES", {})
    monkeypatch.setattr(message_recall, "_UNSAVED", set())
    config = _config(tmp_path)
    assistant = _offline_assistant(config)
    session = session_mod.session_token("local-a")
    assert message_recall.remember_branch(config, session, FORK)
    assert assistant.identity("local-a").branch_id == FORK
    resolved = gui_identity.local_identity(assistant, "local-a", branch_id="  branch:main  ")
    assert resolved.branch_id == MAIN
    blank = gui_identity.local_identity(assistant, "local-a", branch_id="   ")
    assert blank.branch_id == FORK


def test_lane_known_identity_has_no_unconsumed_assistant_parameter():
    import inspect

    params = inspect.signature(gui_identity.lane_known_identity).parameters
    assert "assistant" not in params


def test_invalidate_from_worker_thread_runs_inline_without_gui_query(tmp_path, monkeypatch):
    monkeypatch.setattr(message_recall, "_MEMORY_BRANCHES", {})
    monkeypatch.setattr(message_recall, "_UNSAVED", set())
    config = _config(tmp_path)
    assistant = _Assistant(config)
    client = _Client()
    assistant.client = lambda: client
    session = session_mod.session_token("local-a")
    assert message_recall.remember_branch(config, session, FORK)
    result = {}

    def worker():
        result["thread"] = threading.get_ident()
        result["ok"] = harness_digest.invalidate(assistant, "local-a", "clear")

    thread = threading.Thread(target=worker)
    thread.start()
    thread.join(10)
    assert result["ok"] is True
    assert result["thread"] != app.thread()
    assert assistant.identity_calls == 0
    assert len(client.calls) == 1
    method, params, call_thread = client.calls[0]
    assert method == "history.invalidate"
    assert params["identity"]["sessionId"] == session
    assert params["identity"]["branchId"] == FORK
    assert params["mode"] == "clear"
    assert call_thread == result["thread"]
