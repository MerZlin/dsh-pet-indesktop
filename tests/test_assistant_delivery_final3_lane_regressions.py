# -*- coding: utf-8 -*-
"""DELIVERY FINAL3 lane 回归：恢复入口单 ID、取消 ACK 语义、关窗收尾与侧栏复位。"""
from __future__ import annotations

import os
import threading
import time
from types import SimpleNamespace

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QTimer  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402
from shiboken6 import isValid  # noqa: E402

from pet.assistant import entry as asst_entry  # noqa: E402
from pet.assistant import harness_context as context_mod  # noqa: E402
from pet.assistant import harness_lane as lane_mod  # noqa: E402
from pet.assistant import harness_session as session_mod  # noqa: E402
from pet.assistant import harness_sessions  # noqa: E402
from pet.assistant.harness_sessions import TranscriptPage  # noqa: E402
from tests import test_assistant_delivery_final2_lane_regressions as f2  # noqa: E402
from tests.test_assistant_budget_top_up import _view as _budget_view  # noqa: E402

app = QApplication.instance() or QApplication([])
_pump_until = f2._pump_until


@pytest.fixture(autouse=True)
def _isolate(monkeypatch, tmp_path):
    monkeypatch.setenv("PET_HARNESS_BIN", str(tmp_path / "no-pet-harness.exe"))
    session_mod_reset()
    yield
    session_mod_reset()


def session_mod_reset():
    from pet.assistant import message_recall

    message_recall.reset_memory()
    message_recall.reset_in_flight()


def _setup(tmp_path):
    panel, lane, config, workspace = f2._make_panel(tmp_path)
    assistant = f2._Assistant(workspace)
    f2._install(lane, assistant)
    return panel, lane, assistant, config, workspace


def _recovery_view(entry):
    if entry == "top-up":
        return _budget_view()
    return SimpleNamespace(
        terminal_state="failed",
        is_terminal=True,
        turn_id="turn:prev-recovery",
        reason_codes=("provider_error",),
        harness_reason_codes=(),
        summary="上一轮没有做成",
        summary_detail="",
        summary_kind="failed",
        can_continue=True,
        can_retry=True,
        pending_items=(),
        tools=(),
        reconcile_pending=(),
        unknown_facts=(),
        tools_total=0,
        quiescence={},
        reconcile_records=(),
        recovery_offer=lambda: SimpleNamespace(
            show=True, title="上一轮没有做成", detail="上一轮没有做成",
            can_continue=True, can_retry=True),
    )


def _prepare_recovery_lane(lane, entry):
    lane._last = {"user_text": "恢复原话", "display_text": "恢复原话",
                  "has_attachments": False}
    lane._last_origin = lane._context_token()
    lane.last_view = _recovery_view(entry)


def _invoke_entry(lane, entry):
    if entry == "retry":
        return lane.retry_turn()
    if entry == "continue":
        return lane.continue_turn()
    return lane.grant_budget_top_up()


class _SubmitGateDriver:
    """等真实 _Turn.submit 入口置位后执行动作（不在构造 turn 时抢跑）。"""

    def __init__(self, panel, turn_holder, action):
        self.state = {"done": False, "error": None, "started": time.monotonic()}
        self.turn_holder = turn_holder
        self.action = action
        self.timer = QTimer(panel)
        self.timer.setInterval(5)
        self.timer.timeout.connect(self._poll)

    def start(self):
        self.timer.start()

    def _poll(self):
        if self.state["done"]:
            return
        turn = self.turn_holder.get("turn")
        if turn is not None and turn.submit_entered.is_set():
            self.state["done"] = True
            self.timer.stop()
            try:
                self.action(turn)
            except BaseException as exc:  # noqa: BLE001 - 交回测试断言
                self.state["error"] = exc
        elif (time.monotonic() - self.state["started"]) > 8.0:
            self.state["done"] = True
            self.state["error"] = TimeoutError("submit entry gate not reached")
            self.timer.stop()
            if turn is not None:
                turn.submit_release.set()


