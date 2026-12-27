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
from pet.assistant.side_question_ui import SideQuestionPanel, SideQuestionResult  # noqa: E402
from pet.assistant.side_question_wiring import (  # noqa: E402
    SideQuestionController,
    SideQuestionTarget,
)
from pet.harness_client import SideQuestionResult as WireSideQuestionResult  # noqa: E402
from tests.test_assistant_panel import _panel, _pump_deferred  # noqa: E402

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


def _result(**changes):
    values = dict(
        sideQuestionId="side:one",
        status="completed",
        question="这条命令会不会修改文件？",
        answer="不会。它只读取并汇总当前目录。",
        error="",
        usage={"inputTokens": 120, "outputTokens": 24},
        cache={"usedSnapshot": True, "sourceTurnId": "turn:source"},
    )
    values.update(changes)
    return SideQuestionResult(**values)


def test_result_is_read_only_and_keeps_question_answer_and_snapshot_attribution(tmp_path):
    panel, _service, _config = _panel(tmp_path)
    try:
        panel.resize(1440, 900)
        panel.show()
        panel.show_side_question_result(_result())
        _pump_deferred()
        view = panel.side_question_ui.panel
        assert view.isVisibleTo(panel)
        assert view.question_text() == "这条命令会不会修改文件？"
        assert view.answer_text() == "不会。它只读取并汇总当前目录。"
        assert view.reading.document().defaultFont().pixelSize() == theme.BODY_PX
        assert view.reading.document().find("这条命令").charFormat().font().pixelSize() == 14
        assert "旁路问答" in view.identity_label.text()
        assert "只读" in view.identity_label.text()
        assert "turn:source" in view.reading.toolTip()
        assert "turn:" not in view.attribution_label.text()
        assert panel.side_question_ui.placement() == "right"
        assert view.parentWidget() is panel.side_question_ui.right_host
        assert panel.composer.isVisibleTo(panel)
        assert panel.activity_dock.isVisibleTo(panel) or panel.activity_dock.isHidden()
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_rich_history_never_clips_text_at_the_wide_width(tmp_path):
    panel, _service, _config = _panel(tmp_path)
    try:
        panel.resize(1440, 900)
        panel.show()
        history = [
            {"question": "请读取并核对这份记录",
             "answer": "**核对结果** 与 `note.md` 的说明。\n\n"
                       + "这一段需要按实际宽度换行，不能把最后一行裁掉。" * 4,
             "status": "completed"},
            {"question": "刚才的标识还在吗？",
             "answer": "仍然一致。\n\n" + "继续只读检查，并保留完整回答。" * 5,
             "status": "completed"},
        ]
        panel.show_side_question_result(_wire_result(
            history=history,
            question=history[-1]["question"],
            answer=history[-1]["answer"],
        ))
        _pump_deferred()
        for size in ((1440, 900), (860, 580), (1440, 900)):
            panel.resize(*size)
            panel.side_question_ui.fit()
            _pump_deferred()
            view = panel.side_question_ui.panel
            rendered = view.reading.toPlainText()
            assert all(turn.question in rendered for turn in view.turn_views)
            expected_lines = [
                line for turn in view.turn_views
                for line in turn.answer.replace("**", "").replace("`", "").splitlines()
                if line.strip()
            ]
            assert all(line in rendered for line in expected_lines)
            assert view.reading.horizontalScrollBar().maximum() == 0
            scrollbar = view.reading.verticalScrollBar()
            scrollbar.setValue(scrollbar.maximum())
            assert scrollbar.value() == scrollbar.maximum()
            assert panel.rect().contains(panel.send_button.mapTo(
                panel, panel.send_button.rect().center()))
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_narrow_placement_is_above_the_composer_and_errors_are_not_fabricated(tmp_path):
    panel, _service, _config = _panel(tmp_path)
    try:
        panel.resize(860, 580)
        panel.show()
        panel.show_side_question_result(_result(
            status="failed", answer="", error="模型服务暂不可用"))
        _pump_deferred()
        view = panel.side_question_ui.panel
        assert panel.side_question_ui.placement() == "composer"
        assert view.answer_text() == ""
        assert view.error_text() == "模型服务暂不可用"
        assert view.mapTo(panel, QPoint()).y() < panel.composer.mapTo(panel, QPoint()).y()
        assert panel.activity_dock.parentWidget() is not view
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_long_answer_and_multiline_draft_scroll_independently(tmp_path):
    panel, _, _ = _panel(tmp_path)
    try:
        panel.resize(860, 580)
        panel.show()
        panel.show_side_question_result(_result(answer="核对完成。\n" * 100))
        panel.input.setPlainText("下一步\n" * 30)
        _pump_deferred()
        view = panel.side_question_ui.panel
        assert view.reading.verticalScrollBar().maximum() > 0
        assert panel.input.verticalScrollBar().maximum() > 0
        assert panel.size().toTuple() == (860, 580)
        assert panel.rect().contains(panel.send_button.mapTo(panel, panel.send_button.rect().bottomRight()))
        assert view.mapTo(panel, view.rect().bottomLeft()).y() < panel.composer.mapTo(panel, QPoint()).y()
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_pending_and_invalid_results_never_invent_an_answer():
    view = SideQuestionPanel()
    try:
        view.apply_result(_result(status="running", answer=""))
        assert view.answer_text() == ""
        assert not view.error_text()
        assert "等待旁路回答" in view.attribution_label.text()
        view.apply_result(_result(status="cancelling", answer=""))
        assert view.answer_text() == ""
        assert not view.error_text()
        assert "正在取消旁路回答" in view.attribution_label.text()
        assert view.cancel_button.isHidden()
        view.apply_result(_result(status="failed", answer="", error=""))
        assert "未回答" in view.attribution_label.text()
        assert "等待旁路回答" not in view.attribution_label.text()
        with pytest.raises(TypeError, match="旁路结果"):
            view.apply_result(object())
        assert view.answer_text() == ""
    finally:
        view.deleteLater()
        _pump_deferred()


