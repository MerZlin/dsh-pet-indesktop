# -*- coding: utf-8 -*-
"""DELIVERY FINAL2 lane 阻断项顺序回归（真实 Qt 面板 + 真实 HarnessLane）。

覆盖最终二轮复核中 lane/面板交付面仍开放的项：

* N-P1-01 / DS P1-1：busy 前建立可取消派发票据；准备/写出/ACK 各阶段停止与确认关闭，
  未写不提交，已写待 ACK 走真实取消，迟到回执不碰已关闭/销毁面板；
* N-P1-02：历史打开使用导航票据，等待期间真实编辑/附件/新活回合阻止切走且不丢稿，
  拒绝与异常同样验票；
* N-P1-03：终态 session.list 独立异步 + 票据发布，不嵌套重入；旧终态列表迟到不写新会话
  （零帧与已发送两种顺序）；
* N-P1-04：历史通知先身份过滤，clear 边界与事实刷新分别保留，不被 pager 最后一条覆盖；
* N-P1-07：headless 未加载 Qt 的 off_gui 路径不 import PySide6；await_completion 提前退出
  不把未完成当 None；
* DS P3-1：rewind.read 后核关闭/上下文，失效不碰旧气泡或新会话。

不连真实 provider、不启动真实 pet-harness 子进程、不跑全量 pytest / Cargo / commit。
所有闸门是 threading.Event + 真实 Qt 事件循环；测试等旧 worker 真正退场。
"""
from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEvent, QTimer  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402
from shiboken6 import isValid  # noqa: E402

from pet import prepare_wait  # noqa: E402
from pet.assistant import harness_lane as lane_mod  # noqa: E402
from pet.assistant import harness_sessions  # noqa: E402
from pet.assistant import harness_session as session_mod  # noqa: E402
from pet.assistant import message_recall  # noqa: E402
from pet.assistant import off_gui  # noqa: E402
from pet.assistant import panel as asst_panel  # noqa: E402
from pet.assistant.harness_sessions import TranscriptPage  # noqa: E402
from pet.config import Config  # noqa: E402
from pet.harness_client import SessionIdentity  # noqa: E402
from tests.assistant_qt_support import wait_for_qt  # noqa: E402
from tests.test_assistant_harness_attachments import _DoneView  # noqa: E402
from tests.test_assistant_panel import _FakeService, _pump_deferred  # noqa: E402

app = QApplication.instance() or QApplication([])

PROFILE = "profile:local"
BACKEND = "backend:local-harness"
MAIN_BRANCH = session_mod.BRANCH_DEFAULT


@pytest.fixture(autouse=True)
def _isolate(monkeypatch, tmp_path):
    monkeypatch.setenv("PET_HARNESS_BIN", str(tmp_path / "no-pet-harness.exe"))
    message_recall.reset_memory()
    message_recall.reset_in_flight()
    yield
    message_recall.reset_memory()
    message_recall.reset_in_flight()


