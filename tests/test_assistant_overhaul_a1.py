# -*- coding: utf-8 -*-
"""UI 专项 A1：进度 / 后台 / 子任务 / 鱼群的真实计数、折叠保留与切换清理。

判据分五组：

1. 进度、后台、子任务、鱼群都按**全部真实条目**计数，不把没画出来的行算漏，
   失败 / 排队 / 中止各有各的数；
2. 折叠时保留对象、当前动作和待处理状态：当前进度写进行中项，后台服务写命令与状态，
   子任务/鱼群写当前角色（或任务名）与它正在做的动作；折叠的行也保留最近一步；
3. 展开日志与刷新不重建任务行：同一服务/子任务的新事实落在原控件上，展开态与
   明细不被重画吃掉；
4. 切会话 / 换批次不留旧控件：槽位替换、移除、清空，以及面板换批后旧行脱离父级；
   旧控件不会叠在新内容上；
5. 停止对象明确：单停点名这一条（后台命令 / 子任务名），整批点名数量与目标；
   后台动作仍按原 taskId + revision 发出，票据与原归属不变。
"""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402

pytest.importorskip("PySide6")

from PySide6.QtWidgets import QApplication, QFrame, QLabel, QVBoxLayout, QWidget  # noqa: E402

from pet.assistant import plan as plan_mod  # noqa: E402
from pet.assistant import task_tree  # noqa: E402
from pet.assistant import theme  # noqa: E402
from pet.assistant.activity_dock import ActivityDock  # noqa: E402
from pet.assistant.background_view import BackgroundServicesPanel  # noqa: E402
from pet.assistant.task_tree_view import SubtaskPanel  # noqa: E402
from pet.harness_client.client import BackgroundService  # noqa: E402
from tests.test_assistant_background_view import _service_wire  # noqa: E402

app = QApplication.instance() or QApplication([])

SIZES = ((860, 580), (940, 680), (1440, 900))


def _settle() -> None:
    for _ in range(4):
        app.processEvents()


def _service(task_id="bg-1", **overrides) -> BackgroundService:
    payload = _service_wire(taskId=task_id, **overrides)
    return BackgroundService.from_wire(payload)


def _child(task_id, status="running", *, role="力工肥鱼", note="", order=0,
           requests=3, detached=False):
    return task_tree.ChildRow(
        task_id=task_id, status=status, requests=requests, wall_clock_ms=600_000,
        tool_time_ms=300_000, role_id="executor" if role else "",
        role_name=role, role_kind="executor" if role else "", model_id="work-model",
        progress_note=note, progress_at=1_700_000_000_000 if note else 0,
        order=order, detached=detached)


def _host(widget):
    host = QWidget()
    layout = QVBoxLayout(host)
    layout.addWidget(widget)
    layout.addStretch(1)
    host.setStyleSheet(theme.stylesheet({}))
    return host


# ---------------------------------------------------------------------------
# 1. 真实计数
# ---------------------------------------------------------------------------

def test_background_counts_running_failed_stopped_and_done_separately():
    card = BackgroundServicesPanel()
    host = _host(card)
    host.resize(760, 400)
    host.show()
    try:
        card.show_services([
            _service("bg-run"),
            _service("bg-fail", state="exited", exitCode=2, program="bad.exe", args=[]),
            _service("bg-stop", state="stopped"),
            _service("bg-done", state="exited", exitCode=0, program="true", args=[]),
        ])
        counts = card.status_counts()
        assert counts == {"total": 4, "running": 1, "failed": 1,
                          "stopped": 1, "done": 1}, counts
        meta = card.header_meta()
        assert meta.startswith("4 个")
        assert "1 个失败" in meta and "1 个在跑" in meta
        assert "1 个已停" in meta and "1 个已退出" in meta, meta
        assert card.header_state() == "running", "在跑优先于失败（同一批仍在运行）"
        # 折叠面板仍保留当前对象与当前动作（先看在跑的）。
        card.header.click()
        _settle()
        assert card.header.current_text() == "python -m http.server · 进行中"
        visible = "\n".join(label.text() for label in card.findChildren(QLabel)
                            if label.isVisible() and label.text())
        assert "python -m http.server" in visible
        assert "进行中" in visible
        assert all(not row.isVisible() for row in card.row_widgets())
    finally:
        host.close()
        card.deleteLater()


