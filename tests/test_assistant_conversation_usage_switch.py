"""侧栏切换时用量刷新只用缓存身份，不同步等待在线 history.memorySources。"""

from __future__ import annotations

import logging
import threading
import sys
import time
from time import perf_counter
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QThread

from pet.assistant import conversation_usage as conv_mod
from pet.assistant import harness_session, message_recall
from pet.harness_client import HarnessTimeout
from tests.test_assistant_harness_attachments import _panel, _release, app

TIMEOUT_FAULT = HarnessTimeout
VALUE_FAULT = ValueError


def _terminal(turn_id: str, sequence: int, input_tokens: int, output_tokens: int,
              cached: int) -> SimpleNamespace:
    usage = {
        "requests": [{
            "requestId": f"req-{turn_id}",
            "inputTokens": input_tokens,
            "outputTokens": output_tokens,
            "cachedInputTokens": cached,
            "usageSource": "provider_reported",
        }],
        "usageComplete": True,
        "truncated": False,
    }
    return SimpleNamespace(
        category="turn_terminal",
        identity=SimpleNamespace(turn_id=turn_id),
        sequence=sequence,
        payload={"terminalState": "completed", "usage": usage},
    )


class _DelayedAuthorityClient:
    instance_id = "instance:usage-switch"
    instance_epoch = 1
    profile_id = "profile:local"
    backend_id = "backend:local-harness"
    failure = None
    connection_usable = True

    def __init__(self, fault, *, delay: float = 0.0, events=None):
        self.fault = fault
        self.delay = delay
        self.events = dict(events or {})
        self.calls: list[tuple] = []

    def subscribe(self, callback):
        return lambda: None

    def list_all_sessions(self, **kwargs):
        return []

    def background_list(self, identity):
        return SimpleNamespace(processes=(), running_count=0, quiescent=True)

    def call(self, method, params, *, timeout=None):
        gui = QThread.currentThread() == app.thread()
        self.calls.append((method, gui, timeout))
        if self.delay:
            threading.Event().wait(self.delay)
        if method != "history.memorySources":
            raise AssertionError(method)
        if self.fault is TIMEOUT_FAULT:
            raise HarnessTimeout("history.memorySources did not answer in time")
        return {"kind": "historyMemorySources", "authority": {"available": False},
                "sources": []}

    def projection(self, identity):
        events = self.events.get((identity.session_id, identity.branch_id), ())
        return SimpleNamespace(events=tuple(events))

    def list_tasks(self, identity, *, turn_id=""):
        self.calls.append(("task.list", QThread.currentThread() == app.thread(), None))
        return SimpleNamespace(children=())


@pytest.fixture
def sessions(tmp_path, monkeypatch):
    conv_mod.reset_cache()
    panel, lane, _, workspace = _panel(
        tmp_path, assistant_harness_engine=harness_session.ENGINE_OFF)
    panel.config.set("assistant_harness_engine", harness_session.ENGINE_STDIO)
    try:
        a = panel.current_session_id()
        assert panel.rename_session(a, "甲")
        panel.new_session()
        b = panel.current_session_id()
        assert panel.rename_session(b, "乙")
        panel.set_input_text("B 草稿")
        assert panel.select_session(a)
        panel.set_input_text("A 输入")
        app.processEvents()
        assistant = harness_session.HarnessAssistant(
            panel.config, workspace=workspace, script="unused")
        monkeypatch.setattr(assistant, "client", lambda: assistant._client)
        monkeypatch.setattr(assistant, "available", lambda: assistant._client is not None)
        lane._assistant = assistant
        monkeypatch.setattr(lane, "refresh_background_services", lambda: True)
        yield panel, lane, assistant, a, b
    finally:
        lane._assistant._client = None
        conv_mod.reset_cache()
        _release(panel)


