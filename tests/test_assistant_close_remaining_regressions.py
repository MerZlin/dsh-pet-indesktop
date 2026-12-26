# -*- coding: utf-8 -*-
"""FINAL2 剩余三项修前回归（真实 Qt 面板 / 真实 HarnessLane / 进程内替身）。

覆盖 `REVIEW-FUNCTIONAL-CLOSE-ASTRA-20261215.md` 的 C07 / C10 / C08 lane 终态：

* C07：A 的后台动作身份解析挂起，切 B 且 B 列表成功后，A 迟到的超时或身份不匹配回执
  不得清掉 B 的 owner / 列表；动作回执需要保留发起归属供 GUI 先判归属。
* C10：A 有待核对提交时切 B，B 在准备期间也出现待核对提交，第二道闸拒发，必须零
  提交 RPC 并恢复 busy / active / 状态行，且不得清掉已接手的新回合。
* C08：lane 终态 `_turn_usage` 不得在 GUI 线程同步触发 `history.memorySources` 与
  `usage.query`；慢查询 / 超时不能阻塞清 busy，用量可以后补或保持未知。

不连真实 provider、不起真实 pet-harness 子进程、不跑全量 pytest / Cargo / commit。
"""
from __future__ import annotations

import os
import threading
import time
from types import SimpleNamespace

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QThread  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from pet.assistant import harness_lane as lane_mod  # noqa: E402
from pet.assistant import harness_session as session_mod  # noqa: E402
from pet.assistant import message_recall  # noqa: E402
from pet.assistant import conversation_usage as conv_mod  # noqa: E402
from pet.harness_client import HarnessTimeout, SessionIdentity  # noqa: E402
from tests import test_assistant_harness_attachments as harness  # noqa: E402
from tests.assistant_qt_support import wait_for_qt  # noqa: E402
from tests.test_assistant_release_candidate_regressions import (  # noqa: E402
    _BackgroundClient,
    _DynamicAssistant,
    _row_task_ids,
    _two_local_sessions,
)

app = QApplication.instance() or QApplication([])

PROFILE = "profile:local"
BACKEND = "backend:local-harness"


@pytest.fixture(autouse=True)
def _block_real_harness_binary(monkeypatch, tmp_path):
    monkeypatch.setenv("PET_HARNESS_BIN", str(tmp_path / "no-pet-harness.exe"))


# ================================================================ C07
class _ActionIdentityGate:
    """按会话卡住/改写后台动作的身份解析；只在 armed 后生效。"""

    def __init__(self, outcome: str, mismatch_identity=None) -> None:
        self.outcome = outcome
        self.mismatch_identity = mismatch_identity
        self.target = ""
        self.armed = False
        self.entered = threading.Event()
        self.release = threading.Event()
        self.calls: list[str] = []

    def resolve(self, session_id, normal):
        token = session_mod.session_token(session_id)
        self.calls.append(token)
        if not self.armed or token != self.target:
            return normal(session_id)
        self.entered.set()
        assert self.release.wait(10), "后台动作身份屏障未被放开"
        if self.outcome == "timeout":
            raise HarnessTimeout("history.memorySources did not answer in time")
        return self.mismatch_identity


class _GatedBackgroundAssistant(_DynamicAssistant):
    def __init__(self, workspace, client, gate: _ActionIdentityGate) -> None:
        super().__init__(workspace, client)
        self.gate = gate

    def identity(self, session_id):
        return self.gate.resolve(session_id, super().identity)