def test_explicit_turn_id_mismatch_with_ticket_is_rejected(tmp_path):
    panel, lane, assistant, _config, _workspace = _setup(tmp_path)
    try:
        context = context_mod.build(panel.config, session=panel.session, user_text="x")
        ticket = lane._begin_dispatch_ticket("ticket-a")
        result = lane._dispatch(
            context, "x", ticket=ticket, turn_id="ticket-b",
            context_origin=lane._context_token())
        assert result is False
        assert ticket.settled is True
        assert not lane.has_active_dispatch()
        assert assistant.turns == [], "显式 ID 与票据不一致时仍调用了 submit_turn"
        assert not panel._busy
        assert panel._active_request_id is None
    finally:
        if lane.turn is not None:
            lane.turn.close()
            lane.turn = None
        f2._release(panel)


@pytest.mark.parametrize("entry", ["retry", "continue", "top-up"])
@pytest.mark.parametrize("phase", ["prepare", "ack"])
def test_recovery_entries_use_one_turn_id_and_stop_settles_before_resend(
        tmp_path, entry, phase):
    panel, lane, assistant, _config, _workspace = _setup(tmp_path)
    turn_holder = {}
    ticket_holder = {}
    original_submit_turn = assistant.submit_turn
    try:
        _prepare_recovery_lane(lane, entry)
        if phase == "prepare":
            assistant.gate_prepare = True

            def driver_action():
                ticket = lane._active_dispatch
                ticket_holder["ticket"] = ticket
                panel.stop_button.click()
                assistant.prepare_release.set()

            driver_state, _timer = f2._when_event(
                panel, assistant.prepare_entered, driver_action, parent=panel)
            result = _invoke_entry(lane, entry)
            assert driver_state["error"] is None, driver_state["error"]
            turn = assistant.turns[-1]
            ticket_id = ticket_holder["ticket"].turn_id
            assert turn.turn_id == ticket_id, (
                f"{entry}/{phase}: 派发 ID 不一致 ticket={ticket_id!r} "
                f"turn={turn.turn_id!r}")
            assert turn.submit_calls == 0
            assert turn.closed
            assert _pump_until(
                lambda: not panel._busy and panel._active_request_id is None
                and lane.turn is None and not lane.has_active_dispatch(), 5), (
                f"prepare 停止后未清干净：busy={panel._busy} "
                f"active={panel._active_request_id!r} turn={lane.turn!r}")
            assert ticket_holder["ticket"].settled
            assistant.gate_prepare = False
        else:
            entered = threading.Event()

            def wrapped_submit_turn(text, **kwargs):
                turn = original_submit_turn(text, **kwargs)
                turn.submit_entered = entered
                turn.submit_release = threading.Event()
                turn.submit_release.clear()
                assistant.turns[-1] = turn
                turn_holder["turn"] = turn
                return turn

            assistant.submit_turn = wrapped_submit_turn

            def driver_action(turn):
                ticket_holder["ticket"] = lane._active_dispatch
                panel.stop_button.click()
                turn.submit_release.set()

            driver = _SubmitGateDriver(panel, turn_holder, driver_action)
            driver.start()
            result = _invoke_entry(lane, entry)
            assert driver.state["error"] is None, driver.state["error"]
            turn = turn_holder["turn"]
            ticket_id = ticket_holder["ticket"].turn_id
            assert turn.turn_id == ticket_id, (
                f"{entry}/ack: 派发 ID 不一致 ticket={ticket_id!r} "
                f"turn={turn.turn_id!r}")
            assert turn.submit_calls == 1
            assert _pump_until(lambda: turn.cancel_calls > 0, 5), (
                f"{entry}/ack: 停止后未发出真实取消")
            assert _pump_until(
                lambda: lane.turn is turn and panel._busy
                and "正在停止" in panel.state_text(), 5), (
                f"{entry}/ack: 取消 ACK（quiescent=False）后未保留终态跟踪："
                f"turn={lane.turn!r} busy={panel._busy} state={panel.state_text()!r}")
            assert panel._active_request_id == turn.turn_id
            assert not turn.closed and turn.started
            assert ticket_holder["ticket"].settled
            view = f2._terminal_view(lane, turn_id=turn.harness_turn_id, failed=False)
            view.terminal_state = "cancelled"
            view.outcome = "cancelled"
            lane.on_terminal(view)
            f2._drain_qt()
            assert _pump_until(
                lambda: not panel._busy and panel._active_request_id is None
                and lane.turn is None and not lane.has_active_dispatch(), 5), (
                f"{entry}/ack 终态后未清干净：busy={panel._busy} "
                f"active={panel._active_request_id!r} turn={lane.turn!r}")
            assistant.submit_turn = original_submit_turn

        # 停止收口后可以再发一轮普通消息。
        panel.set_input_text("恢复后重发")
        panel.send_message()
        assert lane.turn is not None and panel._busy, (
            f"{entry}/{phase}: 停止后再次发送没有启动：{panel.state_text()!r}")
    finally:
        assistant.prepare_release.set()
        if turn_holder.get("turn") is not None:
            turn_holder["turn"].submit_release.set()
        if lane.turn is not None:
            lane.turn.close()
            lane.turn = None
        f2._release(panel)