def _make_panel(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    config = Config(base=tmp_path / "config-root")
    config.set("assistant_harness_engine", session_mod.ENGINE_STDIO)
    config.set("assistant_harness_root", str(tmp_path / "harness-store"))
    config.set("chat_agent_write_root", str(workspace))
    config.set("chat_memory_enabled", False)
    config.set("assistant_harness_verify", "off")
    assert config.save() is True
    panel = asst_panel.AssistantPanel(config, service=_FakeService())
    lane = lane_mod.HarnessLane(panel)
    panel._harness_lane = lane
    return panel, lane, config, workspace


def _release(panel) -> None:
    if panel is not None and isValid(panel):
        lane_mod.close_lane(panel)
        panel.deleteLater()
        _pump_deferred()


def _drain_qt() -> None:
    if app is None:
        return
    for _ in range(3):
        app.processEvents()
    for receiver in list(app.topLevelWidgets()) + list(app.children()):
        QCoreApplication.sendPostedEvents(receiver, QEvent.Type.DeferredDelete)
    app.processEvents()


def _when_event(source, event: threading.Event, action, *, parent=None, timeout_ms=8000):
    """在真实 Qt 事件循环里等一个 Event，命中后在 GUI 线程执行 action。"""
    state = {"done": False, "error": None, "started": time.monotonic()}

    def poll() -> None:
        if state["done"]:
            return
        if state["error"] is not None:
            state["done"] = True
            timer.stop()
            raise state["error"]
        if event.is_set():
            state["done"] = True
            timer.stop()
            try:
                action()
            except BaseException as exc:  # noqa: BLE001 - 交回外层断言
                state["error"] = exc
            return
        if (time.monotonic() - state["started"]) * 1000 > timeout_ms:
            state["done"] = True
            timer.stop()
            state["error"] = TimeoutError("Qt barrier event was not set")

    timer = QTimer(parent)
    timer.setInterval(5)
    timer.timeout.connect(poll)
    timer.start()
    return state, timer


def _pump_until(condition, budget=5.0) -> bool:
    return wait_for_qt(condition, budget=budget)


# ------------------------------------------------------------------ fakes
class _FakeClient:
    instance_id = "instance:final2-lane"
    instance_epoch = 1
    profile_id = PROFILE
    backend_id = BACKEND
    failure = None
    connection_usable = True

    def __init__(self) -> None:
        self.failure = None
        self.sessions: set[str] = set()
        self.subscribe_calls: list = []
        self.call_calls: list = []

    def subscribe(self, callback):
        self.subscribe_calls.append(callback)
        return lambda: None

    def call(self, method, params, **_kwargs):
        self.call_calls.append((method, dict(params or {})))
        if method == "history.memorySources":
            return {"kind": "historyMemorySources", "sources": [],
                    "authority": {"available": True}}
        if method == "history.invalidate":
            return {"kind": "historyInvalidated", "invalidated": True}
        raise AssertionError(method)

    def list_all_sessions(self, **_kwargs):
        return [SimpleNamespace(session_id=sid, updated_at="", event_count=1,
                                terminal_state="completed")
                for sid in sorted(self.sessions)]

    def projection(self, identity):
        return SimpleNamespace(events=(), history_revision=(0, -1))

    def background_list(self, identity):
        from pet.harness_client.client import BackgroundList

        return BackgroundList.from_wire({
            "kind": "backgroundList", "ownerSessionId": identity.session_id,
            "processes": [], "runningCount": 0, "quiescent": True,
        })


class _Turn:
    def __init__(self, assistant, text, kwargs):
        self.assistant = assistant
        self.client = assistant._client
        self.identity = assistant.identity(kwargs["session_id"])
        self.turn_id = str(kwargs.get("turn_id") or "product-turn")
        self.harness_turn_id = "turn:" + self.turn_id
        self.submission = None
        self.submit_entered = threading.Event()
        self.submit_release = threading.Event()
        self.submit_release.set()
        self.submit_calls = 0
        self.submit_error = None
        self.cancel_calls = 0
        self.cancel_entered = threading.Event()
        self.cancel_release = threading.Event()
        self.cancel_release.set()
        self.cancel_result = SimpleNamespace(cancel_requested=True, quiescent=False)
        self.cancel_error = None
        self.closed = False
        self.started = False
        self.started_flag = threading.Event()

    def pending_approvals(self):
        return ()

    def submit(self):
        self.submit_calls += 1
        self.submit_entered.set()
        assert self.submit_release.wait(10), "submit gate was not released"
        if self.submit_error is not None:
            raise self.submit_error
        self.assistant._client.sessions.add(self.identity.session_id)
        return SimpleNamespace(receipt=None)

    def cancel(self, *_args, **_kwargs):
        self.cancel_calls += 1
        self.cancel_entered.set()
        assert self.cancel_release.wait(10), "cancel gate was not released"
        if self.cancel_error is not None:
            raise self.cancel_error
        return self.cancel_result

    def close(self):
        self.closed = True

    def start(self):
        self.started = True
        self.started_flag.set()


class _Assistant:
    """进程内 assistant 替身：submit_turn / turn.submit / cancel 都能单独卡住。"""

    def __init__(self, workspace):
        self.workspace = str(workspace)
        self._client = _FakeClient()
        self.turns: list = []
        self.prepare_entered = threading.Event()
        self.prepare_release = threading.Event()
        self.gate_prepare = False
        self.submit_error_prepare = None
        self.close_calls = 0
        self.closed_while_prepare = False
        self.threads: list = []

    def client(self):
        return self._client

    def identity(self, session_id):
        return SessionIdentity(PROFILE, BACKEND, session_mod.session_token(session_id),
                               MAIN_BRANCH)

    def available(self):
        return True

    def unavailable_reason(self):
        return ""

    def submit_refusal(self):
        return ""

    def submit_turn(self, text, **kwargs):
        self.threads.append(threading.current_thread().ident)
        if self.gate_prepare:
            self.prepare_entered.set()
            assert self.prepare_release.wait(10), "prepare gate was not released"
            if self.submit_error_prepare is not None:
                raise self.submit_error_prepare
        turn = _Turn(self, text, kwargs)
        self.turns.append(turn)
        return turn

    def close(self):
        self.close_calls += 1
        if self.gate_prepare and not self.prepare_release.is_set():
            self.closed_while_prepare = True


def _install(lane, assistant):
    lane._assistant = assistant
    lane.session_metas = lambda: []
    return assistant


def _terminal_view(lane, *, session_id=None, branch=MAIN_BRANCH, turn_id="turn:old",
                   summary="A 失败结论", failed=True):
    view = _DoneView(session_id=session_id or lane.harness_session_id(),
                     branch_id=branch, turn_id=turn_id)
    if failed:
        view.terminal_state = "failed"
        view.outcome = "failed"
        view.summary = summary
        view.reason_codes = ("provider_error",)
        view.job_view = lambda: {"status": "failed", "summary": summary, "error": summary}
        can_retry = [True]

        def offer():
            return SimpleNamespace(show=True, can_retry=can_retry[0],
                                   can_continue=False, title="上一轮没有做成",
                                   detail=summary)

        view.recovery_offer = offer
    return view


# ================================================================== N-P1-01 / DS P1-1
def test_stop_before_submit_write_invalidates_dispatch(tmp_path):
    panel, lane, _config, workspace = _make_panel(tmp_path)
    assistant = _Assistant(workspace)
    assistant.gate_prepare = True
    _install(lane, assistant)
    state = {}
    try:
        panel.set_input_text("准备阶段被停止")
        driver_state, _timer = _when_event(
            panel, assistant.prepare_entered,
            lambda: (panel.stop_button.click(), assistant.prepare_release.set()),
            parent=panel)
        panel.send_message()
        assert driver_state["error"] is None, driver_state["error"]
        _drain_qt()
        problems = []
        if assistant.turns and assistant.turns[0].submit_calls:
            problems.append("停止后未写的提交仍然写出（turn.submit 被调用）")
        if assistant.turns and assistant.turns[0].started:
            problems.append("停止后未收口的回合并被启动")
        if lane.turn is not None:
            problems.append(f"停止后 lane.turn 仍挂着：{lane.turn!r}")
        if panel._busy:
            problems.append("停止后面板仍停在 busy")
        if assistant.turns and not assistant.turns[0].closed:
            problems.append("停止后已构造但未认领的回合没有关闭")
        assert not problems, "; ".join(problems)
    finally:
        assistant.prepare_release.set()
        if lane.turn is not None:
            lane.turn.close()
            lane.turn = None
        _release(panel)


def test_stop_during_pending_submit_ack_tracks_terminal_until_settled(tmp_path):
    panel, lane, _config, workspace = _make_panel(tmp_path)
    assistant = _Assistant(workspace)
    _install(lane, assistant)
    turn_holder = {}

    def observe_submit_turn(text, **kwargs):
        turn = _Turn(assistant, text, kwargs)
        turn.submit_release = threading.Event()
        turn.submit_release.clear()
        assistant.turns.append(turn)
        turn_holder["turn"] = turn
        return turn

    assistant.submit_turn = observe_submit_turn
    try:
        driver_state = {"done": False, "error": None, "started": time.monotonic()}
        timer = QTimer(panel)
        timer.setInterval(5)

        def poll():
            if driver_state["done"]:
                return
            current = turn_holder.get("turn")
            if current is not None and current.submit_entered.is_set():
                driver_state["done"] = True
                timer.stop()
                panel.stop_button.click()
                current.submit_release.set()
            elif (time.monotonic() - driver_state["started"]) * 1000 > 8000:
                driver_state["done"] = True
                driver_state["error"] = TimeoutError("submit entry gate not reached")
                timer.stop()
                if current is not None:
                    current.submit_release.set()

        timer.timeout.connect(poll)
        timer.start()
        panel.set_input_text("写出后待 ACK 被停止")
        panel.send_message()
        assert driver_state["error"] is None, driver_state["error"]
        turn = turn_holder["turn"]
        assert turn.submit_calls == 1
        assert _pump_until(lambda: turn.cancel_calls > 0, 5), (
            "已写待 ACK 的提交在停止后没有发出真实取消")
        assert _pump_until(
            lambda: lane.turn is turn and panel._busy
            and "正在停止" in panel.state_text(), 5), (
            f"取消 ACK（quiescent=False）后应继续跟踪终态："
            f"busy={panel._busy} turn={lane.turn!r} state={panel.state_text()!r}")
        assert not turn.closed, "取消 ACK 不是终态，不得提前关闭回合"
        assert turn.started, "待 ACK 停止后仍应启动真实终态消费"
        assert panel._active_request_id == turn.turn_id
        view = _terminal_view(lane, turn_id=turn.harness_turn_id, failed=False)
        view.terminal_state = "cancelled"
        view.outcome = "cancelled"
        lane.on_terminal(view)
        _drain_qt()
        assert _pump_until(lambda: not panel._busy and lane.turn is None, 5)
        assert panel._active_request_id is None
        assert not lane.has_active_dispatch()
    finally:
        if turn_holder.get("turn") is not None:
            turn_holder["turn"].submit_release.set()
            turn_holder["turn"].cancel_release.set()
        if lane.turn is not None:
            lane.turn.close()
            lane.turn = None
        _release(panel)


@pytest.mark.parametrize("phase", ["prepare", "submit-ack", "submit-error"])
def test_close_handoff_cancels_or_closes_late_dispatch_without_touching_panel(
        tmp_path, phase):
    panel, lane, _config, workspace = _make_panel(tmp_path)
    assistant = _Assistant(workspace)
    lane._assistant = assistant
    lane.session_metas = lambda: []
    assistant.gate_prepare = phase == "prepare"
    turn_holder = {}
    entered = threading.Event()

    def submit_turn(text, **kwargs):
        assistant.threads.append(threading.current_thread().ident)
        if assistant.gate_prepare:
            assistant.prepare_entered.set()
            assert assistant.prepare_release.wait(10), "prepare gate was not released"
        turn = _Turn(assistant, text, kwargs)
        if phase == "submit-ack":
            turn.submit_entered = entered
            turn.submit_release = threading.Event()
            # submit 写成功后等待放行 ACK
            turn.submit_release.clear()
        if phase == "submit-error":
            from pet.harness_client import HarnessTimeout

            turn.submit_entered = entered
            turn.submit_release = threading.Event()
            turn.submit_release.clear()
            turn.submit_error = HarnessTimeout("submit ack lost")
        assistant.turns.append(turn)
        turn_holder["turn"] = turn
        return turn

    assistant.submit_turn = submit_turn
    panel.show()
    try:
        panel.set_input_text("关窗时在派发中")
        if phase == "prepare":
            def close_now():
                try:
                    panel._close_confirmed = True
                    panel.close()
                finally:
                    assistant.prepare_release.set()
            driver_state, _timer = _when_event(
                panel, assistant.prepare_entered, close_now, parent=panel)
            panel.send_message()
        else:
            def close_now():
                try:
                    panel._close_confirmed = True
                    panel.close()
                finally:
                    turn_holder["turn"].submit_release.set()
            driver_state, _timer = _when_event(panel, entered, close_now, parent=panel)
            panel.send_message()
        assert driver_state["error"] is None, driver_state["error"]
        _drain_qt()
        turn = turn_holder.get("turn")
        assert turn is not None, "没有构造出回合，场景无效"
        if phase == "prepare":
            assert turn.submit_calls == 0, "确认关闭后仍对未写回合调用 submit"
            assert turn.closed, "确认关闭后未认领回合没有关闭"
        else:
            assert turn.submit_calls == 1
            assert _pump_until(lambda: turn.closed, 5), "关闭后迟到回执没有收口回合"
            if phase == "submit-ack":
                assert _pump_until(lambda: turn.cancel_calls > 0, 5), (
                    "确认关闭后已写待 ACK 回执没有走真实取消")
        assert _pump_until(lambda: assistant.close_calls >= 1, 5), (
            "派发票据结算后没有释放延迟的连接")
        assert not turn.started, "确认关闭后回合仍被启动"
    finally:
        assistant.prepare_release.set()
        if turn_holder.get("turn") is not None:
            turn_holder["turn"].submit_release.set()
        if isValid(panel):
            _release(panel)


# ================================================================== N-P1-02
def _nav_fixture(tmp_path, monkeypatch):
    panel, lane, config, workspace = _make_panel(tmp_path)
    assistant = _Assistant(workspace)
    _install(lane, assistant)
    client = assistant._client
    online_b = "session:nav-b"
    monkeypatch.setattr(lane, "owns_session",
                        lambda session_id, on_failure=None, **_kw:
                        str(session_id) == online_b)
    transcript_entered = threading.Event()
    transcript_release = threading.Event()
    transcript_error = {"error": None}
    page_mode = {"mode": "ok"}

    def slow_open(_assistant, session_id, **kwargs):
        transcript_entered.set()
        assert transcript_release.wait(10), "open_transcript gate was not released"
        if transcript_error["error"] is not None:
            raise transcript_error["error"]
        return TranscriptPage(
            events=(), turns=(), view=None, high_watermark=0, client=client,
            identity=assistant.identity(session_id), history_revision=(0, -1))

    monkeypatch.setattr(harness_sessions, "open_transcript", slow_open)
    return panel, lane, assistant, client, online_b, transcript_entered, transcript_release, transcript_error, page_mode


@pytest.mark.parametrize("change", ["text", "attachment"])
def test_history_open_ticket_blocks_switch_when_editor_changed(tmp_path, monkeypatch, change):
    (panel, lane, _assistant, _client, online_b, entered, release, _err,
     _mode) = _nav_fixture(tmp_path, monkeypatch)
    try:
        doc = tmp_path / "nav-doc.txt"
        doc.write_text("attachment", encoding="utf-8")
        local_before = panel.current_session_id()
        result_holder = {}

        def edit():
            if change == "text":
                panel.input.insertPlainText("等待期间的新输入")
            else:
                assert panel.add_attachments([doc])
            release.set()

        _when_event(panel, entered, edit, parent=panel)
        result_holder["opened"] = panel.select_session(online_b)
        _drain_qt()
        problems = []
        if result_holder["opened"]:
            problems.append("等待期间编辑/加附件后仍切走了历史会话")
        if panel.current_session_id() != local_before:
            problems.append(f"会话被切走：{local_before!r} -> {panel.current_session_id()!r}")
        if lane.harness_session_id() == session_mod.session_token(online_b):
            problems.append("lane 已切到 B")
        if change == "text" and "等待期间的新输入" not in panel.input_text():
            problems.append(f"新输入丢失：{panel.input_text()!r}")
        if change == "attachment" and doc not in panel.attachment_paths:
            problems.append(f"新附件丢失：{panel.attachment_paths!r}")
        assert not problems, "; ".join(problems)
    finally:
        release.set()
        _release(panel)


def test_history_open_ticket_blocks_switch_when_new_turn_started(tmp_path, monkeypatch):
    (panel, lane, assistant, _client, online_b, entered, release, _err,
     _mode) = _nav_fixture(tmp_path, monkeypatch)
    try:
        local_before = panel.current_session_id()
        started_turn = {}

        def send_while_waiting():
            panel.set_input_text("等待期间新发的回合")
            panel.send_message()
            started_turn["turn"] = lane.turn
            release.set()

        _when_event(panel, entered, send_while_waiting, parent=panel)
        opened = panel.select_session(online_b)
        _drain_qt()
        problems = []
        if opened:
            problems.append("等待期间已有新活回合后仍覆盖切到 B")
        if panel.current_session_id() != local_before:
            problems.append("新回合上下文被历史打开切走")
        if lane.turn is not started_turn.get("turn") or lane.turn is None:
            problems.append("等待期间的新活回合被切走/清掉")
        if lane.harness_session_id() == session_mod.session_token(online_b):
            problems.append("lane 已切到 B")
        if not panel._busy:
            problems.append("新活回合的 busy 被历史打开清掉")
        assert not problems, "; ".join(problems)
    finally:
        release.set()
        if lane.turn is not None:
            lane.turn.close()
            lane.turn = None
        _release(panel)


def test_history_open_error_after_context_change_is_not_reported(tmp_path, monkeypatch):
    (panel, lane, _assistant, _client, online_b, entered, release, error_box,
     _mode) = _nav_fixture(tmp_path, monkeypatch)
    error_box["error"] = harness_sessions.TranscriptAnchorUnavailable("旧错误不该上屏")
    try:
        panel.set_input_text("打开前保留")
        panel._set_state("原来的状态")

        def edit():
            panel.input.insertPlainText(" + 新编辑")
            release.set()

        _when_event(panel, entered, edit, parent=panel)
        opened = panel.select_session(online_b)
        _drain_qt()
        assert not opened
        assert panel.current_session_id() != session_mod.session_token(online_b)
        assert "旧错误不该上屏" not in panel.state_text(), panel.state_text()
        assert "打不开这条会话" not in panel.state_text(), panel.state_text()
        assert "+ 新编辑" in panel.input_text()
    finally:
        release.set()
        _release(panel)


@pytest.mark.parametrize("outcome", ["not-owned", "discover-error"])
def test_history_auth_failure_is_ticketed_before_on_failure(
        tmp_path, monkeypatch, outcome):
    panel, lane, _config, workspace = _make_panel(tmp_path)
    assistant = _Assistant(workspace)
    _install(lane, assistant)
    entered = threading.Event()
    release = threading.Event()
    failures: list = []

    def slow_discover(*_args, **_kwargs):
        entered.set()
        assert release.wait(10), "discover gate was not released"
        if outcome == "discover-error":
            from pet.harness_client import HarnessConnectError

            raise HarnessConnectError("discover failed")
        return ()

    monkeypatch.setattr(harness_sessions, "discover", slow_discover)
    try:
        panel.set_input_text("验权前编辑")
        _when_event(panel, entered,
                    lambda: (panel.input.insertPlainText(" + 新编辑"), release.set()),
                    parent=panel)
        opened = lane.open_if_owned("session:auth-target", on_failure=failures.append)
        _drain_qt()
        assert opened is False
        assert failures == [], f"上下文变更后仍把旧失败交给 on_failure：{failures!r}"
    finally:
        release.set()
        _release(panel)


# ================================================================== N-P1-03
def test_terminal_session_list_is_async_ticketed_and_cannot_write_new_session(
        tmp_path, monkeypatch):
    panel, lane, _config, workspace = _make_panel(tmp_path)
    assistant = _Assistant(workspace)
    lane._assistant = assistant
    monkeypatch.setattr(lane, "refresh_background_services", lambda: True)
    # 让终态视图可有恢复卡，并能区分 A/B 的 session.list 结果。
    a_entered = threading.Event()
    a_release = threading.Event()
    calls: list = []

    def discover(config, assistant=None, **_kwargs):
        calls.append((threading.current_thread().ident, _on_gui()))
        if len(calls) == 1:
            a_entered.set()
            assert a_release.wait(10), "A session.list gate was not released"
            return (harness_sessions.HarnessSessionMeta(
                session_id="session:A", title="A 迟到列表"),)
        return (harness_sessions.HarnessSessionMeta(
            session_id="session:B", title="B 新列表"),)

    try:
        # 当前是 A：放一个在途回合，使终态拥有 UI；装慢 discover 前先清 busy 刷新。
        turn = _Turn(assistant, "A", {"session_id": panel.current_session_id(),
                                       "turn_id": "old"})
        lane.turn = turn
        panel._active_request_id = turn.turn_id
        panel._set_busy(True)
        bubble = panel._add_bubble("assistant")
        monkeypatch.setattr(harness_sessions, "discover", discover)
        view_a = _terminal_view(lane, turn_id=turn.harness_turn_id)
        action_state = {}

        def switch_to_b():
            try:
                panel.new_session()
                action_state["online_b"] = lane.harness_session_id()
                action_state["state_b"] = panel.state_text()
            finally:
                a_release.set()

        driver_state, _timer = _when_event(
            panel, a_entered, switch_to_b, parent=panel)
        fallback = QTimer()
        fallback.setSingleShot(True)
        fallback.timeout.connect(a_release.set)
        fallback.start(900)
        started = time.perf_counter()
        lane.on_terminal(view_a)
        elapsed = time.perf_counter() - started
        fallback.stop()
        assert elapsed < 0.35, (
            f"终态 session.list 仍在 GUI 嵌套等待（{elapsed:.3f}s）")
        assert _pump_until(lambda: driver_state["done"], 3), "B 切换动作没有执行"
        assert driver_state["error"] is None, driver_state["error"]
        assert _pump_until(lambda: a_entered.is_set(), 3), "A 的异步列表没有发出"
        assert not panel._busy and lane.turn is None
        assert _pump_until(lambda: panel._row_of_session("session:B") >= 0, 3), (
            f"B 的列表没有完成：{[m.session_id for m in panel._session_metas]}")
        online_b = action_state["online_b"]
        state_b_before = action_state["state_b"]
        # A 的迟到列表已放行：旧终态结果不得写进 B。
        assert _pump_until(lambda: len(calls) >= 2, 3)
        _drain_qt()
        problems = []
        if lane.harness_session_id() != online_b:
            problems.append("旧终态列表把会话切回了 A")
        if panel.session_list.count() and any(
                panel.session_list.item(i) is not None
                and panel.session_list.item(i).data(0x0100) == "session:A"
                for i in range(panel.session_list.count())):
            problems.append("A 的迟到列表写进了 B 的侧栏快照")
        if panel.state_text() != state_b_before:
            problems.append("A 的旧终态状态覆盖了 B："
                            f"{state_b_before!r} -> {panel.state_text()!r}")
        if lane._recovery_card is not None:
            problems.append("A 的恢复卡被挂到 B 上")
        assert not problems, "; ".join(problems)
    finally:
        a_release.set()
        if lane.turn is not None:
            lane.turn.close()
            lane.turn = None
        _release(panel)


def test_terminal_list_late_result_does_not_overwrite_sent_b_session(
        tmp_path, monkeypatch):
    panel, lane, _config, workspace = _make_panel(tmp_path)
    assistant = _Assistant(workspace)
    lane._assistant = assistant
    monkeypatch.setattr(lane, "refresh_background_services", lambda: True)
    a_entered = threading.Event()
    a_release = threading.Event()
    call_no = {"n": 0}

    def discover(config, assistant=None, **_kwargs):
        call_no["n"] += 1
        if call_no["n"] == 1:
            a_entered.set()
            assert a_release.wait(10)
            return (harness_sessions.HarnessSessionMeta(
                session_id="session:A", title="A 迟到列表"),)
        return ()

    try:
        turn_a = _Turn(assistant, "A", {"session_id": panel.current_session_id(),
                                         "turn_id": "old"})
        lane.turn = turn_a
        panel._active_request_id = turn_a.turn_id
        panel._set_busy(True)
        panel._add_bubble("assistant")
        monkeypatch.setattr(harness_sessions, "discover", discover)
        view_a = _terminal_view(lane, turn_id=turn_a.harness_turn_id)
        action_state = {}

        def switch_and_send():
            try:
                panel.new_session()
                action_state["online_b"] = lane.harness_session_id()
                panel.set_input_text("B 发一句")
                panel.send_message()
                action_state["turn_b"] = lane.turn
                action_state["state_b"] = panel.state_text()
            finally:
                a_release.set()

        driver_state, _timer = _when_event(
            panel, a_entered, switch_and_send, parent=panel)
        fallback = QTimer()
        fallback.setSingleShot(True)
        fallback.timeout.connect(a_release.set)
        fallback.start(900)
        started = time.perf_counter()
        lane.on_terminal(view_a)
        elapsed = time.perf_counter() - started
        fallback.stop()
        assert elapsed < 0.35, f"终态 session.list 阻塞 GUI 嵌套等待（{elapsed:.3f}s）"
        assert _pump_until(lambda: driver_state["done"], 3)
        assert driver_state["error"] is None, driver_state["error"]
        assert _pump_until(lambda: a_entered.is_set(), 3)
        online_b = action_state["online_b"]
        turn_b = action_state.get("turn_b")
        assert turn_b is not None and panel._busy
        state_b = action_state["state_b"]
        _drain_qt()
        assert lane.harness_session_id() == online_b
        assert lane.turn is turn_b and panel._busy
        assert panel.state_text() == state_b
        assert lane._recovery_card is None
    finally:
        a_release.set()
        if lane.turn is not None:
            lane.turn.close()
            lane.turn = None
        _release(panel)


# ================================================================== N-P1-04
def _history_fixture(tmp_path, monkeypatch):
    panel, lane, config, workspace = _make_panel(tmp_path)
    assistant = _Assistant(workspace)
    lane._assistant = assistant
    client = assistant._client
    pager = lane._history_surface()
    identity = assistant.identity("session:history-a")
    pager.client, pager.identity = client, identity
    list_entered = threading.Event()
    list_release = threading.Event()

    def slow_discover(*_args, **_kwargs):
        list_entered.set()
        assert list_release.wait(10), "session.list gate was not released"
        return ()

    monkeypatch.setattr(harness_sessions, "discover", slow_discover)
    rereads: list = []
    facts: list = []

    def fake_refresh(client_arg, identity_arg, floor, *, root=""):
        rereads.append((identity_arg, floor))
        revision = client_arg.projection(identity_arg).history_revision
        return TranscriptPage(
            events=(), turns=(), view=None, high_watermark=floor or 0,
            client=client_arg, identity=identity_arg, history_revision=revision)

    monkeypatch.setattr(harness_sessions, "refresh_transcript", fake_refresh)
    monkeypatch.setattr(lane, "_refresh_memory_page",
                        lambda **kwargs: facts.append(kwargs))
    return (panel, lane, client, identity, pager, list_entered, list_release,
            rereads, facts)


def _notice_params(client, identity, mode, *, through=7, session_id=None):
    scope = identity.to_wire(instance_id=client.instance_id,
                             instance_epoch=client.instance_epoch)
    if session_id is not None:
        scope = dict(scope, sessionId=session_id)
    return {"kind": "history_invalidated", "mode": mode, "version": 1,
            "throughSequence": through, "identity": scope}


@pytest.mark.parametrize("second", ["fact", "other-session"])
def test_history_notice_identity_filtered_and_clear_boundary_not_lost(
        tmp_path, monkeypatch, second):
    (panel, lane, client, identity, pager, list_entered, list_release,
     rereads, facts) = _history_fixture(tmp_path, monkeypatch)
    try:
        panel._add_bubble("user", "要被清掉的历史")
        panel._add_bubble("assistant", "旧正文")
        assert panel._bubbles
        clear_params = _notice_params(client, identity, "clear", through=7)
        if second == "fact":
            other_params = _notice_params(client, identity, "forget",
                                          through=0, session_id=identity.session_id)
        else:
            other_params = _notice_params(client, identity, "forget",
                                          through=0, session_id="session:history-other")

        def fire_notices():
            pager._changed.emit(client, clear_params)
            pager._changed.emit(client, other_params)
            QCoreApplication.processEvents()
            list_release.set()

        _when_event(panel, list_entered, fire_notices, parent=panel)
        panel.refresh_sessions()      # 慢 session.list → 嵌套等待，通知先被延后
        assert _pump_until(lambda: bool(rereads), 5), (
            f"clear 边界被后续通知覆盖：rereads={rereads!r} facts={facts!r} "
            f"bubbles={len(panel._bubbles)}")
        assert _pump_until(lambda: not panel._bubbles, 3), panel._bubbles
        if second == "fact":
            assert _pump_until(lambda: bool(facts), 3), "同一批事实刷新被 clear 吞掉"
        else:
            assert facts == [], "别的会话的 fact 通知不应触发当前会话事实刷新"
    finally:
        list_release.set()
        _release(panel)


# ================================================================== N-P1-07
def test_off_gui_headless_run_never_imports_pyside6(tmp_path):
    marker = tmp_path / "qt-imported.txt"
    blocker = tmp_path / "block"
    blocker.mkdir()
    (blocker / "sitecustomize.py").write_text(
        "import os, sys\n"
        "marker = os.environ.get('NOPT_QT_MARKER')\n"
        "class Blocker:\n"
        "    def find_spec(self, fullname, path=None, target=None):\n"
        "        if fullname == 'PySide6' or fullname.startswith('PySide6.'):\n"
        "            if marker:\n"
        "                with open(marker, 'a', encoding='utf-8') as fh:\n"
        "                    fh.write(fullname + '\\n')\n"
        "            raise ImportError('PySide6 blocked')\n"
        "        return None\n"
        "sys.meta_path.insert(0, Blocker())\n",
        encoding="utf-8")
    env = os.environ.copy()
    env["PYTHONPATH"] = os.pathsep.join([str(blocker), str(Path(__file__).resolve().parents[1])])
    env["NOPT_QT_MARKER"] = str(marker)
    env["PYTHONIOENCODING"] = "utf-8"
    for key in ("QT_QPA_PLATFORM", "QT_PLUGIN_PATH", "QT_QPA_PLATFORM_PLUGIN_PATH"):
        env.pop(key, None)
    proc = subprocess.run(
        [sys.executable, "-c",
         "from pet.assistant import off_gui\n"
         "assert off_gui.run(lambda: 'ok') == 'ok'\n"],
        cwd=str(Path(__file__).resolve().parents[1]), env=env,
        capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert proc.returncode == 0, (proc.stdout, proc.stderr)
    assert not marker.exists() or marker.read_text(encoding="utf-8") == "", (
        "headless off_gui 路径 import 了 PySide6：" + (
            marker.read_text(encoding="utf-8") if marker.exists() else ""))


def test_off_gui_early_await_exit_does_not_return_none_for_unfinished_work(monkeypatch):
    original = prepare_wait.await_completion
    armed = {"early": True}

    def early_exit(job, **kwargs):
        if armed["early"]:
            armed["early"] = False

            def quit_loop():
                loop = job.get("loop")
                if loop is not None:
                    loop.quit()

            QTimer.singleShot(0, quit_loop)
        return original(job, **kwargs)

    monkeypatch.setattr(prepare_wait, "await_completion", early_exit)
    release = threading.Event()
    timer = threading.Timer(0.15, release.set)
    timer.start()

    def work():
        assert release.wait(5), "worker gate was not released"
        return "late-result"

    try:
        assert off_gui.run(work, name="early-exit-test") == "late-result"
    finally:
        release.set()
        timer.cancel()


# ================================================================== DS P3-1
def test_rewind_read_rechecks_close_and_context_after_wait(tmp_path, monkeypatch):
    panel, lane, _config, workspace = _make_panel(tmp_path)
    assistant = _Assistant(workspace)
    _install(lane, assistant)
    client = assistant._client
    read_entered = threading.Event()
    read_release = threading.Event()

    def read_rewind(identity, turn_id):
        read_entered.set()
        assert read_release.wait(10), "rewind.read gate was not released"
        return {"availability": "ready", "revision": 1,
                "entries": [{"target": {"normalized": str(tmp_path / "a.txt")},
                             "after": {"digest": "sha256:x"}}]}

    client.read_rewind = read_rewind
    monkeypatch.setattr(lane, "refresh_background_services", lambda: True)
    try:
        turn = _Turn(assistant, "undo", {"session_id": panel.current_session_id(),
                                          "turn_id": "rewind"})
        lane.turn = turn
        bubble = panel._add_bubble("assistant")
        # 记录 _finish_turn_rewind 等待期间切去新会话；回来不得碰旧气泡/新会话。
        switched = {}

        def switch_while_reading():
            panel.new_session()
            switched["local"] = panel.current_session_id()
            switched["bubbles"] = list(panel._bubbles)
            read_release.set()

        _when_event(panel, read_entered, switch_while_reading, parent=panel)
        panel._finish_turn_rewind(bubble, turn_id="turn:rewind")
        _drain_qt()
        assert switched.get("local") == panel.current_session_id(), "场景未切到新会话"
        # 旧气泡已不在当前会话；撤回可撤状态不得挂到它或新状态行。
        assert bubble not in panel._bubbles
        assert not getattr(bubble, "_rewind_turn", ""), "旧气泡被迟到 rewind 结果写入"
        from pet.assistant.problem_notice import PROBLEM_REWIND

        assert PROBLEM_REWIND not in panel._problems, "迟到 rewind 把问题行写进了新会话"
    finally:
        read_release.set()
        if lane.turn is not None:
            lane.turn.close()
            lane.turn = None
        _release(panel)


def _on_gui() -> bool:
    from PySide6.QtCore import QThread

    return QThread.currentThread() == app.thread()