@pytest.mark.parametrize("outcome", ["timeout", "mismatch"])
def test_c07_late_a_action_identity_failure_does_not_drop_b_background(
        tmp_path, outcome):
    panel, lane, _fake, workspace = harness._panel(tmp_path)
    try:
        local_a, local_b = _two_local_sessions(panel)
        a_token = lane.harness_session_id()
        b_token = session_mod.session_token(local_b)
        assert a_token == session_mod.session_token(local_a)
        client = _BackgroundClient()
        gate = _ActionIdentityGate(
            outcome,
            mismatch_identity=SessionIdentity(
                PROFILE, BACKEND, b_token, session_mod.BRANCH_DEFAULT),
        )
        gate.target = a_token
        lane._assistant = _GatedBackgroundAssistant(workspace, client, gate)

        assert wait_for_qt(lambda: not lane._background_busy, budget=3)
        client.list_calls.clear()
        client.tasks[a_token] = "bg-A"
        client.tasks[b_token] = "bg-B"
        assert lane.refresh_background_services()
        assert wait_for_qt(lambda: "bg-A" in _row_task_ids(lane), budget=5)
        assert lane.turn is None
        assert lane._background_local_identity(a_token) is None, (
            "本用例要求 A 没有可复用的 turn/pager 身份，动作才会走在线解析")

        generation_at_action = lane._background_generation
        row = next(row for row in lane._background_panel.row_widgets()
                   if str(row.task_id()) == "bg-A")
        gate.armed = True
        row.stop_button.click()
        row.stop_button.click()
        assert gate.entered.wait(10), "A 的动作身份解析没有进入挂起屏障"

        assert panel.select_session(local_b)
        assert lane.harness_session_id() == b_token
        assert wait_for_qt(
            lambda: "bg-B" in _row_task_ids(lane) and not lane._background_busy,
            budget=10), (
            f"切 B 后列表没有成功：rows={_row_task_ids(lane)!r} "
            f"calls={client.list_calls!r}")
        owner_b = lane._background_owner
        assert owner_b is not None and owner_b.session_id == b_token
        assert lane._background_generation > generation_at_action
        owner_session_b = lane._background_owner_session

        acted = []
        lane._background_hop().acted.connect(lambda *args: acted.append(args))
        gate.release.set()
        assert wait_for_qt(lambda: bool(acted), budget=5), "A 的动作回执没有回到 GUI"

        assert lane._background_panel is not None, (
            f"A 迟到的 {outcome} 动作回执清掉了 B 的后台列表")
        assert lane._background_owner == owner_b
        assert lane._background_owner_session == owner_session_b
        assert "bg-B" in _row_task_ids(lane)
        assert "bg-A" not in _row_task_ids(lane)
    finally:
        gate.release.set()
        harness._release(panel)


# ================================================================ C10
def _pending_a_switched_to_b(tmp_path, monkeypatch, on_second=None):
    panel, lane, assistant, _workspace = harness._panel(tmp_path)
    local_a, local_b = _two_local_sessions(panel)
    assert panel.current_session_id() == local_a
    identity_a = assistant.identity(local_a)
    panel._pending_submissions = {identity_a: "submission:pending-a"}
    panel._harness_submit_uncertain = True
    assert panel.select_session(local_b)
    assert lane.harness_session_id() == session_mod.session_token(local_b)
    assert identity_a in panel._pending_submissions
    identity_b = assistant.identity(local_b)
    dispatch = lane._dispatch

    def pending_during_prepare(*args, **kwargs):
        assert panel._busy and not panel._harness_submit_uncertain
        panel._pending_submissions[identity_b] = 'submission:pending-b'
        if on_second:
            on_second()
        return dispatch(*args, **kwargs)

    monkeypatch.setattr(lane, '_dispatch', pending_during_prepare)
    return panel, lane, assistant, identity_a, identity_b


def test_c10_second_submit_blocked_restores_ui_without_rpc(tmp_path, monkeypatch):
    panel, lane, assistant, identity_a, identity_b = _pending_a_switched_to_b(
        tmp_path, monkeypatch)
    try:
        panel.set_input_text("B 这句不能发出去")
        panel.send_message()

        assert assistant.turns == [], "拒发路径不得调用 submit_turn"
        assert not assistant._client.sessions, "拒发路径不得写出任何提交 RPC"
        assert dict(panel._pending_status.entries) == {identity_b: 'submission:pending-b'}
        assert identity_a in panel._pending_submissions
        assert getattr(panel, "_harness_submit_uncertain", False) is True
        assert lane.turn is None
        assert not panel._busy, "第二次 _submit_blocked 拒发后 busy 仍为 True"
        assert panel._active_request_id is None
        state = panel.state_text()
        assert state and state != lane_mod.SUBMIT_STATE_TEXT, (
            f"状态行仍停在提交中：{state!r}")
        assert '核对' in state and '没有发出去' in state
        assert not lane._ui_claim_turn_id and panel._prepare_job is None
        assert panel.state_label.property("state") == "failed", (
            panel.state_label.property("state"))
        assert panel.input_text() == "B 这句不能发出去"
    finally:
        harness._release(panel)


