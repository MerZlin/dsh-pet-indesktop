# -*- coding: utf-8 -*-
"""DS UI 终审 F-01 / F-02 回归：审批/提问/取消/关窗不再在 GUI 线程同步等待。

全部走真实 Qt 面板与真实 HarnessLane；RPC 由进程内替身卡在 threading.Event 或直接
抛 HarnessTimeout，不启动真实 provider / pet-harness 子进程。
"""
from __future__ import annotations

import os
import threading
import time
from types import SimpleNamespace

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QEvent, QThread  # noqa: E402
from PySide6.QtWidgets import QApplication, QPushButton  # noqa: E402

from pet.assistant import harness_lane as lane_mod  # noqa: E402
from pet.assistant import harness_session as session_mod  # noqa: E402
from pet.assistant import panel as asst_panel  # noqa: E402
from pet.assistant import offthread  # noqa: E402
from pet.harness_client import HarnessTimeout  # noqa: E402
from pet.harness_client.client import HarnessClient, question_from_notification  # noqa: E402
from pet.harness_client.errors import RpcCode  # noqa: E402
from pet.harness_client import HarnessRpcError  # noqa: E402
from pet.config import Config  # noqa: E402
from pet.chat import question_card as question_mod  # noqa: E402
from tests.assistant_qt_support import wait_for_qt  # noqa: E402
from tests.test_assistant_panel import _FakeService, _pump_deferred  # noqa: E402

app = QApplication.instance() or QApplication([])

PROFILE = "profile:local"
BACKEND = "backend:local-harness"
SESSION = "session:ui-final-async"
BRANCH = "branch:main"
TURN = "turn:ui-final-async"
QUESTION = "question:ui-final-async-1"


def _on_gui() -> bool:
    return QThread.currentThread() == app.thread()


@pytest.fixture(autouse=True)
def _no_real_harness(monkeypatch, tmp_path):
    monkeypatch.setenv("PET_HARNESS_BIN", str(tmp_path / "no-pet-harness.exe"))