def test_side_question_survives_wide_narrow_wide_reparenting(tmp_path):
    panel, _service, _config = _panel(tmp_path)
    try:
        panel.resize(1440, 900)
        panel.show()
        panel.show_side_question_result(_result())
        _pump_deferred()
        view = panel.side_question_ui.panel
        assert panel.side_question_ui.placement() == "right"
        panel.resize(860, 580)
        panel.side_question_ui.fit()
        _pump_deferred()
        assert panel.side_question_ui.placement() == "composer"
        assert view.isVisibleTo(panel)
        panel.resize(1440, 900)
        panel.side_question_ui.fit()
        _pump_deferred()
        assert panel.side_question_ui.placement() == "right"
        assert view.isVisibleTo(panel)
        assert view.parentWidget() is panel.side_question_ui.right_host
        assert view.answer_text() == "不会。它只读取并汇总当前目录。"
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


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


def test_panel_btw_uses_the_current_harness_assistant_and_shows_the_result(tmp_path):
    panel, service, _cfg = _panel(tmp_path)
    assistant = _FakeAssistant(result=_wire_result())
    _attach_lane(panel, assistant)
    try:
        panel.resize(1440, 900)
        panel.show()
        _pump_deferred()
        before_messages = [m.content for m in panel.session.messages]
        service_before = list(service.sent)
        panel.set_input_text("/btw 为什么旁路不打断主任务？")
        panel.send_message()
        _pump_deferred()
        view = panel.side_question_ui.panel
        assert _wait_until(lambda: view.result() is not None
                           and view.result().status == "completed")
        assert assistant.calls == [
            ("为什么旁路不打断主任务？", "session:abc", "branch:main", None)]
        assert view.question_text() == "为什么旁路不打断主任务？"
        assert view.answer_text() == "旁路使用独立只读上下文，不写主会话。"
        assert "turn:main-1" in view.reading.toolTip()
        assert "turn:" not in view.attribution_label.text()
        assert panel.side_question_ui.placement() == "right"
        assert panel.input_text() == "", "命令派发后输入区清空"
        assert service.sent == service_before, "旁路问答不许进主模型发送链"
        assert [m.content for m in panel.session.messages] == before_messages
        assert panel._busy is False
        assert panel.state_text() == "", "完成后不能继续显示正在询问"
    finally:
        panel._harness_lane = None
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_panel_btw_never_routes_through_the_unconnected_default_service(tmp_path, monkeypatch):
    called = []
    monkeypatch.setattr(command_center_mod.default_service, "ask",
                        lambda *a, **k: called.append("ask"))
    monkeypatch.setattr(command_center_mod.default_service, "command_handler",
                        lambda *a, **k: called.append("handler"))
    panel, _service, _cfg = _panel(tmp_path)
    try:
        assert panel.command_registry().handler("btw") is not command_center_mod.default_handler
        _attach_lane(panel, _FakeAssistant(result=_wire_result()))
        panel.set_input_text("/btw 问题")
        panel.send_message()
        _pump_deferred()
        view = panel.side_question_ui.panel
        assert _wait_until(lambda: view.result() is not None
                           and view.result().status == "completed")
        assert called == [], "产品 /btw 入口不得走未连接的 default_service"
    finally:
        panel._harness_lane = None
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_panel_btw_failure_stays_in_the_side_panel_and_leaves_the_main_task_alone(tmp_path):
    panel, service, _cfg = _panel(tmp_path)
    _attach_lane(panel, _FakeAssistant(error=RuntimeError("模型服务不可用")))
    try:
        panel.resize(860, 580)
        panel.show()
        _pump_deferred()
        before_messages = [m.content for m in panel.session.messages]
        panel.set_input_text("/btw 会失败吗")
        panel.send_message()
        _pump_deferred()
        view = panel.side_question_ui.panel
        assert _wait_until(lambda: view.result() is not None
                           and view.result().status == "failed")
        assert view.answer_text() == ""
        assert "模型服务不可用" in view.error_text()
        assert "模型服务不可用" not in panel.state_text()
        assert panel.state_text() == "", "失败后不能继续显示正在询问"
        assert panel.side_question_ui.placement() == "composer"
        assert service.sent == []
        assert [m.content for m in panel.session.messages] == before_messages
        assert panel._busy is False
    finally:
        panel._harness_lane = None
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_cancelling_a_pending_btw_only_updates_the_side_panel(tmp_path):
    started = threading.Event()
    gate = threading.Event()
    assistant = _FakeAssistant(
        result=lambda side_id: _wire_result(
            sideQuestionId=side_id, status="cancelled", answer="", error="cancelled"),
        gate=gate, started=started)
    panel, service, _cfg = _panel(tmp_path)
    _attach_lane(panel, assistant)
    try:
        panel.resize(1440, 900)
        panel.show()
        _pump_deferred()
        before_messages = [m.content for m in panel.session.messages]
        dock_hidden = panel.activity_dock.isHidden()
        panel.set_input_text("/btw 会卡住吗")
        panel.send_message()
        _pump_deferred()
        assert _wait_until(started.is_set)
        view = panel.side_question_ui.panel
        assert _wait_until(lambda: view.cancel_button.isVisibleTo(view))
        assert "等待旁路回答" in view.attribution_label.text()
        pending_id = view.result().sideQuestionId
        assert pending_id.startswith("side:")
        view.cancel_button.click()
        assert view.result().status == "cancelling"
        assert "正在取消旁路回答" in view.attribution_label.text()
        assert not view.cancel_button.isVisibleTo(view)
        assert assistant.cancel_finished.wait(5)
        assert assistant.cancel_calls == [
            (pending_id, "session:abc", "branch:main", None)], (
            "取消必须调用真实取消 RPC，而不是只在本地作废 OffThreadCall")
        assert assistant.cancel_threads[0] is not threading.main_thread(), (
            "取消 RPC 不许在 GUI 线程同步执行")
        assert _wait_thread_dead(assistant.cancel_threads[0])
        _flush_events()
        assert view.result().status == "cancelling", (
            "cancel_requested 只是请求已发出，不能直接冒充最终 cancelled")
        gate.set()
        assert _wait_until(lambda: view.result().status == "cancelled")
        assert view.result().sideQuestionId == pending_id
        assert view.answer_text() == ""
        assert "已取消" in view.attribution_label.text()
        assert not view.cancel_button.isVisibleTo(view)
        assert service.sent == []
        assert [m.content for m in panel.session.messages] == before_messages
        assert panel._busy is False
        assert panel.activity_dock.isHidden() == dock_hidden
    finally:
        gate.set()
        panel._harness_lane = None
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_a_cancelled_side_question_result_is_shown_honestly(tmp_path):
    panel, _service, _cfg = _panel(tmp_path)
    _attach_lane(panel, _FakeAssistant(result=_wire_result(
        status="cancelled", answer="", error="cancelled")))
    try:
        panel.set_input_text("/btw 会被取消吗")
        panel.send_message()
        _pump_deferred()
        view = panel.side_question_ui.panel
        assert _wait_until(lambda: view.result() is not None
                           and view.result().status == "cancelled")
        assert view.answer_text() == ""
        assert "已取消" in view.attribution_label.text()
        assert panel.state_text() == "", "取消后不能继续显示正在询问"
        assert not view.error_text(), "协议哨兵 cancelled 不当成红色错误句重复上屏"
        assert panel._busy is False
    finally:
        panel._harness_lane = None
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_cancel_rpc_failure_is_shown_and_late_result_is_discarded(tmp_path):
    started = threading.Event()
    gate = threading.Event()
    assistant = _FakeAssistant(
        result=_wire_result(status="completed", answer="迟到的回答"),
        gate=gate, started=started,
        cancel_error=RuntimeError("取消通道失败"))
    panel, service, _cfg = _panel(tmp_path)
    _attach_lane(panel, assistant)
    try:
        panel.resize(1440, 900)
        panel.show()
        _pump_deferred()
        panel.set_input_text("/btw 取消失败吗")
        panel.send_message()
        _pump_deferred()
        assert _wait_until(started.is_set)
        view = panel.side_question_ui.panel
        assert _wait_until(lambda: view.cancel_button.isVisibleTo(view))
        pending_id = view.result().sideQuestionId
        view.cancel_button.click()
        assert view.result().status == "cancelling"
        assert _wait_until(lambda: view.result().status == "failed")
        assert view.result().answer == ""
        assert view.answer_text() == ""
        assert "取消通道失败" in view.error_text()
        assert view.error_text() in view.reading.toPlainText()
        assert view.reading.isVisibleTo(view)
        assert not view.cancel_button.isVisibleTo(view)
        assert assistant.cancel_calls == [
            (pending_id, "session:abc", "branch:main", None)]
        assert assistant.cancel_threads[0] is not threading.main_thread()
        gate.set()
        assert assistant.ask_finished.wait(5)
        assert _wait_thread_dead(assistant.ask_threads[0])
        _flush_events()
        assert view.result().status == "failed", "迟到的完成结果必须被丢弃"
        assert "取消通道失败" in view.error_text()
        assert view.answer_text() == ""
        assert service.sent == []
    finally:
        gate.set()
        panel._harness_lane = None
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_cancel_already_finished_waits_for_the_real_completed_result(tmp_path):
    started = threading.Event()
    gate = threading.Event()
    assistant = _FakeAssistant(
        result=lambda side_id: _wire_result(
            sideQuestionId=side_id, status="completed", answer="其实已经完成"),
        gate=gate, started=started,
        cancel_result={
            "kind": "sideQuestionCancel",
            "sessionId": "session:abc",
            "sideQuestionId": "placeholder",
            "branchId": "branch:main",
            "status": "already_finished",
            "cancelRequested": False,
            "alreadyRequested": False,
            "finalStatus": "completed",
        })
    panel, _service, _cfg = _panel(tmp_path)
    _attach_lane(panel, assistant)
    try:
        panel.set_input_text("/btw 已经结束了吗")
        panel.send_message()
        _pump_deferred()
        assert _wait_until(started.is_set)
        view = panel.side_question_ui.panel
        assert _wait_until(lambda: view.cancel_button.isVisibleTo(view))
        view.cancel_button.click()
        assert view.result().status == "cancelling"
        assert assistant.cancel_finished.wait(5)
        assert _wait_thread_dead(assistant.cancel_threads[0])
        _flush_events()
        assert view.result().status == "cancelling", (
            "already_finished 不冒充失败或取消，仍等 ask 的真实终态")
        gate.set()
        assert _wait_until(lambda: view.result().status == "completed")
        assert view.result().answer == "其实已经完成"
        assert view.answer_text() == "其实已经完成"
        assert not view.error_text()
        assert view.result().status != "cancelled"
    finally:
        gate.set()
        panel._harness_lane = None
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_shutdown_calls_the_real_cancel_and_discards_late_result(tmp_path):
    started = threading.Event()
    gate = threading.Event()
    assistant = _FakeAssistant(
        result=_wire_result(status="completed", answer="关窗后的迟到回答"),
        gate=gate, started=started)
    panel, _service, _cfg = _panel(tmp_path)
    _attach_lane(panel, assistant)
    try:
        panel.set_input_text("/btw 关窗取消")
        panel.send_message()
        _pump_deferred()
        assert _wait_until(started.is_set)
        view = panel.side_question_ui.panel
        assert _wait_until(lambda: view.result() is not None
                           and view.result().status == "running")
        pending_id = view.result().sideQuestionId
        controller = panel._side_question
        controller.shutdown()
        assert controller.pending() is False
        assert _wait_until(lambda: assistant.cancel_calls == [
            (pending_id, "session:abc", "branch:main", None)]), (
            "关闭必须调用真实取消 RPC")
        assert assistant.cancel_threads[0] is not threading.main_thread()
        assert assistant.cancel_finished.wait(5)
        gate.set()
        assert assistant.ask_finished.wait(5)
        assert _wait_thread_dead(assistant.ask_threads[0])
        _flush_events()
        assert view.result().status != "completed", "关闭后迟到结果必须丢弃"
        assert view.answer_text() == ""
    finally:
        gate.set()
        panel._harness_lane = None
        panel.close()
        panel.deleteLater()
        _pump_deferred()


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