def _events_for(a: str, b: str) -> dict:
    ak = harness_session.session_token(a)
    bk = harness_session.session_token(b)
    return {
        (ak, harness_session.BRANCH_DEFAULT): [
            _terminal("turn:a", 1, 120, 12, 60)],
        (bk, harness_session.BRANCH_DEFAULT): [
            _terminal("turn:b", 1, 2400, 240, 1200)],
    }


def _select(panel, session, expected=None):
    row = panel._row_of_session(session)
    assert row >= 0 and row != panel.session_list.currentRow()
    start = perf_counter()
    panel.session_list.setCurrentRow(row)
    elapsed = (perf_counter() - start) * 1000
    assert panel.current_session_id() == session
    if expected is not None:
        assert panel.input_text() == expected
    assert not panel._busy
    return elapsed


def _order_spies(panel, monkeypatch):
    order = []
    original_snapshot = conv_mod.snapshot
    original_restore = panel._restore_draft

    def snapshot_spy(target):
        order.append(("usage", target.current_session_id()))
        return original_snapshot(target)

    def restore_spy():
        original_restore()
        order.append(("draft", panel.current_session_id(), panel.input_text()))

    monkeypatch.setattr(conv_mod, "snapshot", snapshot_spy)
    monkeypatch.setattr(panel, "_restore_draft", restore_spy)
    return order


def _authority_calls(client) -> list:
    return [call for call in client.calls if call[0] == "history.memorySources"]


def _install_client(assistant, client):
    assistant._client = client
    return client


@pytest.mark.parametrize("fault", [TIMEOUT_FAULT, VALUE_FAULT],
                         ids=["timeout", "value"])
def test_sidebar_switch_usage_uses_cached_identity_without_blocking(
        sessions, monkeypatch, fault):
    panel, _, assistant, a, b = sessions
    client = _install_client(
        assistant, _DelayedAuthorityClient(fault, events=_events_for(a, b)))
    order = _order_spies(panel, monkeypatch)
    errors = []
    monkeypatch.setattr(sys, "excepthook", lambda kind, exc, tb: errors.append((kind, str(exc))))

    client.delay = 0.250
    order.clear()
    blocked_ms = _select(panel, b, "B 草稿")
    blocked_text = panel.usage_text()
    blocked_calls = list(_authority_calls(client))
    print(f"{fault.__name__}: blocked={blocked_ms:.2f} ms usage={blocked_text!r} "
          f"calls={client.calls}")
    assert order == [("usage", b), ("draft", b, "B 草稿")]
    assert blocked_text and "2.6k tokens" in blocked_text
    assert blocked_calls == [], blocked_calls

    client.delay = 0.0
    order.clear()
    baseline_ms = _select(panel, a, "A 输入")
    baseline_text = panel.usage_text()
    print(f"{fault.__name__}: baseline={baseline_ms:.2f} ms usage={baseline_text!r} "
          f"delta={blocked_ms - baseline_ms:.2f} ms")
    assert order == [("usage", a), ("draft", a, "A 输入")]
    assert baseline_text and "132 tokens" in baseline_text
    assert _authority_calls(client) == blocked_calls
    assert blocked_ms - baseline_ms < 120, (blocked_ms, baseline_ms)

    client.delay = 0.250
    order.clear()
    _select(panel, b, "B 草稿")
    assert order == [("usage", b), ("draft", b, "B 草稿")]
    assert panel.usage_text() and "2.6k tokens" in panel.usage_text()
    assert _authority_calls(client) == blocked_calls
    assert errors == []


@pytest.mark.parametrize("fault", [TIMEOUT_FAULT, VALUE_FAULT],
                         ids=["timeout", "value"])