def _normal_send_pending_ack(tmp_path, configure=None):
    panel, lane, assistant, config, workspace = _setup(tmp_path)
    turn_holder = {}

    def observed_submit_turn(text, **kwargs):
        turn = f2._Turn(assistant, text, kwargs)
        turn.submit_release = threading.Event()
        turn.submit_release.clear()
        if configure is not None:
            configure(turn)
        assistant.turns.append(turn)
        turn_holder["turn"] = turn
        return turn

    assistant.submit_turn = observed_submit_turn
    return panel, lane, assistant, turn_holder


def test_cancel_failure_not_requested_and_disconnect_are_not_reported_stopped(
        tmp_path):
    for mode in ("error", "not-requested", "fault"):
        def configure(turn, mode=mode):
            if mode == "error":
                turn.cancel_error = ConnectionError("turn.cancel transport closed")
            elif mode == "not-requested":
                turn.cancel_result = SimpleNamespace(
                    cancel_requested=False, quiescent=False)

        panel, lane, assistant, turn_holder = _normal_send_pending_ack(
            tmp_path / mode, configure)
        try:
            def driver_action(turn):
                panel.stop_button.click()
                turn.submit_release.set()

            driver = _SubmitGateDriver(panel, turn_holder, driver_action)
            driver.start()
            panel.set_input_text("取消结果异常")
            panel.send_message()
            assert driver.state["error"] is None, driver.state["error"]
            turn = turn_holder["turn"]
            assert _pump_until(lambda: turn.cancel_calls > 0, 5)
            if mode == "fault":
                assert _pump_until(lambda: "正在停止" in panel.state_text(), 5)
                lane.on_fault(session_mod.TurnFault(
                    session_mod.FAULT_TRANSPORT, ConnectionError("lost")))
                f2._drain_qt()
                assert "已停止" not in panel.state_text()
                assert "连接中断" in panel.state_text(), panel.state_text()
                assert panel.state_label.property("state") == lane_mod.STATE_UNCONFIRMED
                assert not turn.closed
            else:
                assert _pump_until(lambda: "取消失败" in panel.state_text(), 5), (
                    f"{mode}: 取消失败没有如实显示：{panel.state_text()!r}")
                assert "已停止" not in panel.state_text(), panel.state_text()
                assert panel._busy and lane.turn is turn
                assert panel._active_request_id == turn.turn_id
                assert not turn.closed
        finally:
            if turn_holder.get("turn") is not None:
                turn_holder["turn"].submit_release.set()
                turn_holder["turn"].cancel_release.set()
            if lane.turn is not None:
                lane.turn.close()
                lane.turn = None
            f2._release(panel)


class _ReopenInstance:
    """`entry.open_panel` 用到的最小宿主面。"""

    def __init__(self, config, panel):
        self.config = config
        self.enable_chat = True
        self.assistant_panel = panel
        self.presented = []

    def _chat_window_usable(self, window):
        return window is not None and isValid(window)

    def _present_dialog(self, window, before_present=None, attempt=0):
        self.presented.append(window)
        window.show()
        window.raise_()


