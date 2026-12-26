# -*- coding: utf-8 -*-
"""UI 专项 L（任务记录列表 / 分页 / 焦点恢复）。

判据分五组：

1. 分页措辞把「已载入记录」与「更早消息」分开，且给出范围与条数；
2. 32/33 边界：首窗 32、第二窗 1，翻窗不重新读取；空页带游标后读到 33 条时
   不得直接跳到第 2 页（旧实现只显示第 33 条）；
3. 切会话后旧请求的迟到结果一条也不许渲染；
4. 键盘与焦点：Tab/Shift+Tab、上下键、Enter/Space 开菜单、Esc 关菜单，
   复制摘要后焦点回到触发控件；异步刷新后同一任务的行/菜单焦点不丢；
5. 时间、摘要、耗时三列稳定对齐（三档宽度、长中英文、缺失/部分耗时）。
"""

from __future__ import annotations

import os
import time
from datetime import datetime, timedelta, timezone
from threading import Event
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402

pytest.importorskip("PySide6")

from PySide6.QtCore import QPoint, Qt, QTimer  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QApplication, QWidget, QVBoxLayout  # noqa: E402

from pet.assistant import task_log as task_log_mod  # noqa: E402
from pet.assistant import task_records_ui  # noqa: E402
from pet.assistant import theme  # noqa: E402
from pet.assistant.harness_records import (  # noqa: E402
    RecordBatch,
    RecordPage,
    RecordRow,
    RecordTool,
)
from pet.assistant.task_log import TaskLogDrawer  # noqa: E402
from pet.chat.agent_timeline import TimelineDay, TimelineTask, TimelineTool  # noqa: E402
from pet.config import Config  # noqa: E402
import sys

app = QApplication.instance() or QApplication([])


def _pump(rounds: int = 6) -> None:
    # 复用共享的逐对象定向删除泵；不在这里做进程级 DeferredDelete 冲刷。
    from tests.test_assistant_panel import _pump_deferred

    _pump_deferred()
    for _ in range(rounds):
        app.processEvents()


