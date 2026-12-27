# -*- coding: utf-8 -*-
"""持续只读旁路：阅读锚点、条件跟随、多轮边界、原生滚动与可逆收起回归。"""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402

pytest.importorskip("PySide6")

from PySide6.QtCore import QPoint, QPointF, Qt  # noqa: E402
from PySide6.QtGui import QTextCursor, QWheelEvent  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QApplication, QPushButton  # noqa: E402

from pet.assistant import command_center as command_center_mod  # noqa: E402
from pet.assistant.decision_dock import MIN_MESSAGE_AREA  # noqa: E402
from pet.assistant.side_question_ui import SideQuestionPanel, SideQuestionResult  # noqa: E402
from tests.test_assistant_panel import _panel, _pump_deferred  # noqa: E402
from tests.test_assistant_side_question_ui import (  # noqa: E402
    _FakeAssistant,
    _attach_lane,
    _pump_deferred as _side_pump,
    _wait_until,
    _wire_result,
)

app = QApplication.instance() or QApplication([])


def _history(count: int, *, prefix: str = "第", answer_scale: int = 4) -> list[dict]:
    rows = []
    for i in range(1, count + 1):
        rows.append({
            "question": f"{prefix}{i}轮问题：只读核对 note.md 的标识，不要修改文件",
            "answer": (
                f"TURN{i}_MARK 这是第 {i} 轮回答。"
                + "只读检查已经核对，内容保持原样、没有写入任何文件。" * answer_scale
            ),
            "status": "completed",
        })
    return rows


def _result_for(rows: list[dict], *, question: str | None = None,
                answer: str | None = None, status: str = "completed") -> SideQuestionResult:
    last = rows[-1] if rows else {}
    return SideQuestionResult(
        sideQuestionId="side:reading",
        status=status,
        question=last.get("question", "") if question is None else question,
        answer=last.get("answer", "") if answer is None else answer,
        history=list(rows),
        sideSessionId="session:side-reading",
        sideBranchId="branch:side-reading",
    )


def _block_top_doc(view, position: int) -> float:
    doc = view.reading.document()
    block = doc.findBlock(max(0, int(position)))
    return doc.documentLayout().blockBoundingRect(block).top()


def _cursor_at_marker(view, marker: str) -> int:
    found = view.reading.document().find(marker)
    assert not found.isNull(), f"找不到锚点标记：{marker}"
    return found.position()


def _scroll_marker_to_rel_y(view, marker: str, rel_y: float) -> float:
    pos = _cursor_at_marker(view, marker)
    sb = view.reading.verticalScrollBar()
    sb.setValue(max(0, int(_block_top_doc(view, pos) - rel_y)))
    for _ in range(3):
        app.processEvents()
    return _block_top_doc(view, pos) - sb.value()


def _rel_y_of_position(view, pos: int) -> float:
    return _block_top_doc(view, pos) - view.reading.verticalScrollBar().value()


def _last_text_rect(view):
    doc = view.reading.document()
    pos = max(0, doc.characterCount() - 2)
    cur = QTextCursor(doc)
    cur.setPosition(pos)
    return view.reading.cursorRect(cur)


def _wheel(vertical_delta: int) -> QWheelEvent:
    return QWheelEvent(
        QPointF(20, 40), QPointF(20, 40), QPoint(0, 0), QPoint(0, vertical_delta),
        Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier,
        Qt.ScrollPhase.NoScrollPhase, False,
    )