def test_unknown_cached_identity_skips_and_clears_old_usage(sessions, monkeypatch, fault,
                                                          caplog):
    panel, _, assistant, a, b = sessions
    original = assistant._history_identity

    def unknown_offline(session_id, *, client=None, branch_id=harness_session.BRANCH_DEFAULT):
        if client is None:
            raise ValueError("cached branch identity unknown")
        return original(session_id, client=client, branch_id=branch_id)

    monkeypatch.setattr(assistant, "_history_identity", unknown_offline)
    client = _install_client(
        assistant, _DelayedAuthorityClient(fault, delay=0.250, events=_events_for(a, b)))
    order = _order_spies(panel, monkeypatch)
    conv_mod.apply_label(panel.usage_label, "旧会话用量", "旧")
    caplog.set_level(logging.INFO, logger="pet.assistant.conversation_usage")

    order.clear()
    elapsed = _select(panel, b, "B 草稿")
    print(f"{fault.__name__}: unknown elapsed={elapsed:.2f} ms calls={client.calls} "
          f"usage={panel.usage_text()!r} order={order}")
    assert order == [("usage", b), ("draft", b, "B 草稿")]
    assert panel.usage_text() == "" and panel.usage_label.isHidden()
    assert _authority_calls(client) == []
    assert elapsed < 150, elapsed
    assert any(record.name == "pet.assistant.conversation_usage" for record in caplog.records)


def test_cached_branch_identity_drives_usage_without_online_query(sessions, monkeypatch):
    panel, _, assistant, a, b = sessions
    bk = harness_session.session_token(b)
    fork = "branch:fork"
    assert message_recall.remember_branch(panel.config, bk, fork)
    assert panel.select_session(b)
    panel.set_input_text("B 草稿")
    assert panel.select_session(a)
    client = _install_client(
        assistant, _DelayedAuthorityClient(TIMEOUT_FAULT, delay=0.250))
    client.events[(bk, fork)] = [_terminal("turn:b-fork", 1, 700, 70, 350)]
    client.events[(bk, harness_session.BRANCH_DEFAULT)] = [
        _terminal("turn:b-main", 1, 9999, 999, 0)]

    order = _order_spies(panel, monkeypatch)
    order.clear()
    elapsed = _select(panel, b, "B 草稿")
    print(f"branch: elapsed={elapsed:.2f} ms calls={client.calls} usage={panel.usage_text()!r}")
    assert order == [("usage", b), ("draft", b, "B 草稿")]
    assert panel.usage_text() and "770 tokens" in panel.usage_text()
    assert "9.9k" not in panel.usage_text()
    assert _authority_calls(client) == []
    assert elapsed < 150, elapsed


def test_child_list_is_offthread_and_usage_refreshes_without_blocking(sessions):
    panel, _, assistant, a, b = sessions
    client = _install_client(
        assistant, _DelayedAuthorityClient(VALUE_FAULT, events=_events_for(a, b)))
    started = threading.Event()
    finished = threading.Event()

    def slow_list(identity, *, turn_id=""):
        client.calls.append(("task.list", QThread.currentThread() == app.thread(), None))
        started.set()
        threading.Event().wait(0.15)
        finished.set()
        return SimpleNamespace(children=())

    client.list_tasks = slow_list
    start = perf_counter()
    _select(panel, b, "B 草稿")
    elapsed = (perf_counter() - start) * 1000
    assert elapsed < 150, elapsed
    assert started.wait(1.0), "子任务列表没有在后台线程发出"
    assert "2.6k tokens" in panel.usage_text(), panel.usage_text()
    assert "子任务用量未提供" in panel.usage_text(), panel.usage_text()
    deadline = perf_counter() + 3.0
    while perf_counter() < deadline:
        app.processEvents()
        if finished.is_set() and "子任务用量未提供" not in panel.usage_text():
            break
        time.sleep(0.01)
    app.processEvents()
    assert finished.is_set()
    assert "子任务用量未提供" not in panel.usage_text(), panel.usage_text()
    assert "2.6k tokens" in panel.usage_text(), panel.usage_text()
    assert all(gui is False for name, gui, _ in client.calls if name == "task.list")
