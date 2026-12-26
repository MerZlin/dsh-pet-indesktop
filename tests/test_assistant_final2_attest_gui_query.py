"""目标签认身份源不得在 GUI 线程同步查询 history.memorySources（FINAL2 补漏）。"""
from __future__ import annotations

import threading
from copy import deepcopy
from time import perf_counter
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QEventLoop, QThread, QTimer
from PySide6.QtTest import QSignalSpy
from PySide6.QtWidgets import QApplication, QLineEdit, QPushButton

from pet.assistant import harness_session, message_recall
from pet.assistant.goal_conversation import UNKNOWN_GOAL_IDENTITY
from pet.assistant.harness_session import ENGINE_OFF, ENGINE_STDIO, session_token
from pet.harness_client import HarnessTimeout, SessionIdentity
from tests.test_assistant_harness_attachments import _panel, _release, app

PROFILE = "profile:local"
BACKEND = "backend:local-harness"
INSTANCE = "instance:final2-attest"
MAIN_BRANCH = "branch:main"
REVIEW_TURN = "turn:reviewed"
GOAL = "goal:attest-gui"
OBJECTIVE = "把财务简报交到我手上"
MANUAL = "manual:figures"
MANUAL_STATEMENT = "第 3 节数字与原表一致"
DIGEST = "sha256:" + "a" * 64


class _GoalClient:
    """脚本传输替身：记录线程/超时/方法，可给 history.memorySources 注入延迟与故障。"""

    instance_id = INSTANCE
    instance_epoch = 1
    profile_id = PROFILE
    backend_id = BACKEND
    failure = None
    connection_usable = True

    def __init__(self) -> None:
        self.hello = SimpleNamespace(
            profile_id=PROFILE, instance_id=INSTANCE, instance_epoch=1)
        self.calls: list[tuple] = []
        self.attest_calls: list[dict] = []
        self.delay = 0.0
        self.fault = None
        self.authority_branch = MAIN_BRANCH
        self.goal = {
            "goalId": GOAL,
            "revision": 2,
            "storedRevision": 2,
            "objective": OBJECTIVE,
            "status": "waiting_review",
            "decision": "ask_user",
            "nextAction": "manual acceptance requires an explicit user attestation; review",
            "completionProposals": 1,
            "consumedTurns": 1,
            "workspaceDigest": DIGEST,
            "uncovered": [MANUAL],
            "acceptance": {"mode": "all", "criteria": [{
                "id": MANUAL,
                "kind": "manual",
                "statement": MANUAL_STATEMENT,
                "required": True,
                "attempt": 2,
                "turnId": REVIEW_TURN,
                "workspaceDigest": DIGEST,
            }]},
            "evidence": [],
        }
        self.initial_goal = deepcopy(self.goal)

    def reset_goal(self) -> None:
        self.goal = deepcopy(self.initial_goal)

    def reset_calls(self) -> None:
        self.calls.clear()
        self.attest_calls.clear()

    def call(self, method, params, *, timeout=None):
        gui = QThread.currentThread() == app.thread()
        self.calls.append((method, gui, timeout))
        if method == "history.memorySources":
            if self.delay:
                threading.Event().wait(self.delay)
            if self.fault is HarnessTimeout:
                raise HarnessTimeout("history.memorySources did not answer in time")
            if self.fault is ValueError:
                return {"kind": "historyMemorySources",
                        "authority": {"available": False}, "sources": []}
            return {"kind": "historyMemorySources",
                    "authority": {"available": True,
                                  "currentBranchId": self.authority_branch},
                    "sources": []}
        if method == "goal.list":
            return {"kind": "goal.list", "goals": [deepcopy(self.goal)]}
        if method == "goal.attestManual":
            sent = deepcopy(params)
            self.attest_calls.append(sent)
            self.goal["evidence"].append({
                "criterionId": MANUAL, "passed": True, "independence": "user_attested",
                "evidenceRef": "sha256:" + "b" * 64,
            })
            self.goal.update(status="paused", storedRevision=3, revision=3, uncovered=[])
            return {"kind": "goal.attestManual", "accepted": True, "status": "paused"}
        if method == "history.invalidate":
            return {"kind": "historyInvalidated", "invalidated": True}
        raise AssertionError(method)

    def subscribe(self, callback):
        return lambda: None

    def list_all_sessions(self, **kwargs):
        return []

    def projection(self, identity):
        return SimpleNamespace(events=(), history_revision=(0, -1))

    def close(self):
        return None