class _Probe:
    def __init__(self):
        self.results = []

    def __call__(self, result):
        self.results.append(SideQuestionResult.from_value(result))

    @property
    def last(self):
        return self.results[-1] if self.results else None


def _controller(monkeypatch, service):
    probe = _Probe()
    monkeypatch.setattr(command_center_mod, "service_for_assistant",
                        lambda *a, **k: service)
    target = SideQuestionTarget(
        assistant=object(), session_id="session:abc", branch_id="branch:main")
    controller = SideQuestionController(
        None, resolve_target=lambda: (target, ""), show_result=probe)
    return controller, probe


def _cleanup_controller(controller):
    controller.deleteLater()
    _pump_deferred()


def test_controller_cancel_rpc_does_not_block_gui_and_waits_for_real_final_state(monkeypatch):
    ask_step = _CallStep(
        result=lambda question, side_id: _fake_completed(
            question, side_id, status="cancelled", answer="", error="cancelled"),
        block=True)
    cancel_step = _CallStep(
        result=lambda side_id: _cancel_mapping(side_id, "cancel_requested"),
        block=True)
    service = _FakeService(ask_steps=[ask_step], cancel_steps=[cancel_step])
    controller, probe = _controller(monkeypatch, service)
    try:
        assert controller.ask("取消会生效吗") is True
        assert ask_step.entered.wait(5)
        pending_id = controller.current_side_question_id()
        assert probe.last.status == "running"
        assert controller.cancel() is True
        assert cancel_step.entered.wait(5), "cancel RPC 必须在后台线程启动"
        assert cancel_step.thread_ident != threading.get_ident()
        assert probe.last.status == "cancelling"
        assert not cancel_step.returned.is_set(), "取消 RPC 未返回时 GUI 仍须可继续"
        cancel_step.release.set()
        assert cancel_step.returned.wait(5)
        assert _wait_until(lambda: not controller._cancel_call.is_running())
        assert probe.last.status == "cancelling"
        ask_step.release.set()
        assert ask_step.returned.wait(5)
        assert _wait_until(lambda: probe.last.status == "cancelled")
        assert probe.last.sideQuestionId == pending_id
        assert probe.last.answer == ""
        assert probe.last.error == "cancelled"
        assert controller.pending() is False
        assert service.cancel_calls[0][0] == pending_id
        assert pending_id in service.marked
    finally:
        ask_step.release.set()
        cancel_step.release.set()
        _wait_thread_dead(ask_step.thread)
        _wait_thread_dead(cancel_step.thread)
        _cleanup_controller(controller)


