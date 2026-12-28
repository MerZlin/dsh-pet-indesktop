# -*- coding: utf-8 -*-
"""非模态旁路问答：只读归属、真实结果与响应式挂载。"""

from __future__ import annotations

import os
import threading
from collections import deque

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402

pytest.importorskip("PySide6")

from PySide6.QtCore import QEventLoop, QPoint, QTimer  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from pet.assistant import command_center as command_center_mod  # noqa: E402
from pet.assistant import theme  # noqa: E402
from pet.assistant.side_question_wiring import (  # noqa: E402
    SideQuestionController,
    SideQuestionTarget,
)
from pet.harness_client import SideQuestionResult as WireSideQuestionResult  # noqa: E402
from tests.test_assistant_panel import _pump_deferred  # noqa: E402

app = QApplication.instance() or QApplication([])


def _wait_until(predicate, budget: float = 5.0) -> bool:
    """用 Qt 事件循环等待条件成立（不靠固定 sleep 猜时序）。"""
    if predicate():
        return True
    loop = QEventLoop()
    checker = QTimer()
    checker.setInterval(1)

    def _check() -> None:
        if predicate():
            loop.quit()

    checker.timeout.connect(_check)
    guard = QTimer()
    guard.setSingleShot(True)
    guard.timeout.connect(loop.quit)
    checker.start()
    guard.start(max(1, int(budget * 1000)))
    _check()
    if not predicate():
        loop.exec()
    checker.stop()
    guard.stop()
    return bool(predicate())


def _flush_events() -> None:
    for _ in range(2):
        app.processEvents()


def _wait_thread_dead(thread, budget: float = 5.0) -> bool:
    return _wait_until(lambda: thread is None or not thread.is_alive(), budget)


# ------------------------------------------------ /btw 真接线（当前 Harness 连接）
def _wire_result(**changes):
    value = {
        "kind": "sideQuestion",
        "sideQuestionId": "side:ui-1",
        "status": "completed",
        "question": "为什么旁路不打断主任务？",
        "answer": "旁路使用独立只读上下文，不写主会话。",
        "usage": {"inputTokens": 120, "outputTokens": 24},
        "cache": {"usedSnapshot": True, "sourceTurnId": "turn:main-1"},
    }
    value.update(changes)
    return WireSideQuestionResult.from_wire(value)


class _FakeAssistant:
    def __init__(self, result=None, error=None, *, gate=None, started=None,
                 cancel_result=None, cancel_error=None):
        self.result = result
        self.error = error
        self.gate = gate
        self.started = started
        self.cancel_result = cancel_result
        self.cancel_error = cancel_error
        self.calls = []
        self.asked_ids = []
        self.cancel_calls = []
        self.ask_threads = []
        self.cancel_threads = []
        self.ask_finished = threading.Event()
        self.cancel_finished = threading.Event()

    def ask_side_question(
        self, question, *, session_id="", branch_id="", side_question_id="", resume=False,
        timeout=None
    ):
        self.calls.append((question, session_id, branch_id, timeout))
        self.asked_ids.append(side_question_id)
        self.ask_threads.append(threading.current_thread())
        if self.started is not None:
            self.started.set()
        try:
            if self.gate is not None:
                assert self.gate.wait(15)
            if self.error is not None:
                raise self.error
            if callable(self.result):
                return self.result(side_question_id)
            return self.result
        finally:
            self.ask_finished.set()

    def cancel_side_question(
        self, side_question_id, *, session_id="", branch_id="", timeout=None
    ):
        self.cancel_calls.append((side_question_id, session_id, branch_id, timeout))
        self.cancel_threads.append(threading.current_thread())
        try:
            if self.cancel_error is not None:
                raise self.cancel_error
            if self.cancel_result is not None:
                return self.cancel_result
            return {
                "kind": "sideQuestionCancel",
                "sessionId": session_id,
                "sideQuestionId": side_question_id,
                "branchId": branch_id or None,
                "status": "cancel_requested",
                "cancelRequested": True,
                "alreadyRequested": False,
            }
        finally:
            self.cancel_finished.set()