@pytest.fixture
def case(tmp_path, monkeypatch):
    monkeypatch.setenv("PET_HARNESS_BIN", str(tmp_path / "no-pet-harness.exe"))
    panel, lane, _, workspace = _panel(
        tmp_path, assistant_harness_engine=ENGINE_OFF)
    panel.config.set("assistant_harness_engine", ENGINE_STDIO)
    client = _GoalClient()
    assistant = harness_session.HarnessAssistant(
        panel.config, workspace=workspace, script="unused")
    assistant._client = client
    monkeypatch.setattr(
        assistant, "client",
        lambda: assistant._client if assistant._client is not None else None)
    monkeypatch.setattr(assistant, "available", lambda: assistant._client is not None)
    monkeypatch.setattr(message_recall, "_MEMORY_BRANCHES", {})
    monkeypatch.setattr(message_recall, "_UNSAVED", set())
    lane._assistant = assistant
    monkeypatch.setattr(lane, "refresh_background_services", lambda: True)
    widget = panel.goal_conversation_card
    try:
        yield panel, lane, assistant, client, widget
    finally:
        assistant._client = None
        _release(panel)


def _measure_update(widget, action) -> float:
    updated = QSignalSpy(widget.updated)
    loop = QEventLoop()
    timer = QTimer()
    timer.setSingleShot(True)
    timer.timeout.connect(loop.quit)
    widget.updated.connect(loop.quit)
    try:
        start = perf_counter()
        action()
        elapsed = (perf_counter() - start) * 1000
        if not updated.count():
            timer.start(5000)
            loop.exec()
        assert updated.count(), "目标卡没有产生更新"
        return elapsed
    finally:
        widget.updated.disconnect(loop.quit)


def _history_calls(client) -> list:
    return [row for row in client.calls if row[0] == "history.memorySources"]


def _visible_texts(widget) -> list[str]:
    from PySide6.QtWidgets import QLabel

    return [label.text() for label in widget.findChildren(QLabel) if label.isVisible()]


def _button(widget, text: str):
    buttons = [button for button in widget.findChildren(QPushButton)
               if button.isVisible() and button.text() == text]
    assert buttons, (f"屏上没有可见的「{text}」按钮；可见："
                     f"{[b.text() for b in widget.findChildren(QPushButton) if b.isVisible()]}")
    return buttons[0]


def _sign(widget, note: str = "第 3 节我逐行核过"):
    widget.show()
    editor = widget.findChild(QLineEdit)
    assert editor is not None and editor.isVisible(), "签认入口的说明输入框不可见"
    editor.setText(note)
    return _measure_update(widget, _button(widget, "签认").click)


def _known_identity(wire_session: str, branch: str) -> SessionIdentity:
    return SessionIdentity(PROFILE, BACKEND, wire_session, branch)


def _show_panel(panel, widget):
    panel.show()
    widget._refresh_timer.stop()


def _install_turn(lane, client, identity):
    lane.turn = SimpleNamespace(
        identity=identity, client=client, harness_turn_id="turn:known",
        turn_id="product-turn", submission=None,
        cancel=lambda *args, **kwargs: SimpleNamespace(quiescent=True),
        close=lambda: None)


def _install_history(lane, client, identity):
    lane.turn = None
    pager = lane._history_surface()
    pager.clear()
    pager.client = client
    pager.identity = identity


@pytest.mark.parametrize("source", ["turn", "history"])
@pytest.mark.parametrize("fault", [None, HarnessTimeout, ValueError],
                         ids=["normal", "timeout", "unavailable"])