def test_controller_repeated_ask_really_cancels_old_request_and_drops_late_result(monkeypatch):
    ask_old = _CallStep(
        result=lambda question, side_id: _fake_completed(question, side_id, answer="旧回答"),
        block=True)
    ask_new = _CallStep(
        result=lambda question, side_id: _fake_completed(question, side_id, answer="新回答"),
        block=True)
    cancel_old = _CallStep(
        result=lambda side_id: _cancel_mapping(side_id, "cancel_requested"),
        block=True)
    service = _FakeService(
        ask_steps=[ask_old, ask_new], cancel_steps=[cancel_old])
    controller, probe = _controller(monkeypatch, service)
    try:
        assert controller.ask("旧问题") is True
        assert ask_old.entered.wait(5)
        old_id = controller.current_side_question_id()
        assert controller.ask("新问题") is True
        assert cancel_old.entered.wait(5), "连续提问必须真实取消旧服务端请求"
        assert ask_new.entered.wait(5), "新问题必须发起自己的后台请求"
        assert cancel_old.thread_ident != threading.get_ident()
        assert service.cancel_calls[0][0] == old_id
        new_id = controller.current_side_question_id()
        assert new_id != old_id
        assert probe.last.status == "running"
        assert probe.last.question == "新问题"
        assert probe.last.sideQuestionId == new_id
        ask_old.release.set()
        assert ask_old.returned.wait(5)
        assert _wait_thread_dead(ask_old.thread)
        _flush_events()
        assert probe.last.status == "running", "旧请求的迟到结果必须丢弃"
        assert probe.last.question == "新问题"
        assert probe.last.answer == ""
        cancel_old.release.set()
        assert cancel_old.returned.wait(5)
        assert _wait_thread_dead(cancel_old.thread)
        _flush_events()
        assert probe.last.status == "running"
        assert probe.last.question == "新问题"
        ask_new.release.set()
        assert ask_new.returned.wait(5)
        assert _wait_until(lambda: probe.last.status == "completed")
        assert probe.last.sideQuestionId == new_id
        assert probe.last.answer == "新回答"
        assert controller.pending() is False
        assert [c[0] for c in service.ask_calls] == ["旧问题", "新问题"]
        assert len(service.cancel_calls) == 1
    finally:
        ask_old.release.set()
        ask_new.release.set()
        cancel_old.release.set()
        _wait_thread_dead(ask_old.thread)
        _wait_thread_dead(ask_new.thread)
        _wait_thread_dead(cancel_old.thread)
        _cleanup_controller(controller)