def _wait(predicate, timeout: float = 12.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        app.processEvents()
        if predicate():
            return True
        time.sleep(0.005)
    return predicate()


class _Transcript:
    def is_current(self):
        return True


def _row(session_id: str, turn_id: str, title: str, *, minutes: int = 0,
         duration_ms=1500, duration_provided=True, tool_name="fs.read",
         outcome_kind="done", outcome_text="完成", terminal="completed",
         results=None):
    if results is not None:
        tools = tuple(RecordTool(name, code, ms) for name, code, ms in results)
    else:
        tools = (RecordTool(tool_name, "succeeded" if duration_provided or duration_ms is None
                            else "failed", duration_ms if duration_provided else None),)
    return RecordRow(
        session_id=session_id, turn_id=turn_id,
        started=datetime.now(timezone.utc) - timedelta(minutes=minutes),
        title=title, tools=tools, terminal=terminal,
        outcome_kind=outcome_kind, outcome_text=outcome_text,
        truncated_turn=False, event_count=1, omitted_operation_events=0)


def _batch(session_id, sessions, rows, *, before=None, event_count=1):
    metas = tuple(SimpleNamespace(session_id=sid, title=title) for sid, title in sessions)
    page = RecordPage(_Transcript(), before, event_count, tuple(rows),
                      sessions[0][1] if sessions else "")
    return RecordBatch(session_id, metas, page)


def _drawer(tmp_path, provider, *, size=(940, 680)):
    cfg = Config(base=tmp_path)
    drawer = TaskLogDrawer(cfg, records_provider=lambda: provider)
    host = QWidget()
    host.setObjectName("assistant-shell")
    host.setStyleSheet(theme.stylesheet(cfg))
    layout = QVBoxLayout(host)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.addWidget(drawer)
    host.resize(*size)
    host.show()
    _pump()
    return host, drawer


def _open(host, drawer, session_id="", timeout=12.0):
    if session_id:
        drawer.focus_session(session_id)
    else:
        drawer.refresh()
    assert _wait(lambda: not drawer.is_loading() and drawer.isVisible(), timeout)
    _pump()


def _close(host, drawer):
    host.hide()
    host.close()
    drawer.deleteLater()
    host.deleteLater()
    _pump()


# ---------------------------------------------------------------------------
# 1. 分页措辞与 32/33 边界
# ---------------------------------------------------------------------------

def test_pagination_names_records_and_messages_separately_with_a_range(tmp_path):
    rows = [_row("session:a", f"turn:{index}", f"第 {index} 条任务",
                 minutes=index) for index in range(1, 41)]
    calls = []

    def provider(session, previous, cancel, watch):
        calls.append(previous)
        return _batch("session:a", [("session:a", "长会话")], rows, before=None)

    host, drawer = _drawer(tmp_path, provider)
    try:
        _open(host, drawer, "session:a")
        label = drawer.nav_summary
        assert label.isVisible(), "分页范围说明没有显示"
        assert "1–32" in label.text() and "40" in label.text(), label.text()
        assert "记录" in label.text(), label.text()
        assert drawer.newer_btn.text() == task_records_ui.NEWER_TEXT
        assert not drawer.newer_btn.isEnabled()
        assert drawer.older_btn.text() == task_records_ui.OLDER_LOADED_TEXT
        assert drawer.older_btn.isEnabled()
        assert "记录" in drawer.older_btn.text(), drawer.older_btn.text()
        assert "消息" not in drawer.older_btn.text(), drawer.older_btn.text()
        assert calls == [None]
        drawer.older_btn.click()
        _pump()
        assert calls == [None]
        assert "33–40" in label.text() and "40" in label.text(), label.text()
        assert drawer.older_btn.text() == task_records_ui.OLDER_END_TEXT
        assert not drawer.older_btn.isEnabled()
        assert drawer.newer_btn.isEnabled()
    finally:
        _close(host, drawer)


def test_boundary_33_rows_is_one_full_window_then_one_row_and_back(tmp_path):
    rows = [_row("session:a", f"turn:{index}", f"第 {index} 条任务",
                 minutes=index) for index in range(1, 34)]
    calls = []

    def provider(session, previous, cancel, watch):
        calls.append(previous)
        return _batch("session:a", [("session:a", "长会话")], rows, before=None)

    host, drawer = _drawer(tmp_path, provider)
    try:
        _open(host, drawer, "session:a")
        widgets = drawer.row_widgets()
        assert len(widgets) == task_records_ui.RECORD_WINDOW_ROWS == 32
        assert widgets[0].task_key()[1] == "turn:1"
        assert widgets[-1].task_key()[1] == "turn:32"
        assert "1–32" in drawer.nav_summary.text()
        assert drawer.older_btn.text() == task_records_ui.OLDER_LOADED_TEXT
        assert drawer.older_btn.isEnabled() and not drawer.newer_btn.isEnabled()
        drawer.older_btn.click()
        _pump()
        widgets = drawer.row_widgets()
        assert len(widgets) == 1
        assert widgets[0].task_key()[1] == "turn:33"
        assert "33–33" in drawer.nav_summary.text()
        assert "33" in drawer.nav_summary.text()
        assert drawer.older_btn.text() == task_records_ui.OLDER_END_TEXT
        assert not drawer.older_btn.isEnabled() and drawer.newer_btn.isEnabled()
        drawer.newer_btn.click()
        _pump()
        assert len(drawer.row_widgets()) == 32
        assert drawer.row_widgets()[0].task_key()[1] == "turn:1"
        assert calls == [None], "翻已载入的记录窗口不该重新读取"
    finally:
        _close(host, drawer)


def test_32_rows_with_an_earlier_cursor_offers_reading_earlier_messages(tmp_path):
    rows = [_row("session:a", f"turn:{index}", f"第 {index} 条任务",
                 minutes=index) for index in range(1, 33)]
    older = _row("session:a", "turn:33", "更早的一条", minutes=40)
    calls = []

    def provider(session, previous, cancel, watch):
        calls.append(previous)
        if previous is None:
            return _batch("session:a", [("session:a", "长会话")], rows, before=9)
        return _batch("session:a", [("session:a", "长会话")], [older], before=None)

    host, drawer = _drawer(tmp_path, provider)
    try:
        _open(host, drawer, "session:a")
        assert len(drawer.row_widgets()) == 32
        assert drawer.older_btn.text() == task_records_ui.OLDER_FETCH_TEXT
        assert "消息" in drawer.older_btn.text(), drawer.older_btn.text()
        assert drawer.older_btn.isEnabled()
        assert "消息" in drawer.nav_summary.text(), drawer.nav_summary.text()
        drawer.older_btn.click()
        assert _wait(lambda: not drawer.is_loading() and len(drawer.harness_rows()) == 33)
        _pump()
        assert len(calls) == 2 and calls[1] is not None
        assert len(drawer.row_widgets()) == 1
        assert drawer.row_widgets()[0].task_key()[1] == "turn:33"
    finally:
        _close(host, drawer)


def test_an_empty_page_with_a_cursor_keeps_the_first_32_rows_of_the_next_read(tmp_path):
    rows = [_row("session:a", f"turn:{index}", f"第 {index} 条任务",
                 minutes=index) for index in range(1, 34)]

    def provider(session, previous, cancel, watch):
        if previous is None:
            return _batch("session:a", [("session:a", "长会话")], (), before=5,
                          event_count=0)
        return _batch("session:a", [("session:a", "长会话")], rows, before=None)

    host, drawer = _drawer(tmp_path, provider)
    try:
        drawer.focus_session("session:a")
        assert _wait(lambda: not drawer.is_loading())
        _pump()
        assert drawer.empty_hint_visible()
        assert drawer.older_btn.isEnabled()
        assert drawer.older_btn.text() == task_records_ui.OLDER_FETCH_TEXT
        drawer.older_btn.click()
        assert _wait(lambda: not drawer.is_loading() and len(drawer.harness_rows()) == 33)
        _pump()
        widgets = drawer.row_widgets()
        assert len(widgets) == 32, "空页之后读到 33 条，首窗必须仍从第 1 条开始"
        assert widgets[0].task_key()[1] == "turn:1"
        assert widgets[-1].task_key()[1] == "turn:32"
        assert "1–32" in drawer.nav_summary.text()
    finally:
        _close(host, drawer)


# ---------------------------------------------------------------------------
# 2. 空态与错误态
# ---------------------------------------------------------------------------

def test_unknown_task_result_code_is_not_shown_in_the_row_text(tmp_path):
    from pet.assistant.task_log import _task_line

    task = TimelineTask(
        kind="turn", started=datetime.now(timezone.utc), title="未知结果任务",
        tools=(TimelineTool("fs.read", False, 1500, code="future_internal_error"),),
    )
    line = _task_line(task)
    assert "结果原因暂不可识别" in line
    assert "future_internal_error" not in line


def test_empty_and_error_states_are_distinct_and_labeled(tmp_path):
    state = {"error": False}

    def provider(session, previous, cancel, watch):
        if state["error"]:
            raise OSError("records unreadable")
        return _batch("session:a", [("session:a", "空会话")], (), before=None,
                      event_count=0)

    host, drawer = _drawer(tmp_path, provider)
    try:
        _open(host, drawer, "")
        assert drawer.empty_hint_visible()
        assert drawer.empty_title.text() == task_log_mod.EMPTY_TITLE
        assert not drawer.error_label.isVisible()
        assert not drawer.newer_btn.isVisible() and not drawer.older_btn.isVisible()
        assert not drawer.nav_summary.isVisible()

        state["error"] = True
        drawer.refresh()
        assert _wait(lambda: not drawer.is_loading() and not drawer.error_label.isHidden())
        _pump()
        assert "没能读取任务记录" in drawer.error_label.text()
        assert "没有可保留的记录" in drawer.error_label.text()
        assert "重新读取任务记录" in drawer.error_label.text()
        assert drawer.error_retry.isVisible()
        assert not drawer.empty_hint_visible(), "读失败不许伪装成空态"
        assert not drawer.nav_summary.isVisible()
    finally:
        _close(host, drawer)


# ---------------------------------------------------------------------------
# 3. 切会话后迟到结果
# ---------------------------------------------------------------------------

def test_a_late_result_from_the_previous_session_never_renders(tmp_path):
    sessions = [("session:a", "会话 A"), ("session:b", "会话 B")]
    first = _row("session:a", "turn:a1", "A 的第一条", minutes=0)
    late = _row("session:a", "turn:a2", "A 的迟到结果", minutes=5)
    b_row = _row("session:b", "turn:b1", "B 的唯一一条", minutes=0)
    calls = []
    started = Event()
    release = Event()
    block_a = {"on": False}
    rendered = []

    def provider(session, previous, cancel, watch):
        calls.append(session)
        if session in ("", "session:a"):
            if block_a["on"]:
                started.set()
                assert release.wait(10)
                return _batch("session:a", sessions, [first, late], before=None)
            return _batch("session:a", sessions, [first], before=None)
        return _batch("session:b", sessions, [b_row], before=None)

    host, drawer = _drawer(tmp_path, provider)
    original_render = drawer._render_rows

    def render(*args, **kwargs):
        rendered.append(tuple(drawer.labels()))
        return original_render(*args, **kwargs)

    drawer._render_rows = render
    try:
        _open(host, drawer, "")
        assert any("A 的第一条" in line for line in drawer.labels())
        block_a["on"] = True
        drawer.refresh()
        assert started.wait(10), "前置：A 的刷新读取没有开始"
        _pump()
        selector = drawer.session_select
        idx = selector.findData("session:b")
        assert idx >= 0
        selector.setCurrentIndex(idx)
        assert selector.currentData() == "session:b"
        before_switch = len(rendered)
        release.set()
        assert _wait(lambda: not drawer.is_loading()
                     and any("B 的唯一一条" in line for line in drawer.labels()))
        _pump()
        labels = drawer.labels()
        assert any("B 的唯一一条" in line for line in labels), labels
        assert not any("A 的" in line for line in labels), labels
        assert all("A 的迟到结果" not in line for line in rendered[before_switch:]), rendered
        assert drawer._records.selected == "session:b"
        assert calls.count("session:b") == 1
    finally:
        release.set()
        _close(host, drawer)


# ---------------------------------------------------------------------------
# 4. 键盘与焦点
# ---------------------------------------------------------------------------

def _two_row_provider():
    rows = [
        _row("session:a", "turn:1", "整理下载目录", minutes=0),
        _row("session:a", "turn:2", "跑一遍测试", minutes=3),
        _row("session:a", "turn:3", "回看发布说明", minutes=6),
    ]
    return lambda session, previous, cancel, watch: _batch(
        "session:a", [("session:a", "整理会话")], rows, before=None)


def test_tab_and_shift_tab_walk_row_then_its_own_menu_then_next_row(tmp_path):
    host, drawer = _drawer(tmp_path, _two_row_provider(), size=(860, 580))
    try:
        _open(host, drawer, "session:a")
        rows = drawer.row_widgets()
        assert len(rows) == 3
        rows[0].setFocus(Qt.FocusReason.TabFocusReason)
        _pump()
        assert QApplication.focusWidget() is rows[0]
        QTest.keyClick(QApplication.focusWidget(), Qt.Key.Key_Tab)
        _pump()
        assert QApplication.focusWidget() is rows[0].menu_button
        QTest.keyClick(QApplication.focusWidget(), Qt.Key.Key_Tab)
        _pump()
        assert QApplication.focusWidget() is rows[1]
        # 离开行后该行的 `⋯` 会收起来，反向 Tab 直接从下一行回到上一行
        QTest.keyClick(QApplication.focusWidget(), Qt.Key.Key_Backtab)
        _pump()
        assert QApplication.focusWidget() is rows[0]
        rows[0].menu_button.setFocus(Qt.FocusReason.TabFocusReason)
        _pump()
        QTest.keyClick(QApplication.focusWidget(), Qt.Key.Key_Backtab)
        _pump()
        assert QApplication.focusWidget() is rows[0]
    finally:
        _close(host, drawer)


def test_arrow_keys_move_between_rows_and_escape_propagates(tmp_path):
    seen = []

    class _Host(QWidget):
        def keyPressEvent(self, event):  # noqa: N802 - Qt API
            if event.key() == Qt.Key.Key_Escape:
                seen.append("escaped")
                event.accept()
                return
            super().keyPressEvent(event)

    cfg = Config(base=tmp_path)
    drawer = TaskLogDrawer(cfg, records_provider=lambda: _two_row_provider())
    host = _Host()
    host.setStyleSheet(theme.stylesheet(cfg))
    layout = QVBoxLayout(host)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.addWidget(drawer)
    host.resize(860, 580)
    host.show()
    _pump()
    try:
        _open(host, drawer, "session:a")
        rows = drawer.row_widgets()
        rows[0].setFocus(Qt.FocusReason.TabFocusReason)
        _pump()
        QTest.keyClick(rows[0], Qt.Key.Key_Down)
        _pump()
        assert QApplication.focusWidget() is rows[1]
        QTest.keyClick(rows[1], Qt.Key.Key_Down)
        _pump()
        assert QApplication.focusWidget() is rows[2]
        QTest.keyClick(rows[2], Qt.Key.Key_Down)
        _pump()
        assert QApplication.focusWidget() is rows[2], "到底不应绕回"
        QTest.keyClick(rows[2], Qt.Key.Key_Up)
        _pump()
        assert QApplication.focusWidget() is rows[1]
        QTest.keyClick(rows[1], Qt.Key.Key_Home)
        _pump()
        assert QApplication.focusWidget() is rows[0]
        QTest.keyClick(rows[0], Qt.Key.Key_End)
        _pump()
        assert QApplication.focusWidget() is rows[2]
        QTest.keyClick(rows[2], Qt.Key.Key_Escape)
        _pump()
        assert seen == ["escaped"], "行不消费 Esc，交给页面逐层处理"
    finally:
        _close(host, drawer)


def _with_popup_key(key: Qt.Key, seen: list):
    def drive():
        menu = QApplication.activePopupWidget()
        seen.append(menu)
        if menu is not None:
            QTest.keyClick(menu, key)
            if QApplication.activePopupWidget() is not None:
                QApplication.activePopupWidget().close()
    QTimer.singleShot(30, drive)
    QTimer.singleShot(1500, lambda: QApplication.activePopupWidget()
                      and QApplication.activePopupWidget().close())


@pytest.mark.skipif(sys.platform == "darwin", reason="macOS offscreen 菜单/弹窗焦点语义与 Windows 不同")
def test_enter_on_a_row_opens_the_menu_and_copy_returns_focus_to_the_row(tmp_path):
    host, drawer = _drawer(tmp_path, _two_row_provider(), size=(860, 580))
    try:
        _open(host, drawer, "session:a")
        rows = drawer.row_widgets()
        row = rows[1]
        row.setFocus(Qt.FocusReason.TabFocusReason)
        _pump()
        seen = []
        _with_popup_key(Qt.Key.Key_Return, seen)
        QTest.keyClick(row, Qt.Key.Key_Return)
        _pump()
        assert seen and seen[0] is not None, "Enter 没有打开这一行的菜单"
        assert QApplication.clipboard().text() == row.row_text()
        assert QApplication.focusWidget() is row, (
            "从行上打开菜单并复制后，焦点要回到这一行")
        assert not row.menu_button.isHidden()
    finally:
        _close(host, drawer)


@pytest.mark.skipif(sys.platform == "darwin", reason="macOS offscreen 菜单/弹窗焦点语义与 Windows 不同")
def test_escape_in_the_menu_keeps_focus_on_the_menu_button(tmp_path):
    host, drawer = _drawer(tmp_path, _two_row_provider(), size=(860, 580))
    try:
        _open(host, drawer, "session:a")
        row = drawer.row_widgets()[0]
        row.setFocus(Qt.FocusReason.TabFocusReason)
        _pump()
        button = row.menu_button
        assert not button.isHidden()
        button.setFocus(Qt.FocusReason.TabFocusReason)
        _pump()
        QApplication.clipboard().setText("sentinel")
        seen = []
        _with_popup_key(Qt.Key.Key_Escape, seen)
        QTest.keyClick(button, Qt.Key.Key_Space)
        _pump()
        assert seen and seen[0] is not None
        assert QApplication.activePopupWidget() is None
        assert QApplication.clipboard().text() == "sentinel"
        assert QApplication.focusWidget() is button, "Esc 关菜单后焦点回到触发它的菜单按钮"
        assert not button.isHidden()
    finally:
        _close(host, drawer)


@pytest.mark.skipif(sys.platform == "darwin", reason="macOS offscreen 菜单/弹窗焦点语义与 Windows 不同")
def test_space_on_a_row_opens_menu_and_copy_copies_and_restores_focus(tmp_path):
    host, drawer = _drawer(tmp_path, _two_row_provider(), size=(860, 580))
    try:
        _open(host, drawer, "session:a")
        row = drawer.row_widgets()[0]
        row.setFocus(Qt.FocusReason.TabFocusReason)
        _pump()
        seen = []
        _with_popup_key(Qt.Key.Key_Return, seen)
        QTest.keyClick(row, Qt.Key.Key_Space)
        _pump()
        assert seen and seen[0] is not None
        assert QApplication.clipboard().text() == row.row_text()
        assert QApplication.focusWidget() is row
    finally:
        _close(host, drawer)


def test_async_refresh_keeps_focus_on_the_same_task_and_role(tmp_path):
    rows = [
        _row("session:a", "turn:1", "第一条任务", minutes=0),
        _row("session:a", "turn:2", "要保留焦点的任务", minutes=3),
    ]
    calls = []
    started = Event()
    release = Event()
    block = {"on": False}

    def provider(session, previous, cancel, watch):
        calls.append(session)
        if block["on"]:
            started.set()
            assert release.wait(10)
        return _batch("session:a", [("session:a", "会话 A")], rows, before=None)

    host, drawer = _drawer(tmp_path, provider)
    try:
        _open(host, drawer, "session:a")
        row = drawer.row_widgets()[1]
        assert "保留焦点" in row.row_text()
        row.setFocus(Qt.FocusReason.TabFocusReason)
        _pump()
        row.menu_button.setFocus(Qt.FocusReason.TabFocusReason)
        _pump()
        assert QApplication.focusWidget() is row.menu_button

        block["on"] = True
        drawer.refresh()
        assert started.wait(10)
        _pump()
        release.set()
        assert _wait(lambda: not drawer.is_loading()
                     and len(drawer.row_widgets()) == 2)
        _pump()
        target = next(item for item in drawer.row_widgets()
                      if "保留焦点" in item.row_text())
        assert QApplication.focusWidget() is target.menu_button, (
            "异步刷新后焦点应回到同一条任务的 `⋯` 按钮，实际是 "
            f"{type(QApplication.focusWidget()).__name__}")
    finally:
        release.set()
        _close(host, drawer)


# ---------------------------------------------------------------------------
# 5. 三列对齐与三档宽度
# ---------------------------------------------------------------------------

LONG_CN = ("整理下载目录里二〇二六年十二月的全部截图、会议纪要和导出清单，"
           "并核对每一份文件的修改时间与归属工作区")
LONG_EN = ("Review every exported task record from workspace-alpha-release-candidate-"
           "2026-12-16 and verify the summary, duration and terminal outcome columns")


def _layout_rows():
    return [
        _row("session:a", "turn:1", LONG_CN, minutes=0,
             results=(("fs.read", "succeeded", 1500), ("fs.write", "failed", 12345))),
        _row("session:a", "turn:2", LONG_EN, minutes=2, duration_ms=None,
             duration_provided=False, outcome_kind="neutral",
             outcome_text="已答复，未独立核验。", terminal="delivered_unverified"),
        _row("session:a", "turn:3", "短任务", minutes=4,
             results=(("fs.read", "succeeded", 2000), ("fs.read", "succeeded", None))),
        _row("session:a", "turn:4", "停止的任务", minutes=6,
             outcome_kind="stopped", outcome_text="已停下", terminal="cancelled",
             results=(("exec.shell", "cancelled", 2500),)),
    ]


@pytest.mark.parametrize("width,height", [(860, 580), (940, 680), (1440, 900)])
def test_time_summary_and_duration_columns_align_at_every_width(tmp_path, width, height):
    rows = _layout_rows()
    provider = lambda session, previous, cancel, watch: _batch(  # noqa: E731
        "session:a", [("session:a", "长会话")], rows, before=None)
    host, drawer = _drawer(tmp_path, provider, size=(width, height))
    try:
        _open(host, drawer, "session:a")
        widgets = drawer.row_widgets()
        assert len(widgets) == len(rows)
        assert drawer.scroll.horizontalScrollBar().maximum() == 0
        time_x = set()
        time_right = set()
        summary_x = set()
        summary_width = set()
        duration_x = set()
        duration_right = set()
        duration_width = set()
        for row in widgets:
            time_label = row.time_label
            title = row.title_label
            detail = row.detail_label
            duration = row.duration_label
            time_x.add(time_label.mapTo(row, QPoint(0, 0)).x())
            time_right.add(time_label.geometry().right())
            summary_x.add(title.mapTo(row, QPoint(0, 0)).x())
            summary_width.add(title.width())
            assert detail.width() == title.width(), (detail.width(), title.width())
            duration_x.add(duration.mapTo(row, QPoint(0, 0)).x())
            duration_right.add(duration.geometry().right())
            duration_width.add(duration.width())
            assert duration.width() == task_log_mod.DURATION_COLUMN_WIDTH
            assert duration_x and time_x
            assert time_label.geometry().right() < title.mapTo(row, QPoint(0, 0)).x()
            assert title.mapTo(row, QPoint(0, 0)).x() + title.width() <= \
                duration.mapTo(row, QPoint(0, 0)).x()
            assert row.height() >= task_log_mod.TASK_ROW_HEIGHT
            for label in (title, detail):
                needed = (label.heightForWidth(label.width())
                          if label.hasHeightForWidth() else label.sizeHint().height())
                assert label.height() >= needed, (label.objectName(), label.height(), needed)
            if duration.text():
                advance = duration.fontMetrics().horizontalAdvance(duration.text())
                assert advance <= duration.width(), (duration.text(), advance, duration.width())
        assert len(time_x) == 1 and len(time_right) == 1, (time_x, time_right)
        assert len(summary_x) == 1, summary_x
        assert len(summary_width) == 1, summary_width
        assert len(duration_x) == 1 and len(duration_right) == 1, (duration_x, duration_right)
        assert len(duration_width) == 1, duration_width
        assert max(time_right) < min(summary_x)
        assert max(summary_x) + next(iter(summary_width)) <= min(duration_x)
    finally:
        _close(host, drawer)


def test_duration_column_shows_reading_lower_bound_and_missing_distinctly(tmp_path):
    rows = _layout_rows()
    provider = lambda session, previous, cancel, watch: _batch(  # noqa: E731
        "session:a", [("session:a", "长会话")], rows, before=None)
    host, drawer = _drawer(tmp_path, provider)
    try:
        _open(host, drawer, "session:a")
        widgets = drawer.row_widgets()
        assert widgets[0].duration_label.text() == "13.8 秒", widgets[0].duration_label.text()
        assert widgets[1].duration_label.text() == "耗时未提供"
        assert widgets[2].duration_label.text() == "≥2.0 秒", widgets[2].duration_label.text()
        assert widgets[3].duration_label.text() == "2.5 秒", widgets[3].duration_label.text()
    finally:
        _close(host, drawer)


def test_selector_style_is_derived_from_theme_tokens(tmp_path):
    host, drawer = _drawer(tmp_path, _two_row_provider())
    try:
        _open(host, drawer, "session:a")
        style = drawer.session_select.styleSheet()
        assert theme.SURFACE in style or theme.stylesheet_values(None)["SURFACE"] in style
        assert theme.stylesheet_values(None)["PRIMARY"] in style
        assert drawer.session_select.maximumWidth() <= 460
    finally:
        _close(host, drawer)


def test_dotted_harness_tool_names_read_as_plain_actions():
    assert task_log_mod.tool_label("fs.read") == task_log_mod.tool_label("fs_read") == "读文件"
    assert task_log_mod.tool_label("fs.write") == task_log_mod.tool_label("fs_write") == "写文件"
    assert task_log_mod.tool_label("fs.list") == task_log_mod.tool_label("fs_list") == "列目录"
    assert task_log_mod.tool_label("exec.run") == "执行命令"
    assert task_log_mod.tool_label("doc.read") == "读文档"
    assert task_log_mod.tool_label("web.search") == task_log_mod.tool_label("web_search") == "联网搜索"
    assert task_log_mod.tool_label("custom.tool") == "custom.tool"


def test_an_initial_read_error_does_not_show_an_empty_session_dropdown(tmp_path):
    def provider(session, previous, cancel, watch):
        raise OSError("records unreadable")

    host, drawer = _drawer(tmp_path, provider)
    try:
        _open(host, drawer, "")
        assert not drawer.error_label.isHidden()
        assert not drawer.session_select.isVisible()
        assert not drawer._records.session_bar.isVisible()
    finally:
        _close(host, drawer)


def test_paging_moves_focus_to_an_enabled_button_when_the_pressed_one_disables(tmp_path):
    rows = [_row("session:a", f"turn:{index}", f"第 {index} 条任务",
                 minutes=index) for index in range(1, 34)]
    provider = lambda session, previous, cancel, watch: _batch(  # noqa: E731
        "session:a", [("session:a", "长会话")], rows, before=None)
    host, drawer = _drawer(tmp_path, provider)
    try:
        _open(host, drawer, "session:a")
        drawer.older_btn.setFocus(Qt.FocusReason.TabFocusReason)
        _pump()
        QTest.keyClick(drawer.older_btn, Qt.Key.Key_Space)
        _pump()
        assert len(drawer.row_widgets()) == 1
        assert not drawer.older_btn.isEnabled()
        assert QApplication.focusWidget() is drawer.newer_btn, (
            f"焦点落在 {type(QApplication.focusWidget()).__name__}")
        QTest.keyClick(drawer.newer_btn, Qt.Key.Key_Space)
        _pump()
        assert len(drawer.row_widgets()) == 32
        assert not drawer.newer_btn.isEnabled()
        assert QApplication.focusWidget() is drawer.older_btn
    finally:
        _close(host, drawer)


def test_older_fetch_failure_moves_focus_to_retry_and_keeps_rows(tmp_path):
    rows = [_row("session:a", f"turn:{index}", f"第 {index} 条任务",
                 minutes=index) for index in range(1, 33)]
    calls = []

    def provider(session, previous, cancel, watch):
        calls.append(previous)
        if previous is None:
            return _batch("session:a", [("session:a", "长会话")], rows, before=7)
        raise OSError("older page failed")

    host, drawer = _drawer(tmp_path, provider)
    try:
        _open(host, drawer, "session:a")
        drawer.older_btn.setFocus(Qt.FocusReason.TabFocusReason)
        _pump()
        QTest.keyClick(drawer.older_btn, Qt.Key.Key_Space)
        assert _wait(lambda: not drawer.is_loading() and not drawer.error_label.isHidden())
        _pump()
        assert len(drawer.row_widgets()) == 32
        assert drawer.older_btn.text() == task_records_ui.OLDER_FETCH_TEXT
        assert drawer.error_retry.isVisible()
        assert QApplication.focusWidget() is drawer.error_retry
    finally:
        _close(host, drawer)