def test_known_identity_signs_without_gui_history_query(case, source, fault):
    panel, lane, _assistant, client, widget = case
    local = panel.current_session_id()
    wire_session = session_token(local)
    fork = f"branch:known-{source}"
    identity = _known_identity(wire_session, fork)
    if source == "turn":
        _install_turn(lane, client, identity)
    else:
        _install_history(lane, client, identity)
    _show_panel(panel, widget)
    client.reset_calls()
    client.delay = 0.25
    client.fault = fault

    elapsed = _measure_update(widget, widget._load)
    print(f"{source}/{fault}: load={elapsed:.2f} ms calls={client.calls}")
    assert elapsed < 200, f"目标卡身份读取在 GUI 线程等待了 {elapsed:.1f} ms"
    assert _history_calls(client) == [], client.calls
    assert any(text.startswith("待你验收：") for text in _visible_texts(widget))

    _sign(widget)
    assert _history_calls(client) == [], client.calls
    assert len(client.attest_calls) == 1, client.attest_calls
    sent = client.attest_calls[0]
    assert sent["identity"]["sessionId"] == wire_session
    assert sent["identity"]["branchId"] == fork
    assert sent["identity"]["turnId"] == REVIEW_TURN
    assert all(not gui for method, gui, _timeout in client.calls
               if method == "history.memorySources")


@pytest.mark.parametrize("fault", [None, HarnessTimeout, ValueError],
                         ids=["normal", "timeout", "unavailable"])
def test_offline_branch_cache_signs_without_online_authority(case, fault):
    panel, lane, _assistant, client, widget = case
    local = panel.current_session_id()
    wire_session = session_token(local)
    fork = "branch:cached-fork"
    assert message_recall.remember_branch(panel.config, local, fork)
    lane.turn = None
    lane.clear_history_pager()
    _show_panel(panel, widget)
    client.reset_calls()
    client.delay = 0.25
    client.fault = fault

    elapsed = _measure_update(widget, widget._load)
    print(f"cache/{fault}: load={elapsed:.2f} ms calls={client.calls}")
    assert elapsed < 200, f"离线分支缓存路径被在线身份拖住：{elapsed:.1f} ms"
    assert _history_calls(client) == [], client.calls
    assert any(text.startswith("待你验收：") for text in _visible_texts(widget))

    _sign(widget)
    assert _history_calls(client) == [], client.calls
    assert len(client.attest_calls) == 1, client.attest_calls
    sent = client.attest_calls[0]
    assert sent["identity"]["sessionId"] == wire_session
    assert sent["identity"]["branchId"] == fork


@pytest.mark.parametrize("fault", [None, HarnessTimeout, ValueError],
                         ids=["normal", "timeout", "unavailable"])
def test_unconfirmed_identity_is_visible_and_never_signs_main(
        case, monkeypatch, fault):
    panel, lane, assistant, client, widget = case
    lane.turn = None
    lane.clear_history_pager()

    original = assistant._history_identity

    def unknown(session_id, *, client=None,
                branch_id=harness_session.BRANCH_DEFAULT):
        if client is None:
            raise ValueError("cached branch identity unknown")
        return original(session_id, client=client, branch_id=branch_id)

    monkeypatch.setattr(assistant, "_history_identity", unknown)
    _show_panel(panel, widget)
    client.reset_calls()
    client.delay = 0.25
    client.fault = fault

    elapsed = _measure_update(widget, widget._load)
    print(f"unknown/{fault}: load={elapsed:.2f} ms calls={client.calls}")
    assert elapsed < 200, f"无法确认身份时 GUI 线程被拖住：{elapsed:.1f} ms"
    assert _history_calls(client) == [], client.calls
    assert widget._notice.isVisible()
    assert UNKNOWN_GOAL_IDENTITY in widget._notice.text(), widget._notice.text()
    assert client.attest_calls == []
    assert not widget.isEnabled()