def test_c10_refusal_cleanup_does_not_clear_newer_turn(tmp_path, monkeypatch):
    sentinel = SimpleNamespace(turn_id="new-turn", identity=None)
    sentinel_state: dict = {}

    def install_newer():
        lane.turn = sentinel
        panel._active_request_id = "new-turn"
        panel._set_state("新一轮进行中", kind="busy")
        sentinel_state["text"] = panel.state_text()

    panel, lane, assistant, _identity_a, _identity_b = _pending_a_switched_to_b(
        tmp_path, monkeypatch, on_second=install_newer)
    try:
        panel.set_input_text("B 这一句同样拒发")
        panel.send_message()

        assert assistant.turns == []
        assert lane.turn is sentinel, "拒发收尾清掉了已接手的新回合"
        assert panel._active_request_id == "new-turn"
        assert panel._busy, "新回合仍拥有面板时不得清 busy"
        assert panel.state_text() == sentinel_state["text"]
    finally:
        harness._release(panel)


# ================================================================ C08
class _UsageBarrierClient:
    """脚本传输替身：可卡住 authority 或 usage 查询，并记录调用线程。"""

    instance_id = "instance:close-c08"
    instance_epoch = 1
    profile_id = PROFILE
    backend_id = BACKEND
    failure = None
    connection_usable = True

    def __init__(self, *, slow: str, fault: bool, delay: float = 0.75) -> None:
        self.slow = slow
        self.fault = fault
        self.delay = delay
        self.release = threading.Event()
        self.entered = threading.Event()
        self.calls: list[tuple[str, bool]] = []
        self._lock = threading.Lock()
        self._inflight = 0

    def _enter(self, name: str) -> None:
        gui = QThread.currentThread() == app.thread()
        with self._lock:
            self.calls.append((name, bool(gui)))
            self._inflight += 1

    def _leave(self) -> None:
        with self._lock:
            self._inflight -= 1

    def _slow_gate(self, name: str) -> None:
        if self.slow != name:
            return
        self.entered.set()
        if not self.release.wait(self.delay):
            raise HarnessTimeout(f"{name} did not answer in time")
        if self.fault:
            raise HarnessTimeout(f"{name} did not answer in time")

    @property
    def inflight(self) -> int:
        with self._lock:
            return self._inflight

    def call(self, method, params, *, timeout=None):
        name = "history.memorySources" if method == "history.memorySources" else method
        self._enter(name)
        try:
            if method == "history.memorySources":
                self._slow_gate("authority")
                return {
                    "kind": "historyMemorySources",
                    "authority": {
                        "available": True,
                        "currentBranchId": session_mod.BRANCH_DEFAULT,
                    },
                    "sources": [],
                }
            if method == "history.invalidate":
                return {"kind": "historyInvalidated", "invalidated": True}
            raise AssertionError(method)
        finally:
            self._leave()

    def usage(self, identity, *, turn_id=None, limit_rows=64, timeout=None):
        self._enter("usage.query")
        try:
            self._slow_gate("usage")
            return SimpleNamespace(
                turn_id=turn_id or "turn:close-remaining",
                requests=({
                    "requestId": "req-c08",
                    "requestKind": "answer",
                    "usageSource": "provider_reported",
                    "inputTokens": 100,
                    "cachedInputTokens": 50,
                    "outputTokens": 10,
                },),
                usage_complete=True,
                missing_request_ids=(),
                truncated=False,
            )
        finally:
            self._leave()

    def subscribe(self, callback):
        return lambda: None

    def list_all_sessions(self, **kwargs):
        return []

    def projection(self, identity):
        return SimpleNamespace(events=(), history_revision=(0, -1))

    def list_tasks(self, identity, *, turn_id=""):
        return SimpleNamespace(children=())


@pytest.fixture
def usage_case(tmp_path, monkeypatch):
    monkeypatch.setattr(message_recall, "_MEMORY_BRANCHES", {})
    monkeypatch.setattr(message_recall, "_UNSAVED", set())
    conv_mod.reset_cache()
    panel, lane, _fake, workspace = harness._panel(
        tmp_path, assistant_harness_engine=session_mod.ENGINE_OFF)
    panel.config.set("assistant_harness_engine", session_mod.ENGINE_STDIO)
    assistant = session_mod.HarnessAssistant(
        panel.config, workspace=workspace, script="unused")
    monkeypatch.setattr(assistant, "client", lambda: assistant._client)
    monkeypatch.setattr(assistant, "available", lambda: assistant._client is not None)
    lane._assistant = assistant
    monkeypatch.setattr(lane, "refresh_background_services", lambda: True)
    try:
        yield panel, lane, assistant
    finally:
        assistant._client = None
        conv_mod.reset_cache()
        harness._release(panel)