class _FakeLane:
    def __init__(self, assistant, *, session_id="session:abc", branch_id="branch:main"):
        self._assistant = assistant
        self._session_id = session_id
        self._branch_id = branch_id

    def assistant(self):
        return self._assistant

    def composer_owner(self):
        from pet.assistant.turn_queue import ComposerOwner

        return ComposerOwner(self._session_id, self._branch_id)

    def plan_items(self):
        return ()

    def close(self):
        pass


def _attach_lane(panel, assistant, **kwargs):
    panel.config.set("assistant_harness_engine", "pipe")
    lane = _FakeLane(assistant, **kwargs)
    panel._harness_lane = lane
    return lane


# ------------------------------------------------ 控制器生命周期（可控 fake service）


class _CallStep:
    def __init__(self, result=None, error=None, *, block=True):
        self.result = result
        self.error = error
        self.entered = threading.Event()
        self.release = threading.Event()
        if not block:
            self.release.set()
        self.returned = threading.Event()
        self.thread = None
        self.thread_ident = None
        self.side_question_id = ""
        self.question = ""


def _fake_completed(question, side_question_id, *, answer="回答", **changes):
    value = {
        "kind": "sideQuestion",
        "sideQuestionId": side_question_id or "side:fake",
        "status": "completed",
        "question": question,
        "answer": answer,
        "usage": {"inputTokens": 12, "outputTokens": 3},
        "cache": {"usedSnapshot": False},
    }
    value.update(changes)
    return WireSideQuestionResult.from_wire(value)


def _cancel_mapping(side_question_id, status, final_status=""):
    value = {
        "kind": "sideQuestionCancel",
        "sessionId": "session:abc",
        "sideQuestionId": side_question_id,
        "branchId": "branch:main",
        "status": status,
        "cancelRequested": status == "cancel_requested",
        "alreadyRequested": False,
    }
    if final_status:
        value["finalStatus"] = final_status
    return value


class _FakeService:
    """可控的 SideQuestionService 替身：所有 RPC 必须落在后台线程且按事件放行。"""

    def __init__(self, *, ask_steps=(), cancel_steps=()):
        self.gui_thread_ident = threading.get_ident()
        self._ask_steps = deque(ask_steps)
        self._cancel_steps = deque(cancel_steps)
        self._lock = threading.Lock()
        self.ask_calls = []
        self.cancel_calls = []
        self.marked = []

    def mark_cancelled(self, side_question_id):
        with self._lock:
            self.marked.append(side_question_id)

    def ask(self, question, *, timeout=None, side_question_id="", resume=False):
        with self._lock:
            step = self._ask_steps.popleft() if self._ask_steps else _CallStep(block=False)
            self.ask_calls.append((question, side_question_id, step))
        step.question = question
        step.side_question_id = side_question_id
        step.thread = threading.current_thread()
        step.thread_ident = threading.get_ident()
        step.entered.set()
        try:
            if step.thread_ident == self.gui_thread_ident:
                raise AssertionError("ask 在 GUI 线程同步执行，阻塞界面")
            assert step.release.wait(10), "测试没有释放 ask 步骤"
            if step.error is not None:
                raise step.error
            if callable(step.result):
                return step.result(question, side_question_id)
            if step.result is not None:
                return step.result
            return _fake_completed(question, side_question_id, answer=f"回答：{question}")
        finally:
            step.returned.set()

    def cancel(self, side_question_id, *, timeout=None):
        with self._lock:
            step = self._cancel_steps.popleft() if self._cancel_steps else _CallStep(block=False)
            self.cancel_calls.append((side_question_id, step))
        step.side_question_id = side_question_id
        step.thread = threading.current_thread()
        step.thread_ident = threading.get_ident()
        step.entered.set()
        try:
            if step.thread_ident == self.gui_thread_ident:
                raise AssertionError("cancel 在 GUI 线程同步执行，阻塞界面")
            assert step.release.wait(10), "测试没有释放 cancel 步骤"
            if step.error is not None:
                raise step.error
            if callable(step.result):
                return step.result(side_question_id)
            if step.result is not None:
                return step.result
            return _cancel_mapping(side_question_id, "cancel_requested")
        finally:
            step.returned.set()