def test_controller_completion_wins_when_cancel_rpc_returns_cancel_requested(monkeypatch):
    ask_step = _CallStep(
        result=lambda question, side_id: _fake_completed(question, side_id, answer="完成回答"),
        block=True)
    cancel_step = _CallStep(
        result=lambda side_id: _cancel_mapping(side_id, "cancel_requested"),
        block=True)
    service = _FakeService(ask_steps=[ask_step], cancel_steps=[cancel_step])
    controller, probe = _controller(monkeypatch, service)
    try:
        assert controller.ask("会完成吗") is True
        assert ask_step.entered.wait(5)
        pending_id = controller.current_side_question_id()
        assert controller.cancel() is True
        assert cancel_step.entered.wait(5)
        assert probe.last.status == "cancelling"
        cancel_step.release.set()
        assert cancel_step.returned.wait(5)
        assert _wait_until(lambda: not controller._cancel_call.is_running())
        assert probe.last.status == "cancelling", "取消已被受理但最终状态尚未到达"
        ask_step.release.set()
        assert ask_step.returned.wait(5)
        assert _wait_until(lambda: probe.last.status == "completed")
        assert probe.last.sideQuestionId == pending_id
        assert probe.last.answer == "完成回答"
        assert controller.pending() is False
        assert [r.status for r in probe.results] == ["running", "cancelling", "completed"]
    finally:
        ask_step.release.set()
        cancel_step.release.set()
        _wait_thread_dead(ask_step.thread)
        _wait_thread_dead(cancel_step.thread)
        _cleanup_controller(controller)