def test_close_during_history_prep_releases_dispatch_resources(
        tmp_path, monkeypatch):
    panel, lane, assistant, config, workspace = _setup(tmp_path)
    config.set("chat_memory_enabled", True)
    entered = threading.Event()
    release = threading.Event()
    original_call = assistant._client.call

    def gated_call(method, params, **kwargs):
        if method == "history.memorySources":
            entered.set()
            assert release.wait(10), "history memory gate was not released"
            return {"kind": "historyMemorySources", "sources": [],
                    "authority": {"available": True}}
        return original_call(method, params, **kwargs)

    assistant._client.call = gated_call
    lane._hop_instance()
    lane._background_hop()
    ticket_holder = {}
    normal_terminal_calls = []
    for name in ("_queue_after_turn", "_maybe_refresh_recovery",
                 "_start_pending_plan"):
        monkeypatch.setattr(
            panel, name,
            lambda *args, _name=name, **kwargs: normal_terminal_calls.append(_name))
    panel.show()
    new_panel = None
    new_lane = None
    try:
        def close_now():
            ticket_holder["ticket"] = lane._active_dispatch
            try:
                panel._close_confirmed = True
                panel.close()
            finally:
                release.set()

        driver_state, _timer = f2._when_event(
            panel, entered, close_now, parent=panel)
        panel.set_input_text("历史准备中关闭")
        panel.send_message()
        assert driver_state["error"] is None, driver_state["error"]
        f2._drain_qt()
        assert _pump_until(lambda: assistant.close_calls >= 1, 5), (
            "历史准备早退没有释放关闭中的 assistant")
        assert lane._closing_assistant is None
        assert lane._hop is None and lane._background_bridge is None
        assert ticket_holder["ticket"] is not None
        assert ticket_holder["ticket"].settled
        assert not lane.has_active_dispatch()
        # 原面板的 busy / active / owner / UI claim 必须一起清掉。
        assert _pump_until(
            lambda: not panel._busy and panel._active_request_id is None
            and panel._busy_owner is None, 5), (
            f"关闭早退后原面板仍占用：busy={panel._busy} "
            f"active={panel._active_request_id!r} owner={panel._busy_owner!r}")
        assert lane._ui_claim_turn_id == ""
        assert getattr(panel, "_harness_lane_closed", False)
        assert panel._harness_lane is None
        assert normal_terminal_calls == [], (
            f"关闭收尾触发了正常终态路径：{normal_terminal_calls!r}")

        # 已摘链的旧面板不得被正式入口复用；重开必须产生新的可用面板。
        config.set("chat_memory_enabled", False)
        instance = _ReopenInstance(config, panel)
        # 后半段专测旧 HarnessLane 与 AssistantPanel 重开契约，入口显式替换为旧面板。
        from pet.assistant import k32_ui
        from pet.assistant import panel as old_panel_mod
        monkeypatch.setattr(k32_ui, "K32RecoveredPanel", old_panel_mod.AssistantPanel)
        asst_entry.open_panel(instance)
        assert instance.assistant_panel is not panel, "正式入口复用了已摘链的旧面板"
        new_panel = instance.assistant_panel
        assert new_panel is not None and isValid(new_panel)
        assert _pump_until(lambda: not isValid(panel), 5), (
            "旧面板没有按延迟释放退出缓存/资源")

        # 重开后的新面板可发新轮，且不会重发旧稿。
        new_lane = lane_mod.lane_for(new_panel)
        if new_lane is None:
            new_lane = lane_mod.HarnessLane(new_panel)
            new_panel._harness_lane = new_lane
        fake2 = f2._Assistant(workspace)
        stream = []
        original_submit = fake2.submit_turn

        def recording_submit(text, **kwargs):
            stream.append(str(text))
            return original_submit(text, **kwargs)

        fake2.submit_turn = recording_submit
        new_lane._assistant = fake2
        new_lane.session_metas = lambda: []
        assert not new_panel._busy
        new_panel.set_input_text("重开后的新轮")
        new_panel.send_message()
        assert stream == ["重开后的新轮"], stream
        assert new_lane.turn is not None and new_panel._busy
        assert "历史准备中关闭" not in stream
    finally:
        release.set()
        if lane.turn is not None:
            lane.turn.close()
            lane.turn = None
        if new_lane is not None and new_lane.turn is not None:
            new_lane.turn.close()
            new_lane.turn = None
        if new_panel is not None:
            f2._release(new_panel)
        f2._release(panel)