def _cleanup_controller(controller):
    controller.deleteLater()
    _pump_deferred()


class _PreCancelClient:
    """Real transport surface: ask blocks until released, cancel arrives before ask."""

    def __init__(self):
        self.ask_entered = threading.Event()
        self.ask_release = threading.Event()
        self.ask_calls = []
        self.cancel_calls = []

    def side_question(
        self, session_id, question, *, branch_id=None, side_question_id=None, timeout=None
    ):
        self.ask_calls.append((session_id, question, branch_id, side_question_id, timeout))
        self.ask_entered.set()
        assert self.ask_release.wait(10), "test did not release ask"
        return {
            "kind": "sideQuestion",
            "sideQuestionId": side_question_id,
            "status": "cancelled",
            "question": question,
            "error": "cancelled",
            "cache": {"usedSnapshot": False},
        }

    def side_question_cancel(
        self, session_id, side_question_id, *, branch_id=None, timeout=None
    ):
        self.cancel_calls.append((session_id, side_question_id, branch_id, timeout))
        return _cancel_mapping(side_question_id, "not_found")


# ---------------------------------------------------------------- K32 旁路内联追问（P2-7 覆盖补齐）
def test_k32_follow_row_responsive_busy_and_esc_keeps_draft():
    from types import SimpleNamespace
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QLineEdit, QVBoxLayout, QWidget
    from pet.assistant.k32_ui.side_question import SideQuestionPanel as K32SidePanel, SideQuestionResult as K32Result

    host = QWidget()
    host.composer = SimpleNamespace(edit=QLineEdit(host))
    host.composer.edit.setObjectName("mainComposerEditForTest")
    lay = QVBoxLayout(host)
    lay.addWidget(host.composer.edit)
    panel = K32SidePanel()
    lay.addWidget(panel)
    host.resize(1300, 720)
    host.show()
    app.processEvents()

    panel.set_compact_layout(False)
    panel.apply_result(K32Result(sideQuestionId="s1", status="completed", question="第一问", answer="答一"), reveal=True)
    app.processEvents()
    assert panel.follow_row.isVisibleTo(host), "宽屏右栏应显示内联追问行"

    panel.set_compact_layout(True)
    app.processEvents()
    assert not panel.follow_row.isVisibleTo(host), "窄屏 compact 应隐藏内联追问行复用主输入"
    panel.set_compact_layout(False)
    app.processEvents()
    assert panel.follow_row.isVisibleTo(host)

    # pending 期间即使有文本也禁发
    panel.apply_result(K32Result(sideQuestionId="s2", status="running", question="第二问"), reveal=True)
    panel.follow_edit.setText("在途追问")
    app.processEvents()
    assert panel.follow_send_btn.isEnabled() is False, "pending 期间追问发送按钮未禁用"
    emitted = []
    panel.ask_requested.connect(emitted.append)
    panel._emit_follow()
    assert emitted == []

    # 答完恢复可发并发出非空文本，空文本不发
    panel.apply_result(K32Result(sideQuestionId="s2", status="completed", question="第二问", answer="答二"), reveal=True)
    app.processEvents()
    assert panel.follow_send_btn.isEnabled() is True
    panel._emit_follow()
    assert emitted == ["在途追问"]
    panel.follow_edit.setText("   ")
    assert panel.follow_send_btn.isEnabled() is False

    # Esc 只把焦点还给主输入框，保留草稿、旁路不收起
    panel.follow_edit.setFocus(Qt.FocusReason.OtherFocusReason)
    panel.follow_edit.setText("尚未发出的旁路草稿")
    QTest.keyClick(panel.follow_edit, Qt.Key.Key_Escape, Qt.KeyboardModifier.NoModifier)
    app.processEvents()
    assert host.composer.edit.hasFocus() is True, QApplication.focusWidget()
    assert panel.follow_edit.text() == "尚未发出的旁路草稿"
    assert panel.isVisibleTo(host) is True
    host.close()
    host.deleteLater()
    app.processEvents()