def test_controller_late_cancel_result_cannot_overwrite_completed_result(monkeypatch):
    ask_step = _CallStep(
        result=lambda question, side_id: _fake_completed(question, side_id, answer="已完成"),
        block=True)
    cancel_step = _CallStep(
        result=lambda side_id: _cancel_mapping(side_id, "cancel_requested"),
        block=True)
    service = _FakeService(ask_steps=[ask_step], cancel_steps=[cancel_step])
    controller, probe = _controller(monkeypatch, service)
    try:
        assert controller.ask("谁先完成") is True
        assert ask_step.entered.wait(5)
        assert controller.cancel() is True
        assert cancel_step.entered.wait(5)
        assert probe.last.status == "cancelling"
        ask_step.release.set()
        assert ask_step.returned.wait(5)
        assert _wait_until(lambda: probe.last.status == "completed")
        assert probe.last.answer == "已完成"
        assert not controller._cancel_call.is_running()
        cancel_step.release.set()
        assert cancel_step.returned.wait(5)
        assert _wait_thread_dead(cancel_step.thread)
        _flush_events()
        assert probe.last.status == "completed", "迟到的取消回执不得覆盖真实完成结果"
        assert probe.last.answer == "已完成"
        assert controller.pending() is False
    finally:
        ask_step.release.set()
        cancel_step.release.set()
        _wait_thread_dead(ask_step.thread)
        _wait_thread_dead(cancel_step.thread)
        _cleanup_controller(controller)