def test_fish_queue_and_partial_failure_counts_are_real_and_not_inferred():
    rows = (
        _child("task:1", "running", role="力工肥鱼", note="读完了 3 份材料", order=0),
        _child("task:2", "queued", role="审核肥鱼", order=1),
        _child("task:3", "failed", role="润色肥鱼", order=2),
        _child("task:4", "committed", role="力工肥鱼", order=3),
    )
    panel = SubtaskPanel()
    try:
        panel.show_rows(rows)
        counts = panel.status_counts()
        assert counts == {"total": 4, "running": 1, "queued": 1, "failed": 1,
                          "unreported": 0, "done": 1, "stopped": 0}, counts
        meta = panel.header_meta()
        assert meta.startswith("4 个")
        assert "1 个没做成" in meta and "1 个在跑" in meta and "1 个待开始" in meta, meta
        assert panel.header_title() == "鱼群"
        # 折叠保留对象与当前动作：优先展示正在跑的那只鱼和它上报的最近一步。
        current = panel.header.current_text()
        assert "力工肥鱼" in current and "读完了 3 份材料" in current, current
        # 排队与失败的行在折叠时也保留各自的状态。
        widgets = panel.row_widgets()
        assert [widget.state_text() for widget in widgets[1:3]] == ["待开始", "失败"]
        assert widgets[0].state_text() == "读完了 3 份材料"
        # 展开列表后标题当前项让位给行；再收起又回来。
        panel.header.click()
        assert panel.header.current_text() == ""
        panel.header.click()
        assert "力工肥鱼" in panel.header.current_text()
    finally:
        panel.deleteLater()


def test_stopped_subtasks_are_counted_not_silently_dropped():
    rows = (
        _child("task:1", "cancelled", role="力工肥鱼", order=0),
        _child("task:2", "running", role="力工肥鱼", order=1),
    )
    panel = SubtaskPanel()
    try:
        panel.show_rows(rows)
        meta = panel.header_meta()
        assert "1 个已停" in meta, meta
        assert "1 个在跑" in meta, meta
        assert panel.status_counts()["stopped"] == 1
    finally:
        panel.deleteLater()


# ---------------------------------------------------------------------------
# 2. 折叠保留对象、当前动作与待处理状态
# ---------------------------------------------------------------------------

def test_collapsed_background_and_subtask_rows_keep_current_action():
    service = _service("bg-1")
    card = BackgroundServicesPanel()
    card.show_services([service])
    row, = card.row_widgets()
    assert row.text_label.text() == "python -m http.server"
    assert row.state_text() == "进行中"
    assert row.stop_button.isVisible()
    # 折叠明细后对象与当前动作仍在行上；展开明细也不把任务行换掉。
    row.toggle()
    assert row.text_label.text() == "python -m http.server"
    assert row.state_text() == "进行中"
    card.deleteLater()

    panel = SubtaskPanel()
    panel.show_rows((_child("task:1", "running", role="力工肥鱼",
                            note="正在写第 2 节"),))
    widget = panel.row_widgets()[0]
    assert widget.text_label.text() == "力工肥鱼"
    assert widget.state_text() == "正在写第 2 节"
    panel.deleteLater()


# ---------------------------------------------------------------------------
# 3. 展开日志与刷新不重建任务
# ---------------------------------------------------------------------------

def test_background_refresh_and_expanded_log_keep_the_same_row_widget():
    card = BackgroundServicesPanel()
    host = _host(card)
    try:
        card.show_services([_service("bg-1", revision=1)])
        row = card.row_widgets()[0]
        row.toggle()
        assert row.is_expanded()
        assert "serving" in row.log.toPlainText()
        before_log = row.log.toPlainText()
        updated = _service(
            "bg-1", revision=2,
            stdout=dict(_service_wire()["stdout"], text="serving\nline 2\n"),
        )
        card.show_services([updated])
        _settle()
        assert card.row_widgets()[0] is row, "刷新/展开日志不许重建任务行"
        assert row.is_expanded(), "刷新不许把用户展开的日志收走"
        assert row.service().revision == 2
        assert before_log in row.log.toPlainText()
        assert "line 2" in row.log.toPlainText()
        assert len(card.row_widgets()) == 1
    finally:
        host.close()
        card.deleteLater()