def test_close_during_discard_written_turn_cancel_releases_resources(tmp_path):
    panel, lane, assistant, _config, _workspace = _setup(tmp_path)
    turn_holder = {}
    original = assistant.submit_turn

    def wrapped(text, **kwargs):
        turn = original(text, **kwargs)
        turn.submit_release = threading.Event()
        turn.submit_release.clear()
        turn.cancel_release = threading.Event()
        turn.cancel_release.clear()
        assistant.turns[-1] = turn
        turn_holder["turn"] = turn
        return turn

    assistant.submit_turn = wrapped
    lane._hop_instance()
    lane._background_hop()
    ticket_holder = {}
    panel.show()
    try:
        state = {"done": False, "error": None, "started": time.monotonic()}
        timer = QTimer(panel)
        timer.setInterval(5)

        def poll():
            if state["done"]:
                return
            turn = turn_holder.get("turn")
            if turn is not None and turn.submit_entered.is_set():
                state["done"] = True
                timer.stop()
                ticket_holder["ticket"] = lane._active_dispatch
                lane.clear_turn_context()
                turn.submit_release.set()
            elif (time.monotonic() - state["started"]) > 8.0:
                state["done"] = True
                state["error"] = TimeoutError("submit entry gate not reached")
                timer.stop()
                if turn is not None:
                    turn.submit_release.set()

        timer.timeout.connect(poll)
        timer.start()
        panel.set_input_text("切换上下文后丢弃已写回合")
        panel.send_message()
        assert state["error"] is None, state["error"]
        turn = turn_holder["turn"]
        assert _pump_until(lambda: turn.cancel_entered.is_set(), 5), (
            "上下文切换后没有发起丢弃回合的真实取消")
        panel._close_confirmed = True
        panel.close()
        f2._drain_qt()
        turn.cancel_release.set()
        assert _pump_until(lambda: turn.closed, 5), "取消失败/回执后回合没有收口"
        assert _pump_until(lambda: assistant.close_calls >= 1, 5), (
            "丢弃回合期间关闭没有释放 assistant")
        assert lane._closing_assistant is None
        assert lane._hop is None and lane._background_bridge is None
        assert ticket_holder["ticket"] is not None
        assert ticket_holder["ticket"].settled
        assert not lane.has_active_dispatch()
    finally:
        if turn_holder.get("turn") is not None:
            turn_holder["turn"].submit_release.set()
            turn_holder["turn"].cancel_release.set()
        if lane.turn is not None:
            lane.turn.close()
            lane.turn = None
        f2._release(panel)


def test_navigation_cancel_restores_sidebar_selection_and_allows_clicking_b_again(
        tmp_path, monkeypatch):
    panel, lane, assistant, _config, _workspace = _setup(tmp_path)
    from pet.assistant import message_recall

    local = panel.current_session_id()
    panel.session.custom_title = "本地 A"
    assert panel.store.save(panel.session)
    panel.store.flush()
    lane.session_metas = lambda: [harness_sessions.HarnessSessionMeta(
        session_id="session:B", title="线上 B", updated_at="2026-12-15T00:00:00Z")]
    panel.refresh_sessions()
    row_a = panel._row_of_session(local)
    row_b = panel._row_of_session("session:B")
    assert row_a >= 0 and row_b >= 0 and row_a != row_b
    entered = threading.Event()
    release = threading.Event()
    calls = {"n": 0}

    def slow_open(_assistant, session_id, **_kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            entered.set()
            assert release.wait(10), "open gate was not released"
        return TranscriptPage(
            events=(), turns=(), view=None, high_watermark=0,
            client=assistant._client, identity=assistant.identity(session_id),
            history_revision=(0, -1))

    monkeypatch.setattr(lane, "owns_session",
                        lambda session_id, on_failure=None, **_kw:
                        str(session_id) == "session:B")
    monkeypatch.setattr(harness_sessions, "open_transcript", slow_open)
    try:
        def edit_while_waiting():
            panel.input.insertPlainText("等待期间编辑")
            release.set()

        driver_state, _timer = f2._when_event(
            panel, entered, edit_while_waiting, parent=panel)
        panel.session_list.setCurrentRow(row_b)
        assert driver_state["error"] is None, driver_state["error"]
        assert panel.current_session_id() == local
        assert lane.harness_session_id() != session_mod.session_token("session:B")
        assert "等待期间编辑" in panel.input_text()
        assert panel.session_list.currentRow() == row_a, (
            f"导航取消后侧栏仍选中 B：row={panel.session_list.currentRow()} "
            f"expected A row={row_a}")
        # 行已复位，再点 B 能再次触发 currentRowChanged 并真正打开。
        panel.session_list.setCurrentRow(row_b)
        assert panel.current_session_id() == local
        assert lane.harness_session_id() == session_mod.session_token("session:B")
        assert panel.session_list.currentRow() == row_b
        assert calls["n"] == 2
    finally:
        release.set()
        if lane.turn is not None:
            lane.turn.close()
            lane.turn = None
        f2._release(panel)