def test_controller_cancel_not_found_is_shown_and_discards_late_result(monkeypatch):
    ask_step = _CallStep(
        result=lambda question, side_id: _fake_completed(
            question, side_id, answer="迟到的回答"),
        block=True)
    cancel_step = _CallStep(
        result=lambda side_id: _cancel_mapping(side_id, "not_found"),
        block=False)
    service = _FakeService(ask_steps=[ask_step], cancel_steps=[cancel_step])
    controller, probe = _controller(monkeypatch, service)
    try:
        assert controller.ask("找不到吗") is True
        assert ask_step.entered.wait(5)
        pending_id = controller.current_side_question_id()
        assert controller.cancel() is True
        assert _wait_until(lambda: probe.last.status == "failed")
        assert "没有找到" in probe.last.error
        assert probe.last.sideQuestionId == pending_id
        assert controller.pending() is False
        ask_step.release.set()
        assert ask_step.returned.wait(5)
        assert _wait_thread_dead(ask_step.thread)
        _flush_events()
        assert probe.last.status == "failed"
        assert probe.last.answer == ""
        assert "没有找到" in probe.last.error
    finally:
        ask_step.release.set()
        cancel_step.release.set()
        _wait_thread_dead(ask_step.thread)
        _wait_thread_dead(cancel_step.thread)
        _cleanup_controller(controller)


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


def test_controller_pre_cancel_not_found_waits_for_real_cancelled_result():
    client = _PreCancelClient()
    probe = _Probe()
    target = SideQuestionTarget(
        assistant=client, session_id="session:abc", branch_id="branch:main"
    )
    controller = SideQuestionController(
        None, resolve_target=lambda: (target, ""), show_result=probe
    )
    try:
        assert controller.ask("预取消") is True
        assert client.ask_entered.wait(5)
        pending_id = controller.current_side_question_id()
        assert controller.cancel() is True
        assert _wait_until(lambda: len(client.cancel_calls) == 1)
        _flush_events()
        assert probe.last.status == "cancelling", (
            "not_found after a local mark must wait for the ask's authoritative cancelled"
        )
        client.ask_release.set()
        assert _wait_until(lambda: probe.last.status == "cancelled")
        assert probe.last.sideQuestionId == pending_id
        assert probe.last.error == "cancelled"
        assert controller.pending() is False
    finally:
        client.ask_release.set()
        _cleanup_controller(controller)