def test_subtask_refresh_keeps_expanded_row_and_detail_without_rebuild():
    panel = SubtaskPanel()
    try:
        rows = (
            _child("task:1", "running", role="力工肥鱼", note="正在读笔记", order=0),
            _child("task:2", "queued", role="审核肥鱼", order=1),
        )
        panel.show_rows(rows)
        panel.header.click()
        first = panel.row_widgets()[0]
        first.toggle()
        _settle()
        assert first.is_expanded()
        assert "最近一步：正在读笔记" in first.detail_text()

        updated = (
            _child("task:1", "running", role="力工肥鱼", note="正在写结论", order=0),
            _child("task:2", "queued", role="审核肥鱼", order=1),
        )
        panel.show_rows(updated)
        _settle()
        assert panel.row_widgets()[0] is first, "同一 child 的新事实落在原控件上"
        assert first.is_expanded(), "刷新不许把用户展开的明细收走"
        assert "最近一步：正在写结论" in first.detail_text()
        assert len(panel.row_widgets()) == 2
    finally:
        panel.deleteLater()


# ---------------------------------------------------------------------------
# 4. 切会话 / 换批次不留旧控件
# ---------------------------------------------------------------------------

def test_activity_dock_replaces_and_removes_slots_without_leaving_stale_children():
    dock = ActivityDock()
    dock.show()
    old = QFrame()
    old.setObjectName("a1-old-slot")
    old_child = QLabel("旧会话的控件", old)
    new = QFrame()
    new.setObjectName("a1-new-slot")
    try:
        dock.set_widget("subtasks", old)
        dock.set_widget("background", new)
        _settle()
        assert dock.isVisible() and old.parentWidget() is dock and new.parentWidget() is dock

        replacement = QFrame()
        replacement.setObjectName("a1-replacement")
        old.setObjectName("a1-old-slot")
        dock.set_widget("subtasks", replacement)
        _settle()
        assert old.parentWidget() is None, "被替换的旧控件必须脱离坞"
        assert old.isHidden(), "被替换的旧控件不许留在屏上"
        assert dock.layout().indexOf(old) == -1
        assert dock.layout().indexOf(replacement) >= 0
        assert replacement.parentWidget() is dock
        assert not old_child.isVisible()

        dock.remove_widget("subtasks")
        _settle()
        assert replacement.parentWidget() is None and replacement.isHidden()
        assert dock.isVisible(), "还剩 background 一格，坞不该收"

        dock.clear()
        _settle()
        assert new.parentWidget() is None and new.isHidden()
        assert dock.isHidden(), "切会话清空所有槽位后坞收起"
        assert dock.layout().count() == 0
    finally:
        for widget in (old, new, dock.findChild(QFrame, "a1-replacement")):
            if widget is not None:
                widget.deleteLater()
        dock.deleteLater()


def test_panels_drop_stale_rows_when_the_batch_or_session_changes():
    card = BackgroundServicesPanel()
    host = _host(card)
    try:
        card.show_services([_service("bg-A", program="old.exe", args=[])])
        old_row = card.row_widgets()[0]
        card.show_services([_service("bg-B", program="new.exe", args=[])])
        _settle()
        assert card.row_widgets()[0] is not old_row
        assert old_row.parentWidget() is None, "换批次后旧后台行必须脱离父级"
        assert card.row_widgets()[0].task_id() == "bg-B"
        assert "new.exe" in card.row_widgets()[0].text_label.text()
        card.show_services(())
        _settle()
        assert card.row_widgets() == ()
        assert card.isHidden(), "没有服务时后台块不留空壳"
    finally:
        host.close()
        card.deleteLater()

    panel = SubtaskPanel()
    try:
        panel.show_rows((_child("task:A", "running", role="力工肥鱼", order=0),))
        old_widget = panel.row_widgets()[0]
        panel.show_rows((_child("task:B", "queued", role="审核肥鱼", order=0),))
        _settle()
        assert panel.row_widgets()[0] is not old_widget
        assert old_widget.parentWidget() is None
        assert panel.row_widgets()[0].task_id() == "task:B"
        assert panel.header_title() == "鱼群"
        panel.show_rows(())
        _settle()
        assert panel.row_widgets() == ()
        assert panel.isHidden(), "空批次不留旧子任务控件"
    finally:
        panel.deleteLater()