def _make_panel(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    config = Config(base=tmp_path / "config-root")
    config.set("assistant_harness_engine", session_mod.ENGINE_STDIO)
    config.set("assistant_harness_root", str(tmp_path / "harness-store"))
    config.set("chat_agent_write_root", str(workspace))
    config.set("chat_memory_enabled", False)
    assert config.save() is True
    panel = asst_panel.AssistantPanel(config, service=_FakeService())
    lane = lane_mod.HarnessLane(panel)
    panel._harness_lane = lane
    return panel, lane, config


def _release(panel) -> None:
    lane_mod.close_lane(panel)
    panel.deleteLater()
    _pump_deferred()


def _pump_until(predicate, budget=5.0) -> bool:
    return wait_for_qt(predicate, budget=budget)


class _Turn:
    def __init__(self, client=None, *, wire_turn: str = TURN) -> None:
        self.client = client
        self.harness_turn_id = wire_turn
        self.identity = session_mod.SessionIdentity(PROFILE, BACKEND, SESSION, BRANCH)
        self.turn_id = "product-" + wire_turn
        self.closed = False
        self.cancelled = 0

    def close(self) -> None:
        self.closed = True

    def pending_approvals(self):
        return ()

    def cancel(self, **_kwargs):
        self.cancelled += 1
        return None


def _question_params(**overrides):
    params = {
        "identity": {
            "profileId": PROFILE,
            "backendId": BACKEND,
            "sessionId": SESSION,
            "branchId": BRANCH,
            "turnId": TURN,
            "operationId": "operation:q",
            "requestId": "request:q",
        },
        "questionId": QUESTION,
        "questionRevision": 1,
        "question": "用哪种方式继续？",
        "options": ["继续", "停"],
        "defaultAnswer": "停",
        "operationId": "operation:q",
        "requestId": "request:q",
    }
    params.update(overrides)
    return params


class _SlowQuestionClient:
    failure = None

    def __init__(self, *, error=None, resolved=True, late=False) -> None:
        self.error = error
        self.resolved = resolved
        self.late = late
        self.calls: list = []
        self.entered = threading.Event()
        self.release = threading.Event()

    def respond_question(self, params):
        self.calls.append((dict(params), _on_gui(), threading.current_thread().name))
        self.entered.set()
        assert self.release.wait(5), "测试没有放行 question.respond"
        if self.error is not None:
            raise self.error
        return SimpleNamespace(
            question_id=params["questionId"],
            question_revision=params["questionRevision"],
            resolved=self.resolved,
            late=self.late,
            answered_at="2026-12-15T00:00:00Z",
        )


# ================================================================== F-01 提问
def test_f01_question_answer_off_gui_pending_no_double_send_and_receipt(tmp_path):
    panel, lane, _config = _make_panel(tmp_path)
    try:
        client = _SlowQuestionClient()
        lane.turn = _Turn(client)
        lane.on_question(question_from_notification(_question_params()))
        _pump_deferred()
        card = lane.pending_question()
        assert card is not None
        button = next(b for b in card.findChildren(QPushButton)
                      if b.objectName() == question_mod.OPTION_OBJECT and b.text() == "继续")

        started = time.perf_counter()
        button.click()
        elapsed = time.perf_counter() - started
        assert elapsed < 0.15, f"question.respond 在 GUI 线程同步阻塞了 {elapsed:.3f}s"
        assert client.entered.wait(2), "question.respond 没有进入 worker"
        assert client.calls and client.calls[0][1] is False, (
            f"question.respond 落在 GUI 线程：{client.calls!r}")
        assert card.is_pending and not card.can_answer, "卡片没有进入 pending"
        assert "正在发送答复" in card.hint_text(), card.hint_text()
        assert not button.isEnabled(), "pending 期间按钮必须锁住"

        # 重复点击不许重复发。
        card._answer("继续")
        button.click()
        app.processEvents()
        assert len(client.calls) == 1, client.calls

        client.release.set()
        assert _pump_until(lambda: card.status == question_mod.STATUS_ANSWERED), card.hint_text()
        assert card.answer_text() == "继续" and not card.is_pending
        assert len(client.calls) == 1
    finally:
        _release(panel)


def test_f01_question_input_answer_off_gui_and_clears_only_after_receipt(tmp_path):
    panel, lane, _config = _make_panel(tmp_path)
    try:
        client = _SlowQuestionClient()
        lane.turn = _Turn(client)
        lane.on_question(question_from_notification(_question_params()))
        _pump_deferred()
        card = lane.pending_question()
        assert card is not None
        panel.set_input_text("我的回答")
        started = time.perf_counter()
        panel.send_message()
        elapsed = time.perf_counter() - started
        assert elapsed < 0.15, f"输入框回答在 GUI 线程同步阻塞了 {elapsed:.3f}s"
        assert client.entered.wait(2)
        assert client.calls and client.calls[0][1] is False
        assert client.calls[0][0]["answer"] == "我的回答"
        assert panel.input_text() == "我的回答", "回执回来前不许清掉输入框"
        assert card.is_pending
        # pending 期间再按 Enter：不重复发、也不排进回合队列。
        panel.send_message()
        app.processEvents()
        assert len(client.calls) == 1 and panel.queue_count() == 0

        client.release.set()
        assert _pump_until(lambda: card.status == question_mod.STATUS_ANSWERED)
        assert panel.input_text() == "", "成功回执后才清掉输入框"
        assert card.answer_text() == "我的回答"
    finally:
        _release(panel)


def test_f01_question_late_timeout_and_failure_are_visible(tmp_path):
    panel, lane, _config = _make_panel(tmp_path)
    try:
        # late：按过期呈现，不写成已回答。
        late = _SlowQuestionClient(resolved=False, late=True)
        lane.turn = _Turn(late)
        lane.on_question(question_from_notification(_question_params()))
        _pump_deferred()
        card = lane.pending_question()
        card._answer("继续")
        assert late.entered.wait(2)
        late.release.set()
        assert _pump_until(lambda: card.status == question_mod.STATUS_EXPIRED)
        assert card.answer_text() == "" and not card.can_answer
        assert card.kicker_text() == question_mod.KICKER_CLOSED

        lane._drop_question_cards()
        # timeout：失败如实留在卡上，输入框回答保留原文。
        timeout = _SlowQuestionClient(error=HarnessTimeout("question.respond did not answer"))
        lane.turn = _Turn(timeout, wire_turn="turn:q2")
        params = _question_params(
            questionId="question:q2",
            identity={**_question_params()["identity"], "turnId": "turn:q2"},
        )
        lane.on_question(question_from_notification(params))
        _pump_deferred()
        card2 = lane.pending_question()
        panel.set_input_text("别丢")
        started = time.perf_counter()
        panel.send_message()
        elapsed = time.perf_counter() - started
        assert elapsed < 0.15, f"超时路径仍在 GUI 线程同步阻塞了 {elapsed:.3f}s"
        assert timeout.entered.wait(2)
        timeout.release.set()
        assert _pump_until(lambda: not card2.is_pending and card2.can_answer)
        assert "没发出去" in card2.hint_text() and "超时" in card2.hint_text(), (
            card2.hint_text())
        assert panel.input_text() == "别丢", "失败不得清空输入框"
        assert card2.status == ""
    finally:
        _release(panel)


def test_f01_question_receipts_are_attributed_to_each_question(tmp_path):
    panel, lane, _config = _make_panel(tmp_path)
    try:
        class _TwoClient(_SlowQuestionClient):
            def __init__(self):
                super().__init__()
                self.releases = {}
                self.entered_ids = {}

            def respond_question(self, params):
                qid = params.get("questionId")
                self.calls.append((dict(params), _on_gui(), threading.current_thread().name))
                self.entered_ids.setdefault(qid, threading.Event()).set()
                self.releases.setdefault(qid, threading.Event()).wait(5)
                return SimpleNamespace(
                    question_id=qid, question_revision=params["questionRevision"],
                    resolved=True, late=False, answered_at="2026-12-15T00:00:00Z")

        client = _TwoClient()
        lane.turn = _Turn(client)
        for qid, answer in (("question:a", "甲"), ("question:b", "乙")):
            params = _question_params(
                questionId=qid,
                identity={**_question_params()["identity"], "requestId": f"request:{qid}"},
                requestId=f"request:{qid}",
            )
            lane.on_question(question_from_notification(params))
        _pump_deferred()
        card_a = lane.question_surface().card("question:a")
        card_b = lane.question_surface().card("question:b")
        assert card_a is not None and card_b is not None
        card_a._answer("甲")
        card_b._answer("乙")
        assert client.entered_ids["question:a"].wait(2)
        assert client.entered_ids["question:b"].wait(2)
        # 先放行 B 再放行 A：每个回执仍只落自己的卡。
        client.releases["question:b"].set()
        assert _pump_until(lambda: card_b.status == question_mod.STATUS_ANSWERED)
        assert card_a.is_pending and card_a.status == ""
        client.releases["question:a"].set()
        assert _pump_until(lambda: card_a.status == question_mod.STATUS_ANSWERED)
        assert card_a.answer_text() == "甲" and card_b.answer_text() == "乙"
    finally:
        _release(panel)


# ================================================================== F-01 审批
class _SlowApprovalTurn:
    def __init__(self, *, error=None, result=None) -> None:
        self.error = error
        self.result = result
        self.calls: list = []
        self.entered = threading.Event()
        self.release = threading.Event()
        self.pending_approvals = lambda: ()

    def approve(self, request_id, decision):
        self.calls.append((request_id, decision, _on_gui(), threading.current_thread().name))
        self.entered.set()
        assert self.release.wait(5)
        if self.error is not None:
            raise self.error
        return self.result


def _mount_approval(lane, request_id="request:r1", summary="写入 a.txt"):
    request = SimpleNamespace(
        request_id=request_id, summary=summary, options=("allow", "deny"),
        raw={"toolName": "fs.write", "normalizedTarget": "a.txt", "summary": summary},
    )
    lane._sync_approval_card(SimpleNamespace(pending_approvals=(request,)))
    _pump_deferred()
    return lane._approval_card


def test_f01_approval_off_gui_pending_no_double_click_and_receipt(tmp_path):
    panel, lane, _config = _make_panel(tmp_path)
    try:
        turn = _SlowApprovalTurn()
        lane.turn = turn
        card = _mount_approval(lane)
        assert card is not None
        started = time.perf_counter()
        card.allow_button.click()
        elapsed = time.perf_counter() - started
        assert elapsed < 0.15, f"approval.respond 在 GUI 线程同步阻塞了 {elapsed:.3f}s"
        assert turn.entered.wait(2)
        assert turn.calls and turn.calls[0][2] is False, turn.calls
        assert card.is_pending() and not card.is_resolved()
        assert "正在提交" in card.hint_text(), card.hint_text()
        assert not card.allow_button.isEnabled() and not card.deny_button.isEnabled()
        card._clicked("deny")
        card.allow_button.click()
        app.processEvents()
        assert len(turn.calls) == 1, "pending 期间重复点击重复发了 approval.respond"
        turn.release.set()
        assert _pump_until(card.is_resolved), card.hint_text()
        assert "已允许" in card.hint_text() and "30 分钟" in card.hint_text()
        assert len(turn.calls) == 1
    finally:
        _release(panel)


@pytest.mark.parametrize("kind", ["expired", "timeout", "late"])
def test_f01_approval_receipts_distinguish_failure_late_and_expired(tmp_path, kind):
    panel, lane, _config = _make_panel(tmp_path)
    try:
        if kind == "expired":
            turn = _SlowApprovalTurn(error=HarnessRpcError(
                int(RpcCode.APPROVAL_EXPIRED), "approval_expired", "gone"))
        elif kind == "timeout":
            turn = _SlowApprovalTurn(error=HarnessTimeout("approval.respond did not answer"))
        else:
            turn = _SlowApprovalTurn(result=SimpleNamespace(
                resolved=False, late=True, turn_ended=False, audit_only=False))
        lane.turn = turn
        card = _mount_approval(lane)
        started = time.perf_counter()
        card.allow_button.click()
        elapsed = time.perf_counter() - started
        assert elapsed < 0.15, f"审批 {kind} 路径在 GUI 线程同步阻塞了 {elapsed:.3f}s"
        assert turn.entered.wait(2)
        assert card.is_pending() and not card.is_resolved()
        turn.release.set()
        assert _pump_until(card.is_resolved), card.hint_text()
        note = card.hint_text()
        assert "已允许" not in note, note
        if kind == "expired":
            assert "失效" in note
        elif kind == "timeout":
            assert "连接断了" in note or "未确认" in note
        else:
            assert "失效" in note
        assert "已允许" not in panel.state_text()
    finally:
        _release(panel)


def test_f01_stale_approval_receipt_does_not_touch_new_request_card(tmp_path):
    panel, lane, _config = _make_panel(tmp_path)
    try:
        old_turn = _SlowApprovalTurn()
        lane.turn = old_turn
        old_card = _mount_approval(lane, "request:old", "写入 old.txt")
        old_card.allow_button.click()
        assert old_turn.entered.wait(2)
        new_turn = _SlowApprovalTurn(result=SimpleNamespace(
            resolved=True, late=False, turn_ended=False, audit_only=False))
        lane.turn = new_turn
        new_card = _mount_approval(lane, "request:new", "写入 new.txt")
        assert new_card is not old_card and not new_card.is_resolved()
        old_turn.release.set()
        app.processEvents()
        time.sleep(0.05)
        app.processEvents()
        assert not new_card.is_resolved(), "旧审批的迟到回执落到了新审批卡上"
        assert new_turn.calls == []
        new_card.allow_button.click()
        assert new_turn.entered.wait(2)
        new_turn.release.set()
        assert _pump_until(new_card.is_resolved)
        assert "已允许" in new_card.hint_text()
    finally:
        _release(panel)


# ================================================================== F-02 停止
def test_f02_stop_cancel_off_gui_pending_visible_no_double_send(tmp_path):
    panel, lane, _config = _make_panel(tmp_path)
    try:
        class _SlowTurn(_Turn):
            def __init__(self):
                super().__init__(None)
                self.entered = threading.Event()
                self.release = threading.Event()

            def cancel(self, **_kwargs):
                self.cancelled += 1
                self.thread = threading.current_thread()
                self.on_gui = _on_gui()
                self.entered.set()
                assert self.release.wait(5)
                return SimpleNamespace(cancel_requested=True, quiescent=False)

        turn = _SlowTurn()
        lane.turn = turn
        started = time.perf_counter()
        assert lane.cancel() is True
        elapsed = time.perf_counter() - started
        assert elapsed < 0.15, f"turn.cancel 在 GUI 线程同步阻塞了 {elapsed:.3f}s"
        assert "正在停止" in panel.state_text(), panel.state_text()
        assert turn.entered.wait(2)
        assert turn.on_gui is False
        assert turn.cancelled == 1
        assert lane.cancel() is True
        app.processEvents()
        assert turn.cancelled == 1, "取消 pending 期间重复点击重复发了 turn.cancel"
        assert "正在停止" in panel.state_text()
        turn.release.set()
        assert _pump_until(lambda: lane._cancel_token is None)
        assert "正在停止" in panel.state_text() and "已停下" not in panel.state_text()
    finally:
        _release(panel)


def test_f02_stop_failure_is_visible_and_resets_harness_turn_cancelling(tmp_path):
    panel, lane, _config = _make_panel(tmp_path)
    try:
        class _FailingClient(HarnessClient):
            def __init__(self):
                super().__init__(None)
                self.entered = threading.Event()
                self.release = threading.Event()
                self.calls: list = []

            def cancel(self, identity, **kwargs):
                self.calls.append((identity, kwargs, _on_gui(), threading.current_thread().name))
                self.entered.set()
                assert self.release.wait(5)
                raise HarnessTimeout("turn.cancel did not answer")

        client = _FailingClient()
        identity = session_mod.SessionIdentity(PROFILE, BACKEND, SESSION, BRANCH)
        turn = lane.turn = session_mod.HarnessTurn(client, identity)
        turn.harness_turn_id = TURN
        started = time.perf_counter()
        assert lane.cancel() is True
        elapsed = time.perf_counter() - started
        assert elapsed < 0.15, f"取消失败路径在 GUI 线程同步阻塞了 {elapsed:.3f}s"
        assert client.entered.wait(2)
        assert client.calls and client.calls[0][2] is False
        assert turn.cancelling is True
        client.release.set()
        assert _pump_until(lambda: "失败" in panel.state_text()), panel.state_text()
        assert turn.cancelling is False
        assert "取消失败" in panel.state_text()
    finally:
        _release(panel)


# ================================================================== F-02 关窗
@pytest.mark.parametrize("fail", ["none", "timeout", "disconnect"])
def test_f02_close_cancel_off_gui_defers_assistant_destroy_until_receipt(tmp_path, fail):
    panel, lane, _config = _make_panel(tmp_path)
    try:
        class _SlowTurn(_Turn):
            def __init__(self):
                super().__init__(None)
                self.entered = threading.Event()
                self.release = threading.Event()

            def cancel(self, **_kwargs):
                self.cancelled += 1
                self.on_gui = _on_gui()
                self.thread = threading.current_thread()
                self.entered.set()
                assert self.release.wait(5)
                if fail == "timeout":
                    raise HarnessTimeout("turn.cancel did not answer")
                if fail == "disconnect":
                    from pet.harness_client import HarnessTransportClosed
                    raise HarnessTransportClosed("transport closed")
                return SimpleNamespace(cancel_requested=True, quiescent=False)

        class _Assistant:
            def __init__(self):
                self.closed = 0

            def close(self):
                self.closed += 1

        turn = _SlowTurn()
        assistant = _Assistant()
        lane._assistant = assistant
        lane.turn = turn
        started = time.perf_counter()
        lane.close()
        elapsed = time.perf_counter() - started
        assert elapsed < 0.15, f"lane.close 在 GUI 线程同步阻塞了 {elapsed:.3f}s"
        assert turn.entered.wait(2)
        assert turn.on_gui is False and turn.cancelled == 1
        assert turn.closed is False, "取消回执回来前提前销毁了回合状态"
        assert assistant.closed == 0, "取消回执回来前提前关掉了 assistant 唯一状态"
        turn.release.set()
        assert _pump_until(lambda: assistant.closed == 1 and turn.closed)
        assert lane._hop is None, "关窗收口后跳板没有回收"
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_f02_question_disconnect_after_slow_send_is_off_gui(tmp_path):
    panel, lane, _config = _make_panel(tmp_path)
    try:
        from pet.harness_client import HarnessTransportClosed

        client = _SlowQuestionClient(error=HarnessTransportClosed("pipe closed"))
        lane.turn = _Turn(client)
        lane.on_question(question_from_notification(_question_params()))
        _pump_deferred()
        card = lane.pending_question()
        assert card is not None
        panel.set_input_text("断线前的回答")
        started = time.perf_counter()
        panel.send_message()
        elapsed = time.perf_counter() - started
        assert elapsed < 0.15, f"断连路径在 GUI 线程同步阻塞了 {elapsed:.3f}s"
        assert client.entered.wait(2)
        assert card.is_pending
        client.release.set()
        assert _pump_until(lambda: not card.is_pending and card.can_answer)
        assert "没发出去" in card.hint_text() and "重新连接" in card.hint_text(), card.hint_text()
        assert panel.input_text() == "断线前的回答", "断连不得清空输入框"
    finally:
        _release(panel)


def test_f02_close_with_real_harness_turn_defers_client_close_until_cancel_ack(tmp_path):
    panel, lane, _config = _make_panel(tmp_path)
    try:
        class _SlowClient(HarnessClient):
            def __init__(self):
                super().__init__(None)
                self.entered = threading.Event()
                self.release = threading.Event()
                self.calls: list = []

            def cancel(self, identity, **kwargs):
                self.calls.append((identity, kwargs, _on_gui(), threading.current_thread().name))
                self.entered.set()
                assert self.release.wait(5)
                return SimpleNamespace(cancel_requested=True, quiescent=False)

        class _Assistant:
            def __init__(self):
                self.closed = 0

            def close(self):
                self.closed += 1

        client = _SlowClient()
        identity = session_mod.SessionIdentity(PROFILE, BACKEND, SESSION, BRANCH)
        turn = lane.turn = session_mod.HarnessTurn(client, identity)
        turn.harness_turn_id = TURN
        assistant = _Assistant()
        lane._assistant = assistant
        started = time.perf_counter()
        lane.close()
        elapsed = time.perf_counter() - started
        assert elapsed < 0.15, f"HarnessTurn 关窗取消在 GUI 线程阻塞了 {elapsed:.3f}s"
        assert client.entered.wait(2) and client.calls[0][2] is False
        assert turn._closed is False, "取消回执回来前提前关闭了消费线程"
        assert turn.cancelling is True
        assert assistant.closed == 0, "取消回执回来前提前关掉了客户端"
        client.release.set()
        assert _pump_until(lambda: assistant.closed == 1 and turn._closed)
        assert lane._hop is None
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_f02_late_final_frame_after_close_still_reclaimed_while_cancel_pending(tmp_path):
    """关窗取消慢时：迟到终态仍处理，且跳板/端口在取消回执后回收。"""
    from dataclasses import replace
    import sys
    import traceback
    from pet import qt_delivery

    panel, lane, _config = _make_panel(tmp_path)
    errors: list[str] = []

    def hook(typ, val, tb):
        errors.append("".join(traceback.format_exception(typ, val, tb)))

    original_hook = sys.excepthook
    sys.excepthook = hook
    try:
        app.processEvents()
        for receiver in list(app.children()) + list(app.topLevelWidgets()):
            app.sendPostedEvents(receiver, QEvent.Type.DeferredDelete)
        baseline = (sum(isinstance(c, (lane_mod._Hop, lane_mod.background_mod.BackgroundBridge))
                        for c in app.children()), len(offthread._REACH))

        class _SlowEventClient(HarnessClient):
            def __init__(self):
                super().__init__(None)
                self.ack_entered = threading.Event()
                self.ack_release = threading.Event()
                self.calls = 0

            def cancel(self, identity, **kwargs):
                self.calls += 1
                self.ack_entered.set()
                assert self.ack_release.wait(5)
                return {"quiescent": False}

        frames = []
        terminal = lane.on_terminal

        def receive(view):
            frames.append(view.terminal_state)
            terminal(view)

        lane.on_terminal = receive
        hop = lane._hop_instance()
        client = _SlowEventClient()
        session_id = lane.harness_session_id()
        identity = session_mod.SessionIdentity(PROFILE, BACKEND, session_id, BRANCH)
        turn = lane.turn = session_mod.HarnessTurn(
            client, identity,
            submission=session_mod.Submission(identity, "submission:t", {"text": "x"}),
            on_terminal=qt_delivery.channel(hop, "finished"),
            on_fault=qt_delivery.channel(hop, "fault"),
        )
        turn.harness_turn_id = TURN
        view = replace(turn.view(), terminal_state="cancelled", terminal_turn_id=TURN)
        turn.view = lambda: view
        lane.close()
        assert client.ack_entered.wait(2), "关窗没有发出异步取消"
        # 取消还在飞时投递迟到末帧：必须仍被处理，但跳板不能提前销毁。
        hop.finished.emit(view)
        for _ in range(4):
            app.processEvents()
        assert frames == ["cancelled"], frames
        assert lane.last_view is view and lane.turn is None, "迟到末帧没有走完终态收口"
        assert errors == [], f"Qt 槽异常：\n{''.join(errors)}"
        assert lane._hop is not None
        client.ack_release.set()
        assert _pump_until(lambda: lane._hop is None), "取消回执后跳板没有回收"
        for _ in range(3):
            app.processEvents()
        for receiver in list(app.children()) + list(app.topLevelWidgets()):
            app.sendPostedEvents(receiver, QEvent.Type.DeferredDelete)
        app.processEvents()
        assert errors == [], f"Qt 槽异常：\n{''.join(errors)}"
        after = (sum(isinstance(c, (lane_mod._Hop, lane_mod.background_mod.BackgroundBridge))
                     for c in app.children()), len(offthread._REACH))
        assert after == baseline, (after, baseline)
    finally:
        sys.excepthook = original_hook
        _release(panel)


def test_f01_question_rpc_expired_is_shown_as_expired_not_disconnect(tmp_path):
    panel, lane, _config = _make_panel(tmp_path)
    try:
        client = _SlowQuestionClient(error=HarnessRpcError(
            int(RpcCode.APPROVAL_ALREADY_RESOLVED), "approval_already_resolved",
            "this question is no longer pending"))
        lane.turn = _Turn(client)
        lane.on_question(question_from_notification(_question_params()))
        _pump_deferred()
        card = lane.pending_question()
        assert card is not None
        card._answer("继续")
        assert client.entered.wait(2)
        client.release.set()
        assert _pump_until(lambda: card.status == question_mod.STATUS_EXPIRED), card.hint_text()
        assert not card.can_answer and card.answer_text() == ""
        assert "过期" in card.hint_text() or "结束" in card.hint_text(), card.hint_text()
        assert "连接断了" not in card.hint_text()
    finally:
        _release(panel)


def test_f02_panel_close_confirm_with_slow_cancel_does_not_block_gui(tmp_path):
    panel, lane, _config = _make_panel(tmp_path)
    try:
        panel.show()
        _pump_deferred()

        class _SlowTurn(_Turn):
            def __init__(self):
                super().__init__(None)
                self.entered = threading.Event()
                self.release = threading.Event()

            def cancel(self, **_kwargs):
                self.cancelled += 1
                self.on_gui = _on_gui()
                self.entered.set()
                assert self.release.wait(5)
                return SimpleNamespace(cancel_requested=True, quiescent=False)

        class _Assistant:
            def __init__(self):
                self.closed = 0

            def close(self):
                self.closed += 1

        turn = _SlowTurn()
        assistant = _Assistant()
        lane._assistant = assistant
        lane.turn = turn
        panel.close()
        assert panel.close_confirm.is_open(), "忙窗关闭应先摆出确认条"
        started = time.perf_counter()
        panel.close_confirm.confirm_button.click()
        elapsed = time.perf_counter() - started
        assert elapsed < 0.15, f"确认关闭在 GUI 线程同步等待 turn.cancel：{elapsed:.3f}s"
        assert turn.entered.wait(2), "确认关闭没有发出异步 turn.cancel"
        assert turn.on_gui is False
        assert assistant.closed == 0, "取消回执回来前提前关掉了唯一连接状态"
        turn.release.set()
        assert _pump_until(lambda: assistant.closed == 1), "取消回执后没有收口 assistant"
    finally:
        from shiboken6 import isValid
        if isValid(panel):
            try:
                lane_mod.close_lane(panel)
            except Exception:
                pass
            panel.deleteLater()
        _pump_deferred()