def test_wide_narrow_wide_keeps_logical_reading_anchor_without_new_result(tmp_path):
    panel, _s, _c = _panel(tmp_path)
    try:
        panel.resize(1440, 900)
        panel.show()
        panel.show_side_question_result(_result_for(_history(9, answer_scale=5)))
        _pump_deferred()
        view = panel.side_question_ui.panel
        sb = view.reading.verticalScrollBar()
        assert sb.maximum() > 200, f"宽栏夹具应产生内部滚动，实际 max={sb.maximum()}"
        pos = _cursor_at_marker(view, "TURN3_MARK")
        rel_before = _scroll_marker_to_rel_y(view, "TURN3_MARK", 60)
        panel.resize(860, 580)
        _pump_deferred()
        assert view.reading.verticalScrollBar().value() not in (0, sb.maximum()) or sb.maximum() < 100
        assert abs(_rel_y_of_position(view, pos) - rel_before) <= 40, (
            f"宽转窄丢失阅读锚点：rel_y {_rel_y_of_position(view, pos):.1f} != {rel_before:.1f}"
        )
        panel.resize(1440, 900)
        _pump_deferred()
        assert abs(_rel_y_of_position(view, pos) - rel_before) <= 40
        assert panel.side_question_ui.placement() == "right"
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_replaying_same_result_keeps_document_object_scroll_and_selection(tmp_path):
    panel, _s, _c = _panel(tmp_path)
    try:
        panel.resize(1440, 900)
        panel.show()
        result = _result_for(_history(6, answer_scale=4))
        panel.show_side_question_result(result)
        _pump_deferred()
        view = panel.side_question_ui.panel
        sb = view.reading.verticalScrollBar()
        sb.setValue(max(10, sb.maximum() // 3))
        app.processEvents()
        doc_before = view.reading.document()
        before_val = sb.value()
        cur = QTextCursor(doc_before)
        start = _cursor_at_marker(view, "TURN2_MARK")
        cur.setPosition(start)
        cur.setPosition(start + 8, QTextCursor.MoveMode.KeepAnchor)
        view.reading.setTextCursor(cur)
        app.processEvents()
        expected_sel = view.reading.textCursor().selectedText()

        panel.show_side_question_result(_result_for(_history(6, answer_scale=4)))
        _pump_deferred()
        assert view.reading.document() is doc_before, "apply_result 不应新建/替换 QTextDocument"
        assert sb.value() == before_val, f"无新内容重放不得移动滚动位置：{sb.value()} != {before_val}"
        assert view.reading.textCursor().selectedText() == expected_sel, "重放不应丢失文本选择"
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_new_result_above_bottom_keeps_anchor_and_shows_jump_hint(tmp_path):
    panel, _s, _c = _panel(tmp_path)
    try:
        panel.resize(1440, 900)
        panel.show()
        rows = _history(6, answer_scale=4)
        panel.show_side_question_result(_result_for(rows))
        _pump_deferred()
        view = panel.side_question_ui.panel
        sb = view.reading.verticalScrollBar()
        doc_before = view.reading.document()
        pos = _cursor_at_marker(view, "TURN2_MARK")
        rel_before = _scroll_marker_to_rel_y(view, "TURN2_MARK", 40)
        assert sb.value() < sb.maximum() - 30

        new_row = {
            "question": "追加的第7轮：结论变了吗？",
            "answer": "LATEST_FOLLOWUP_SENTINEL 新一轮回答已经返回。",
            "status": "completed",
        }
        panel.show_side_question_result(_result_for(rows + [new_row]))
        _pump_deferred()
        assert view.reading.document() is doc_before
        assert abs(_rel_y_of_position(view, pos) - rel_before) <= 40, "回看中途被新回答拉走或改锚点"
        assert sb.value() < sb.maximum() - 20, "不在底部时不应无条件滚到底"
        hint = view.findChild(QPushButton, "assistant-side-question-new-content")
        assert hint is not None and hint.isVisibleTo(view), "有新内容但不打扰阅读时应给出可见提示入口"
        assert "新" in hint.text()

        hint.click()
        assert _wait_until(lambda: sb.maximum() - sb.value() <= 2 and not hint.isVisibleTo(view))
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_new_result_at_bottom_follows_and_last_line_is_fully_visible(tmp_path):
    panel, _s, _c = _panel(tmp_path)
    try:
        panel.resize(860, 580)
        panel.show()
        rows = _history(4, answer_scale=3)
        panel.show_side_question_result(_result_for(rows))
        _pump_deferred()
        view = panel.side_question_ui.panel
        sb = view.reading.verticalScrollBar()
        assert sb.maximum() - sb.value() <= 2
        rows2 = rows + [{
            "question": "底部追加追问",
            "answer": "底部跟随的新回答。\n最后一行 FINAL_TAIL_SENTINEL",
            "status": "completed",
        }]
        panel.show_side_question_result(_result_for(rows2))
        assert _wait_until(lambda: sb.maximum() - sb.value() <= 2)
        rect = _last_text_rect(view)
        assert 0 <= rect.top() and rect.bottom() <= view.reading.viewport().height() + 1, (
            f"滚到底后末行仍被裁：rect={rect}, viewport_h={view.reading.viewport().height()}"
        )
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_narrow_reading_height_is_usable_without_starving_main_message_area(tmp_path):
    panel, _s, _c = _panel(tmp_path)
    try:
        panel.resize(860, 580)
        panel.show()
        rows = _history(4, answer_scale=3)
        panel.show_side_question_result(_result_for(rows))
        _pump_deferred()
        view = panel.side_question_ui.panel
        vp_h = view.reading.viewport().height()
        assert vp_h >= 130, f"窄窗旁路正文仍只有约 110px：vp_h={vp_h}"
        assert panel.conversation_stack.height() >= MIN_MESSAGE_AREA, (
            f"旁路正文加高不能压穿主消息区下限：conv={panel.conversation_stack.height()} < {MIN_MESSAGE_AREA}"
        )
        assert view.reading.horizontalScrollBar().maximum() == 0
        assert panel.rect().contains(panel.send_button.mapTo(
            panel, panel.send_button.rect().center()))
        panel.resize(940, 680)
        _pump_deferred()
        assert view.reading.viewport().height() >= 150
        assert panel.conversation_stack.height() >= MIN_MESSAGE_AREA
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_keyboard_page_and_native_wheel_scroll_survive_same_result_replay(tmp_path):
    view = SideQuestionPanel()
    try:
        view.resize(420, 320)
        view.show()
        view.apply_result(_result_for(_history(8, answer_scale=4)))
        for _ in range(4):
            app.processEvents()
        reading = view.reading
        sb = reading.verticalScrollBar()
        sb.setValue(0)
        reading.setFocus()
        QTest.keyClick(reading, Qt.Key.Key_PageDown)
        _pump_deferred()
        after_page = sb.value()
        assert after_page > 0, "PageDown 原生键盘滚动未生效"
        QApplication.sendEvent(reading.viewport(), _wheel(-120))
        _pump_deferred()
        after_wheel = sb.value()
        assert after_wheel != after_page, "原生鼠标滚轮滚动未生效"
        view.apply_result(_result_for(_history(8, answer_scale=4)))
        _pump_deferred()
        assert sb.value() == after_wheel
    finally:
        view.deleteLater()
        _pump_deferred()


def test_multi_turn_separation_is_clear_in_one_native_document(tmp_path):
    view = SideQuestionPanel()
    try:
        view.apply_result(_result_for(_history(3, answer_scale=1)))
        doc = view.reading.document()
        labels = []
        blk = doc.begin()
        while blk.isValid():
            if blk.text().strip() == "你":
                labels.append(blk)
            blk = blk.next()
        assert len(labels) == 3, f"每轮只应有一处‘你’标识，实际 {len(labels)}"
        assert all(labels[i].blockFormat().topMargin() >= 8 for i in range(1, len(labels))), (
            "后续轮次之间需要清晰的段落分隔"
        )
        assert len(view.reading.findChildren(type(view.reading))) == 0
    finally:
        view.deleteLater()
        _pump_deferred()


def _cached_reopen_button(panel):
    return panel.findChild(QPushButton, "assistant-side-question-reopen")


def test_collapse_reopens_from_nonpermanent_entry_and_slash_btw_without_model_calls(tmp_path):
    assistant = _FakeAssistant(result=_wire_result(question="旧问", answer="旧答完整内容"))
    panel, service, _cfg = _panel(tmp_path)
    _attach_lane(panel, assistant)
    try:
        panel.resize(1440, 900)
        panel.show()
        _pump_deferred()
        before_msgs = [m.content for m in panel.session.messages]
        panel.set_input_text("/btw 旧问")
        panel.send_message()
        _pump_deferred()
        assert _wait_until(lambda: panel.side_question_ui.panel.result() is not None
                           and panel.side_question_ui.panel.result().status == "completed")
        view = panel.side_question_ui.panel
        reopen = _cached_reopen_button(panel)
        assert reopen is not None and not reopen.isVisibleTo(panel), (
            "展开状态下恢复入口不应常驻"
        )
        doc_before = view.reading.document()
        sb_val_before_close = view.reading.verticalScrollBar().value()
        view.close_button.click()
        _pump_deferred()
        assert not view.isVisibleTo(panel)
        assert reopen.isVisibleTo(panel), "收起后必须出现可恢复入口"
        assert panel.side_question_ui.placement() == "right"
        assert not panel.side_question_ui.right_host.isVisibleTo(panel), (
            "收起右侧栏后不应留下一条空白 360px 占位"
        )

        reopen.click()
        _pump_deferred()
        assert view.isVisibleTo(panel)
        assert view.reading.verticalScrollBar().value() == sb_val_before_close
        assert "旧答完整内容" in view.reading.toPlainText()
        assert view.reading.document() is doc_before
        assert not reopen.isVisibleTo(panel)

        view.close_button.click()
        _pump_deferred()
        assert not view.isVisibleTo(panel)
        panel.set_input_text("/btw")
        panel.send_message()
        _pump_deferred()
        assert view.isVisibleTo(panel), "空参数 /btw 有本地缓存历史时应直接恢复"
        assert len(assistant.calls) == 1, "恢复历史绝不能再次调用模型/ask"
        assert command_center_mod.USAGE_TEXT not in panel.state_text()
        assert service.sent == []
        assert [m.content for m in panel.session.messages] == before_msgs
        assert panel._busy is False
    finally:
        panel._harness_lane = None
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_empty_btw_without_history_keeps_original_usage_text(tmp_path):
    assistant = _FakeAssistant(result=_wire_result())
    panel, _s, _cfg = _panel(tmp_path)
    _attach_lane(panel, assistant)
    try:
        panel.set_input_text("/btw")
        panel.send_message()
        _pump_deferred()
        assert panel.state_text() == command_center_mod.USAGE_TEXT
        assert assistant.calls == []
        assert panel.side_question_ui.panel.result() is None
    finally:
        panel._harness_lane = None
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_background_answer_finishing_while_collapsed_stays_quiet_and_restores(tmp_path):
    import threading

    gate = threading.Event()
    started = threading.Event()
    assistant = _FakeAssistant(
        result=lambda _sid: _wire_result(
            question="后台完成的问题", answer="收起期间完成的回答 SILENT_DONE", status="completed"),
        gate=gate, started=started)
    panel, service, _cfg = _panel(tmp_path)
    _attach_lane(panel, assistant)
    try:
        panel.resize(1440, 900)
        panel.show()
        _pump_deferred()
        panel.set_input_text("/btw 后台完成的问题")
        panel.send_message()
        _pump_deferred()
        assert _wait_until(started.is_set)
        view = panel.side_question_ui.panel
        assert _wait_until(lambda: view.result() is not None and view.result().status == "running")
        view.close_button.click()
        _pump_deferred()
        assert not view.isVisibleTo(panel)
        gate.set()
        assert _wait_until(lambda: view.result() is not None and view.result().status == "completed")
        _pump_deferred()
        assert not view.isVisibleTo(panel), "用户主动收起后，迟到完成的旁路回答不应强行弹开面板"
        reopen = _cached_reopen_button(panel)
        assert reopen is not None and reopen.isVisibleTo(panel)
        assert "新" in (reopen.text() + reopen.toolTip())
        reopen.click()
        _pump_deferred()
        assert view.isVisibleTo(panel)
        assert "SILENT_DONE" in view.reading.toPlainText()
        assert len(assistant.calls) == 1
        assert service.sent == []
    finally:
        gate.set()
        panel._harness_lane = None
        panel.close()
        panel.deleteLater()
        _side_pump()
        _pump_deferred()


def test_followup_result_without_history_keeps_prior_turns_and_no_duplicates(tmp_path):
    current = {"question": "第一问"}
    answers = {"第一问": "第一答 BASE_ANSWER_1", "第二问": "第二答 BASE_ANSWER_2"}

    def result_for(sid):
        q = current["question"]
        return {
            "sideQuestionId": sid, "status": "completed", "question": q, "answer": answers[q],
            "sideSessionId": "session:side-reading", "sideBranchId": "branch:side-reading", "history": [],
        }

    assistant = _FakeAssistant(result=result_for)
    panel, _service, _cfg = _panel(tmp_path)
    _attach_lane(panel, assistant)
    try:
        panel.resize(1440, 900)
        panel.show()
        panel.set_input_text("/btw 第一问")
        panel.send_message()
        _pump_deferred()
        view = panel.side_question_ui.panel
        assert _wait_until(lambda: view.answer_text() == "第一答 BASE_ANSWER_1")
        doc_before = view.reading.document()
        current["question"] = "第二问"
        panel.set_input_text("/btw 第二问")
        panel.send_message()
        _pump_deferred()
        assert _wait_until(lambda: view.answer_text() == "第二答 BASE_ANSWER_2")
        assert view.reading.document() is doc_before
        assert [turn.question for turn in view.turn_views] == ["第一问", "第二问"]
        plain = view.reading.toPlainText()
        assert plain.count("第一答 BASE_ANSWER_1") == 1
        assert plain.count("第二答 BASE_ANSWER_2") == 1
        assert len(assistant.calls) == 2
    finally:
        panel._harness_lane = None
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_collapsed_resize_wide_then_restore_keeps_reading_and_parent(tmp_path):
    panel, _s, _cfg = _panel(tmp_path)
    try:
        panel.resize(860, 580)
        panel.show()
        panel.show_side_question_result(_result_for(_history(5, answer_scale=4)))
        _pump_deferred()
        view = panel.side_question_ui.panel
        doc_before = view.reading.document()
        pos = _cursor_at_marker(view, "TURN2_MARK")
        rel_before = _scroll_marker_to_rel_y(view, "TURN2_MARK", 40)
        view.close_button.click()
        _pump_deferred()
        assert not view.isVisibleTo(panel)
        panel.resize(1440, 900)
        _pump_deferred()
        assert panel.side_question_ui.placement() == "right"
        assert not view.isVisibleTo(panel)
        reopen = _cached_reopen_button(panel)
        assert reopen is not None and reopen.isVisibleTo(panel)
        reopen.click()
        _pump_deferred()
        assert view.isVisibleTo(panel) and view.parentWidget() is panel.side_question_ui.right_host
        assert panel.side_question_ui.right_host.isVisibleTo(panel)
        assert not reopen.isVisibleTo(panel)
        assert view.reading.document() is doc_before
        assert abs(_rel_y_of_position(view, pos) - rel_before) <= 40
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()