# ---------------------------------------------------------------------------
# 5. 停止对象明确 + 后台动作仍带原 taskId / revision
# ---------------------------------------------------------------------------

def test_stop_buttons_name_their_target_and_keep_the_background_ticket():
    card = BackgroundServicesPanel()
    host = _host(card)
    try:
        card.show_services([
            _service("bg-1", revision=7, program="python", args=["-m", "http.server"]),
            _service("bg-2", state="exited", exitCode=2, program="bad.exe", args=[]),
        ])
        row = card.row_widgets()[0]
        assert row.stop_button.text() == "停止"
        assert "python -m http.server" in row.stop_button.toolTip()
        assert "只停这一个后台服务" in row.stop_button.toolTip()
        assert "python -m http.server" in row.stop_button.accessibleName()

        stopped: list = []
        retained: list = []
        card.stopRequested.connect(lambda *args: stopped.append(args))
        card.retainRequested.connect(lambda *args: retained.append(args))
        row.stop_button.click()
        assert stopped == [], "第一次点击只是武装确认，不是停止"
        row.stop_button.click()
        assert stopped == [("bg-1", 7)], "停止仍带原 taskId 与读到的 revision"
        row.request_retain()
        assert retained == [("bg-1", 7)], "保留仍带原 taskId 与读到的 revision"
        failed_row = card.row_widgets()[1]
        assert not failed_row.stop_button.isVisibleTo(failed_row), "已结束的服务没有可停的东西"
        assert not failed_row.stop_button.isVisibleTo(failed_row)
        assert "异常退出" in failed_row.state_text()
    finally:
        host.close()
        card.deleteLater()


def test_single_and_batch_subtask_stops_name_the_objects():
    panel = SubtaskPanel()
    tools = [
        {"tool_name": "task.spawn", "summary":
         "child task:1 is spawned (3 request(s) reserved, 600000 ms wall clock, "
         "300000 ms tool time)", "outcome": "succeeded", "operation_id": "op-1",
         "turn_id": "turn:t1", "target": "整理待办"},
        {"tool_name": "task.spawn", "summary":
         "child task:2 is spawned (3 request(s) reserved, 600000 ms wall clock, "
         "300000 ms tool time)", "outcome": "succeeded", "operation_id": "op-2",
         "turn_id": "turn:t1", "target": "核对日期"},
    ]
    try:
        panel.bind_task_names(tools)
        panel.show_rows((
            _child("task:1", "running", role="", order=0),
            _child("task:2", "queued", role="", order=1),
        ))
        panel.header.click()
        row1, row2 = panel.row_widgets()
        assert "整理待办" in row1.cancel_button.toolTip()
        assert "整理待办" in row1.cancel_button.accessibleName()
        assert "核对日期" in row2.cancel_button.toolTip()
        assert row1.cancel_button.text() == "停止"
        tooltip = panel.stop_all_button.toolTip()
        assert "2 个" in tooltip and "整理待办" in tooltip and "核对日期" in tooltip
        accessible = panel.stop_all_button.accessibleName()
        assert "2 个" in accessible and "整理待办" in accessible
        assert panel.stop_all_button.text() == "全部停止"
    finally:
        panel.deleteLater()


# ---------------------------------------------------------------------------
# 6. 三尺寸不裁切（offscreen）
# ---------------------------------------------------------------------------