def test_controller_shutdown_does_not_block_gui_and_discards_late_result(monkeypatch):
    ask_step = _CallStep(
        result=lambda question, side_id: _fake_completed(
            question, side_id, answer="关窗后的迟到回答"),
        block=True)
    cancel_step = _CallStep(
        result=lambda side_id: _cancel_mapping(side_id, "cancel_requested"),
        block=True)
    service = _FakeService(ask_steps=[ask_step], cancel_steps=[cancel_step])
    controller, probe = _controller(monkeypatch, service)
    try:
        assert controller.ask("关窗") is True
        assert ask_step.entered.wait(5)
        pending_id = controller.current_side_question_id()
        assert probe.last.status == "running"
        controller.shutdown()
        assert controller.pending() is False
        assert cancel_step.entered.wait(5), "关窗取消 RPC 必须启动在后台线程"
        assert cancel_step.thread_ident != threading.get_ident()
        assert service.cancel_calls[0][0] == pending_id
        assert not cancel_step.returned.is_set(), "取消 RPC 未返回时关窗不得阻塞"
        ask_step.release.set()
        assert ask_step.returned.wait(5)
        assert _wait_thread_dead(ask_step.thread)
        _flush_events()
        assert probe.last.status != "completed", "关窗后迟到结果必须丢弃"
        assert probe.last.answer == ""
        cancel_step.release.set()
        assert cancel_step.returned.wait(5)
        assert _wait_thread_dead(cancel_step.thread)
        _flush_events()
        assert probe.last.status != "completed"
        assert len(service.cancel_calls) == 1
    finally:
        ask_step.release.set()
        cancel_step.release.set()
        _wait_thread_dead(ask_step.thread)
        _wait_thread_dead(cancel_step.thread)
        _cleanup_controller(controller)


def test_controller_repeated_ask_during_cancel_does_not_send_a_duplicate_cancel(monkeypatch):
    ask_old = _CallStep(
        result=lambda question, side_id: _fake_completed(question, side_id, answer="旧回答"),
        block=True)
    ask_new = _CallStep(
        result=lambda question, side_id: _fake_completed(question, side_id, answer="新回答"),
        block=True)
    cancel_old = _CallStep(
        result=lambda side_id: _cancel_mapping(side_id, "cancel_requested"),
        block=True)
    service = _FakeService(ask_steps=[ask_old, ask_new], cancel_steps=[cancel_old])
    controller, probe = _controller(monkeypatch, service)
    try:
        assert controller.ask("旧问题") is True
        assert ask_old.entered.wait(5)
        old_id = controller.current_side_question_id()
        assert controller.cancel() is True
        assert cancel_old.entered.wait(5)
        assert probe.last.status == "cancelling"
        assert controller.ask("新问题") is True
        assert ask_new.entered.wait(5)
        assert len(service.cancel_calls) == 1, "取消已在途中时不得重复发送"
        assert service.cancel_calls[0][0] == old_id
        new_id = controller.current_side_question_id()
        assert new_id != old_id
        assert probe.last.status == "running"
        assert probe.last.question == "新问题"
        cancel_old.release.set()
        ask_old.release.set()
        assert cancel_old.returned.wait(5)
        assert ask_old.returned.wait(5)
        ask_new.release.set()
        assert ask_new.returned.wait(5)
        assert _wait_until(lambda: probe.last.status == "completed")
        assert probe.last.sideQuestionId == new_id
        assert probe.last.answer == "新回答"
        assert controller.pending() is False
    finally:
        ask_old.release.set()
        ask_new.release.set()
        cancel_old.release.set()
        _wait_thread_dead(ask_old.thread)
        _wait_thread_dead(ask_new.thread)
        _wait_thread_dead(cancel_old.thread)
        _cleanup_controller(controller)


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
