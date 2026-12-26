# -*- coding: utf-8 -*-
"""UI 专项 L1：任务记录、活动任务与后台通知的状态/耗时/对象与生命周期。

判据分四组：

1. 区分停止对象、任务状态与耗时：行内停止按钮点名目标，状态与耗时各归其位；
   缺耗时明确写「耗时未提供」，不再让孤零零的「未提供」出现在两处；未核验态
   不伪装成待办图形。
2. 单一 TaskLogDrawer：任务记录页始终复用同一个实例；运行区与历史区各有标题。
3. 分页区分空与不可读：空页仍有更早游标时保留「继续载入」的说明与入口；读取
   失败保留已加载行并显示错误与重试，重试继续读更早一页，不把错误伪装成空。
4. 通知回跳依身份和选择回执，销毁后没有迟到 UI：点击携带保存的会话身份，
   选择回执不是真时明确失败；面板销毁后的迟到终态不占位、不通知、不抛异常。
"""

from __future__ import annotations

import os
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402

pytest.importorskip("PySide6")

from PySide6.QtCore import QCoreApplication, QEvent  # noqa: E402
from PySide6.QtWidgets import QApplication, QWidget  # noqa: E402
import shiboken6  # noqa: E402

from pet.assistant import jobs as jobs_mod  # noqa: E402
from pet.assistant import jobs_ui  # noqa: E402
from pet.assistant import notify as notify_mod  # noqa: E402
from pet.assistant import task_log as task_log_mod  # noqa: E402
from pet.assistant.harness_records import (  # noqa: E402
    RecordBatch,
    RecordPage,
    RecordRow,
    RecordTool,
)
from pet.assistant.panel import AssistantPanel  # noqa: E402
from pet.assistant.status_glyph import StatusGlyph  # noqa: E402
from pet.assistant.task_log import TaskLogDrawer, _TaskRow  # noqa: E402
from pet.chat.agent_timeline import TimelineDay, TimelineTask, TimelineTool  # noqa: E402
from pet.config import Config  # noqa: E402
from tests.test_assistant_panel import _FakeService, _pump_deferred  # noqa: E402

app = QApplication.instance() or QApplication([])