def test_session_switch_signs_each_conversation_with_its_own_identity(case, monkeypatch):
    panel, lane, _assistant, client, widget = case
    a = panel.current_session_id()
    assert panel.rename_session(a, "甲")
    panel.new_session()
    b = panel.current_session_id()
    assert panel.rename_session(b, "乙")
    assert message_recall.remember_branch(panel.config, a, "branch:alpha")
    assert message_recall.remember_branch(panel.config, b, "branch:beta")
    assert panel.select_session(b)
    panel.set_input_text("B 草稿")
    assert panel.select_session(a)
    panel.set_input_text("A 输入")
    _show_panel(panel, widget)
    QApplication.processEvents()
    widget._refresh_timer.stop()
    client.reset_calls()
    lane.turn = None
    lane.clear_history_pager()
    client.delay = 0.25
    client.fault = ValueError

    _measure_update(widget, widget._load)
    _sign(widget, "A 已核对")
    assert [params["identity"]["sessionId"] for params in client.attest_calls] == [
        session_token(a)]
    assert client.attest_calls[-1]["identity"]["branchId"] == "branch:alpha"

    client.reset_goal()
    elapsed = _measure_update(widget, lambda: panel.select_session(b))
    print(f"A->B switch={elapsed:.2f} ms calls={client.calls}")
    assert elapsed < 200, f"切换会话时目标卡身份读取拖住 GUI：{elapsed:.1f} ms"
    assert panel.input_text() == "B 草稿"
    assert _history_calls(client) == [], client.calls
    assert any(text.startswith("待你验收：") for text in _visible_texts(widget))
    _sign(widget, "B 已核对")
    assert len(client.attest_calls) == 2
    assert client.attest_calls[-1]["identity"]["sessionId"] == session_token(b)
    assert client.attest_calls[-1]["identity"]["branchId"] == "branch:beta"
    signed_sessions = {params["identity"]["sessionId"] for params in client.attest_calls}
    assert signed_sessions == {session_token(a), session_token(b)}
    assert _history_calls(client) == [], client.calls


def test_unknown_b_never_shows_or_signs_with_a_identity(case, monkeypatch):
    panel, lane, assistant, client, widget = case
    a = panel.current_session_id()
    assert panel.rename_session(a, "甲")
    panel.new_session()
    b = panel.current_session_id()
    assert panel.rename_session(b, "乙")
    panel.set_input_text("B 草稿")
    assert panel.select_session(a)
    panel.set_input_text("A 输入")
    _show_panel(panel, widget)
    QApplication.processEvents()
    widget._refresh_timer.stop()
    client.reset_calls()
    assert message_recall.remember_branch(panel.config, a, "branch:alpha")
    lane.turn = None
    lane.clear_history_pager()
    original = assistant._history_identity

    def per_session(session_id, *, client=None,
                    branch_id=harness_session.BRANCH_DEFAULT):
        if client is None and session_id in (b, session_token(b)):
            raise ValueError("B cached branch identity unknown")
        return original(session_id, client=client, branch_id=branch_id)

    monkeypatch.setattr(assistant, "_history_identity", per_session)
    client.reset_calls()
    client.delay = 0.25
    client.fault = ValueError

    _measure_update(widget, widget._load)
    _sign(widget, "A 已核对")
    assert len(client.attest_calls) == 1
    assert client.attest_calls[0]["identity"]["sessionId"] == session_token(a)
    assert client.attest_calls[0]["identity"]["branchId"] == "branch:alpha"

    elapsed = _measure_update(widget, lambda: panel.select_session(b))
    print(f"A->unknown B switch={elapsed:.2f} ms calls={client.calls}")
    assert elapsed < 200
    assert panel.input_text() == "B 草稿"
    assert _history_calls(client) == [], client.calls
    assert widget._notice.isVisible()
    assert UNKNOWN_GOAL_IDENTITY in widget._notice.text(), widget._notice.text()
    assert not any(text.startswith("待你验收：") for text in _visible_texts(widget))
    assert len(client.attest_calls) == 1, "B 未确认身份时不得复用 A 的签认身份/入口"