@pytest.mark.parametrize(
    "slow,fault",
    [("authority", False), ("authority", True), ("usage", False), ("usage", True)],
    ids=["authority-slow", "authority-timeout", "usage-slow", "usage-timeout"],
)
def test_c08_terminal_usage_never_blocks_gui_or_keeps_busy(
        usage_case, slow, fault):
    panel, lane, assistant = usage_case
    client = _UsageBarrierClient(slow=slow, fault=fault)
    assistant._client = client
    identity = SessionIdentity(
        PROFILE, BACKEND, lane.harness_session_id(), session_mod.BRANCH_DEFAULT)
    turn = SimpleNamespace(
        identity=identity,
        client=client,
        turn_id="product-close-c08",
        harness_turn_id="turn:close-remaining",
        cancel=lambda *args, **kwargs: SimpleNamespace(quiescent=True),
        close=lambda: None,
    )
    lane.turn = turn
    panel._active_request_id = "product-close-c08"
    panel._set_state(lane_mod.BUSY_STATE_TEXT, kind="busy")
    panel._set_busy(True)
    bubble = panel._add_bubble("assistant")
    view = harness._DoneView(
        session_id=identity.session_id,
        branch_id=identity.branch_id,
        turn_id="turn:close-remaining",
    )
    try:
        started = time.perf_counter()
        lane.on_terminal(view)
        elapsed = time.perf_counter() - started

        gui_calls = [name for name, gui in client.calls if gui]
        assert elapsed < 0.35, (
            f"on_terminal 被 {slow} ({'timeout' if fault else 'slow'}) 阻塞 "
            f"{elapsed:.3f}s；calls={client.calls!r}")
        assert gui_calls == [], f"终态在 GUI 线程同步调用了 {gui_calls!r}"
        assert not panel._busy, "终态等待用量查询时没有清 busy"
        assert panel._active_request_id is None
        assert lane.turn is None
        state = panel.state_text()
        assert state and state != lane_mod.SUBMIT_STATE_TEXT

        assert wait_for_qt(lambda: ('usage.query', False) in client.calls, budget=5)
        assert all(name != 'history.memorySources' for name, _ in client.calls)
        client.release.set()
        assert wait_for_qt(lambda: not lane._usage_call.is_running(), budget=5), client.calls
        assert client.inflight == 0
        print(f'C08 {slow=} {fault=} terminal={elapsed * 1000:.1f}ms {client.calls=}')
        assert not panel._busy
        assert panel._active_request_id is None
        assert lane.turn is None
        assert not any(gui for _name, gui in client.calls), client.calls
        texts = "\n".join(filter(None, (panel.state_text(), bubble.toolTip())))
        assert "0 次请求" not in texts, texts
        if slow == 'usage' and fault:
            assert '次请求' not in texts
        else:
            assert '1 次请求' in panel.state_text()
            assert '输入 100' in texts and 'req-c08' in bubble.toolTip(), texts
    finally:
        client.release.set()
        assert wait_for_qt(lambda: client.inflight == 0, budget=5), client.calls


@pytest.mark.parametrize('change', ['turn', 'branch', 'context', 'client', 'pager'])
def test_c08_late_usage_does_not_rewrite_retired_terminal(usage_case, change):
    panel, lane, assistant = usage_case
    client = _UsageBarrierClient(slow='usage', fault=False, delay=10)
    assistant._client = client
    identity = SessionIdentity(PROFILE, BACKEND, lane.harness_session_id(), session_mod.BRANCH_DEFAULT)
    pager = lane._history_surface()
    pager.client, pager.identity = client, identity
    bubble = panel._add_bubble('assistant')
    view = harness._DoneView(identity.session_id, identity.branch_id, 'turn:old')
    try:
        lane.on_terminal(view)
        assert client.entered.wait(5)
        state, tooltip = panel.state_text(), bubble.toolTip()
        if change == 'turn':
            panel._turn_serial += 1
        elif change == 'branch':
            lane.note_recalled_branch(identity.session_id, view.turn_id, 'branch:next')
        elif change == 'context':
            lane.clear_turn_context()
        elif change == 'client':
            assistant._client = None
        else:
            pager.clear()
        client.release.set()
        assert wait_for_qt(lambda: not lane._usage_call.is_running(), budget=5)
        assert (panel.state_text(), bubble.toolTip()) == (state, tooltip)
    finally:
        client.release.set()
        assert wait_for_qt(lambda: client.inflight == 0, budget=5)