def _wait(predicate, timeout=10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        app.processEvents()
        if predicate():
            return True
        time.sleep(0.005)
    return predicate()


def _now():
    return datetime.now().astimezone()


# ---------------------------------------------------------------------------
# 1. 停止对象、任务状态与耗时
# ---------------------------------------------------------------------------

def _install_day(monkeypatch, tasks):
    monkeypatch.setattr(task_log_mod, "load_day", lambda *a, **k: TimelineDay(
        day=_now().date(), tasks=tuple(tasks)))


def test_missing_duration_is_named_as_duration_and_not_bare_unsupported(tmp_path, monkeypatch):
    task = TimelineTask(
        kind="turn", started=_now(), title="老记录",
        tools=(TimelineTool(name="fs_read", ok=True, duration_ms=0.0,
                            duration_provided=False),),
        total_ms=0.0, total_provided=False)
    _install_day(monkeypatch, (task,))
    drawer = TaskLogDrawer(Config(base=tmp_path))
    try:
        drawer.refresh()
        row = drawer.row_widgets()[0]
        assert row.duration_label.text() == "耗时未提供", row.duration_label.text()
        assert "耗时未提供" in row.detail_label.text(), row.detail_label.text()
        assert "未提供" not in row.detail_label.text().replace("耗时未提供", ""), (
            row.detail_label.text())
    finally:
        drawer.deleteLater()


def test_history_section_and_running_section_have_their_own_titles(tmp_path, monkeypatch):
    job = SimpleNamespace(
        job_id="j-1", session_id="s-1", owner="o-1", kind="turn",
        title="整理下载目录", status=jobs_mod.STATUS_RUNNING, progress=None,
        note="正在读文件", summary="", error="", cancel_reason="", turn_id="t-1",
        created_at=1.0, started_at=time.time() - 5, ended_at=None)
    task = TimelineTask(kind="turn", started=_now(), title="上一轮任务",
                        tools=(TimelineTool(name="fs_read", ok=True, duration_ms=1500.0,
                                            duration_provided=True),))
    _install_day(monkeypatch, (task,))
    drawer = TaskLogDrawer(Config(base=tmp_path), jobs_provider=lambda: (job,))
    try:
        drawer.refresh()
        assert drawer.job_strip.head_text().startswith(jobs_ui.HEAD_PREFIX)
        assert drawer.history_head.text().startswith(task_log_mod.HISTORY_HEAD_PREFIX), (
            drawer.history_head.text())
        assert "1" in drawer.history_head.text(), drawer.history_head.text()
        assert drawer.history_head.text() != drawer.job_strip.head_text()
    finally:
        drawer.deleteLater()


def test_row_stop_states_its_target_and_status_stays_a_separate_field():
    job = SimpleNamespace(
        job_id="j-1", session_id="s-1", owner="o-1", kind="turn",
        title="把 20 个文件里的日期改掉", status=jobs_mod.STATUS_RUNNING,
        progress=None, note="正在改第 3 个", summary="", error="",
        cancel_reason="", turn_id="t-1", created_at=1.0, started_at=time.time(),
        ended_at=None)
    strip = jobs_ui.JobsStrip(stop=lambda job_id: True)
    try:
        strip.apply((job,))
        row = strip._rows[0]
        assert row.stop_button.text() == jobs_ui.STOP_TEXT == "停止任务"
        assert "把 20 个文件里的日期改掉" in row.stop_button.toolTip()
        assert "把 20 个文件里的日期改掉" in row.stop_button.accessibleName()
        assert row.state_label.text() == "进行中"
        assert "进行中" in row.row_text()
        assert "进行中" not in row.meta_label.text()
    finally:
        strip.deleteLater()


def test_a_neutral_terminal_is_not_drawn_as_pending():
    task = SimpleNamespace(
        kind="turn", started=_now(), title="已答复未核验", tools=(),
        total_ms=0.0, total_provided=True, total_complete=True,
        outcome_kind="neutral", outcome_text="已答复，未独立核验。",
        session_id="session:a", turn_id="turn:a", unmatched_results=0,
        omitted_operation_events=0, truncated_turn=False)
    row = _TaskRow()
    try:
        row.bind(task)
        row.materialize()
        glyph = row.findChild(StatusGlyph)
        assert glyph is not None
        assert glyph.state() != "pending", "未核验不是待办"
        assert glyph.state() != "done", "未核验不许画成完成"
        assert glyph.state() != "failed", "未核验不是失败"
        assert "未独立核验" in glyph.accessibleName()
    finally:
        row.deleteLater()


# ---------------------------------------------------------------------------
# 2. 单一 TaskLogDrawer
# ---------------------------------------------------------------------------

def test_the_panel_owns_exactly_one_task_log_drawer_and_reuses_it(tmp_path):
    panel = AssistantPanel(Config(base=tmp_path), service=_FakeService())
    try:
        panel.show()
        panel.open_task_log()
        app.processEvents()
        drawer = panel.task_log_drawer
        assert drawer is not None
        assert len(panel.findChildren(TaskLogDrawer)) == 1
        panel.back_to_conversation()
        panel.open_task_log_for_session("session:missing")
        app.processEvents()
        assert panel.task_log_drawer is drawer
        assert len(panel.findChildren(TaskLogDrawer)) == 1
        panel.open_task_log()
        app.processEvents()
        assert panel.task_log_drawer is drawer
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


# ---------------------------------------------------------------------------
# 3. 分页区分空与不可读
# ---------------------------------------------------------------------------

class _Transcript:
    def is_current(self):
        return True


def _record_row(turn_id, title, *, minutes=0, duration_ms=1500):
    return RecordRow(
        session_id="session:a", turn_id=turn_id,
        started=datetime.now(timezone.utc) - timedelta(minutes=minutes),
        title=title,
        tools=(RecordTool("fs.read", "succeeded", duration_ms),),
        terminal="completed", outcome_kind="done", outcome_text="完成",
        truncated_turn=False, event_count=1, omitted_operation_events=0)


def _batch(rows, *, before=None, event_count=1):
    page = RecordPage(_Transcript(), before, event_count, tuple(rows), "会话 A")
    meta = SimpleNamespace(session_id="session:a", title="会话 A")
    return RecordBatch("session:a", (meta,), page)


def test_an_empty_page_with_an_earlier_cursor_keeps_the_continue_entry(tmp_path):
    def provider(session, previous, cancel, watch):
        return _batch((), before=4, event_count=0)

    drawer = TaskLogDrawer(
        type("Config", (), {"dir": tmp_path})(), records_provider=lambda: provider)
    try:
        drawer.show()
        drawer.focus_session("session:a")
        assert _wait(lambda: not drawer.is_loading())
        assert drawer.error_label.isHidden()
        assert drawer.focus_empty() is True
        assert "可展示的任务" in drawer.empty_title.text(), drawer.empty_title.text()
        assert "继续" in drawer.empty_label.text(), drawer.empty_label.text()
        assert drawer.older_btn.isEnabled() and not drawer.older_btn.isHidden()
    finally:
        drawer.deleteLater()
        _pump_deferred()


def test_an_older_page_failure_keeps_loaded_rows_and_retries_the_older_cursor(tmp_path):
    older_row = _record_row("turn:1", "更早的一轮", minutes=10)
    first_row = _record_row("turn:2", "最新一轮", minutes=0)
    calls = []
    failed_once = []

    def provider(session, previous, cancel, watch):
        calls.append(previous)
        if previous is None:
            return _batch((first_row,), before=7)
        if not failed_once:
            failed_once.append(True)
            return RecordBatch("session:a", (), None, error=OSError("older page failed"))
        return _batch((older_row,), before=None)

    drawer = TaskLogDrawer(
        type("Config", (), {"dir": tmp_path})(), records_provider=lambda: provider)
    try:
        drawer.show()
        drawer.focus_session("session:a")
        assert _wait(lambda: not drawer.is_loading() and len(drawer.harness_rows()) == 1)
        assert calls[-1] is None
        drawer.older_btn.click()
        assert _wait(lambda: not drawer.is_loading())
        # 读取更早一页失败：已加载的行不许被清成空页，也不能假装是空数据。
        assert len(drawer.harness_rows()) == 1
        assert drawer.labels() and "最新一轮" in drawer.labels()[0]
        assert not drawer.error_label.isHidden()
        assert not drawer.error_retry.isHidden()
        assert not drawer.empty_hint_visible()
        drawer.error_retry.click()
        assert _wait(lambda: not drawer.is_loading() and len(drawer.harness_rows()) == 2)
        assert calls[-1] is not None, "重试要继续读更早一页（沿用上一页游标）"
        labels = drawer.labels()
        assert any("最新一轮" in line for line in labels), labels
        assert any("更早的一轮" in line for line in labels), labels
        assert drawer.error_label.isHidden()
    finally:
        drawer.deleteLater()
        _pump_deferred()


def test_unreadable_is_not_dressed_as_empty(tmp_path):
    def provider(session, previous, cancel, watch):
        raise OSError("read failed")

    drawer = TaskLogDrawer(
        type("Config", (), {"dir": tmp_path})(), records_provider=lambda: provider)
    try:
        drawer.show()
        drawer.focus_session("session:a")
        assert _wait(lambda: not drawer.is_loading())
        assert not drawer.error_label.isHidden()
        assert not drawer.error_retry.isHidden()
        assert not drawer.empty_hint_visible()
        assert drawer.harness_rows() == ()
    finally:
        drawer.deleteLater()
        _pump_deferred()


# ---------------------------------------------------------------------------
# 4. 通知回跳身份/选择回执与销毁后的迟到 UI
# ---------------------------------------------------------------------------

class _NoticePanel(QWidget, notify_mod.DeliveryNoticeMixin):
    def __init__(self, config, notifier, reveal):
        super().__init__()
        self.config = config
        self._bind_delivery_notice(notifier, reveal)
        self._quiet_now = lambda: False


def _destroy(widget):
    widget.deleteLater()
    QCoreApplication.sendPostedEvents(widget, QEvent.Type.DeferredDelete)
    app.processEvents()
    assert not shiboken6.isValid(widget)


def test_a_destroyed_panel_takes_no_late_notice_and_logs_no_ui_error(tmp_path, caplog):
    sent = []
    panel = _NoticePanel(
        Config(base=tmp_path),
        lambda title, body, **kw: sent.append((title, body, kw)),
        lambda session_id: True)
    try:
        panel.show()
        panel.hide()
        _destroy(panel)
        panel._notify_confirmed_terminal(
            session_id="session:gone", turn_id="turn:1",
            outcome="completed", code="")
        assert sent == []
        assert len(panel._delivery_notices) == 0, "销毁后的迟到回调不占回合名额"
        assert "后台交付通知发射失败" not in caplog.text
        assert "already deleted" not in caplog.text
    finally:
        if shiboken6.isValid(panel):
            panel.deleteLater()
            _pump_deferred()


def test_notice_click_uses_the_saved_identity_and_checks_the_selection_receipt(tmp_path, caplog):
    calls = []
    panel = _NoticePanel(
        Config(base=tmp_path), None,
        lambda session_id: calls.append(session_id) or False)
    try:
        click = panel._notice_click("session:saved", "turn:1")
        assert clickable(click)
        assert click() is False, "没有选择回执不许报成功"
        assert calls == ["session:saved"], "回跳必须用保存的会话身份"
        assert "回执" in caplog.text or "没有切换" in caplog.text
    finally:
        panel.deleteLater()
        _pump_deferred()


def clickable(callback):
    return callable(callback)


def test_a_notice_click_survives_the_original_panel_and_reopens_its_saved_session(tmp_path):
    calls = []
    panel = _NoticePanel(
        Config(base=tmp_path), None,
        lambda session_id: calls.append(session_id) or True)
    click = panel._notice_click("session:saved", "turn:2")
    _destroy(panel)
    assert clickable(click)
    assert click() is True
    assert calls == ["session:saved"]
