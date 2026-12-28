import json
import sqlite3
import sys
from contextlib import closing, contextmanager
from pathlib import Path
from threading import Event

import pytest
from PySide6.QtWidgets import QLabel, QLineEdit, QPushButton

from pet.assistant import harness_lane, harness_session
from pet.assistant.cards import STATE_DONE
from pet.config import _default_agent_write_root_cached, default_agent_write_root
from tests.test_assistant_harness_panel import _pump
from tests.test_assistant_panel import _pump_deferred
from tests.test_harness_client_support import harness_binary, isolated, write_script

pytestmark = pytest.mark.skipif(harness_binary() is None, reason="pet-harness is not built")


@contextmanager
def _isolated_goal_environment(tmp_path):
    try:
        with isolated(tmp_path):
            _default_agent_write_root_cached.cache_clear()
            yield
    finally:
        _default_agent_write_root_cached.cache_clear()


def test_goal_environment_restores_workspace_across_cache_boundaries(tmp_path, monkeypatch):
    outside = tmp_path / "outside"
    monkeypatch.setenv("USERPROFILE", str(outside))
    monkeypatch.setenv("HOME", str(outside))
    monkeypatch.delenv("OneDrive", raising=False)
    monkeypatch.delenv("OneDriveCommercial", raising=False)
    _default_agent_write_root_cached.cache_clear()
    try:
        assert Path(default_agent_write_root()) == outside / "Desktop"
        with _isolated_goal_environment(tmp_path):
            assert Path.home() == tmp_path / "profile"
            assert Path(default_agent_write_root()) == Path.home() / "Desktop"
        assert Path.home() == outside
        assert Path(default_agent_write_root()) == outside / "Desktop"
    finally:
        _default_agent_write_root_cached.cache_clear()


def _advance_durable_after_old_snapshot(monkeypatch, previous, client):
    arrived = Event()
    original = harness_session.HarnessTurn.view

    def terminal(event):
        if (getattr(event, "category", "") == "turn_terminal"
                and event.identity.session_id == previous.session_id
                and event.identity.turn_id != previous.turn_id):
            arrived.set()

    unsubscribe = client.subscribe(terminal)
    captured = False

    def view(turn):
        nonlocal captured
        if not captured and turn.harness_turn_id and turn.harness_turn_id != previous.turn_id:
            captured = True
            assert arrived.wait(15), "the reader did not apply the real continuation terminal"
            return previous
        return original(turn)

    monkeypatch.setattr(harness_session.HarnessTurn, "view", view)
    return unsubscribe, lambda: captured
