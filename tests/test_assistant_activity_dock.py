# -*- coding: utf-8 -*-
"""对话栏上方活动坞：运行控件不伪装成消息，也不各自散落。"""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402

pytest.importorskip("PySide6")

from PySide6.QtWidgets import QApplication, QFrame  # noqa: E402

from tests.test_assistant_panel import _panel, _pump_deferred  # noqa: E402


app = QApplication.instance() or QApplication([])


def test_live_surfaces_share_one_dock_above_the_composer(tmp_path):
    panel, _service, _config = _panel(tmp_path)
    try:
        panel.show()
        app.processEvents()
        dock = panel.activity_dock
        assert dock.objectName() == "assistant-activity-dock"
        assert dock.parentWidget().objectName() == "assistant-bottom"
        assert dock.isHidden(), "没有运行事实时，活动坞一个像素都不占"

        panel.todo_view.apply([
            {"text": "读取项目笔记", "status": "done"},
            {"text": "整理待办", "status": "in_progress"},
            {"text": "写回项目笔记", "status": "pending"},
        ])
        app.processEvents()
        assert panel.todo_view.parentWidget() is dock
        assert dock.isVisibleTo(panel)
        assert dock.mapTo(panel, dock.rect().topLeft()).y() < panel.composer.mapTo(
            panel, panel.composer.rect().topLeft()).y()
        assert not panel.conversation_body.isAncestorOf(panel.todo_view)

        child = QFrame()
        dock.set_widget("subtasks", child)
        app.processEvents()
        assert child.parentWidget() is dock
        assert dock.layout().indexOf(child) > dock.layout().indexOf(panel.todo_view)
        dock.remove_widget("subtasks")
        child.deleteLater()
        panel.todo_view.apply([])
        app.processEvents()
        assert dock.isHidden(), "最后一项运行事实消失后，空壳也要收掉"
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_a_slot_that_turns_visible_while_the_dock_is_collapsed_reopens_it(tmp_path):
    """坞收着的时候那一格变可见，坞必须自己重新出现。

    Qt 只在控件**真的映射**时才发 `Show`/`Hide`；父级自己还藏着时只发
    `ShowToParent`/`HideToParent`（见 `tests/test_assistant_activity_dock.py` 的探针与
    `activity_dock` 里那句注释）。待办从空到有正是这个顺序：坞先为空格藏着，
    `PlanTodoView.apply()` 之后才 `setVisible(True)`；只听 `Show` 的话坞永远不回来。
    """
    panel, _service, _config = _panel(tmp_path)
    try:
        panel.show()
        app.processEvents()
        dock = panel.activity_dock
        assert dock.isHidden()
        panel.todo_view.apply([{"text": "读一遍验收清单", "status": "pending"}])
        app.processEvents()
        assert dock.isVisibleTo(panel), "待办出现了，坞却还收着"
        assert panel.todo_view.isVisibleTo(panel)
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_a_slot_shown_before_the_window_is_visible_still_opens_the_dock(tmp_path):
    """磁盘上早就有账本、面板后打开：这一格的可见性先落，窗口之后才显示。"""
    panel, _service, _config = _panel(tmp_path)
    try:
        dock = panel.activity_dock
        slot = QFrame()
        dock.set_widget("subtasks", slot)
        slot.hide()
        app.processEvents()
        slot.show()
        app.processEvents()
        assert not panel.isVisible()
        panel.show()
        app.processEvents()
        assert dock.isVisibleTo(panel), "窗口显示后，早就在的那一格没有把坞带出来"
        assert slot.isVisibleTo(panel)
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_hiding_one_slot_keeps_the_dock_and_removing_the_last_one_collapses_it(tmp_path):
    """两块事实：收掉一块坞还在，收掉最后一块（或摘掉最后一块）空壳一起收。"""
    panel, _service, _config = _panel(tmp_path)
    try:
        panel.show()
        app.processEvents()
        dock = panel.activity_dock
        first = QFrame()
        second = QFrame()
        dock.set_widget("subtasks", first)
        dock.set_widget("background", second)
        app.processEvents()
        assert dock.isVisibleTo(panel)

        first.hide()
        app.processEvents()
        assert dock.isVisibleTo(panel), "还剩一块事实，坞不该收"

        second.hide()
        app.processEvents()
        assert dock.isHidden(), "两块都收了，空壳要一起收"

        second.show()
        app.processEvents()
        assert dock.isVisibleTo(panel), "那一格回来了，坞也要回来"

        dock.remove_widget("subtasks")
        dock.remove_widget("background")
        first.deleteLater()
        second.deleteLater()
        app.processEvents()
        assert dock.isHidden(), "槽位全摘掉之后坞不许留空壳"
        assert dock.layout().indexOf(first) == -1 and dock.layout().indexOf(second) == -1
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_the_empty_state_shows_a_small_impression_mark(tmp_path):
    panel, _service, _config = _panel(tmp_path)
    try:
        panel.show()
        app.processEvents()
        empty = panel.empty_state
        assert empty.sigil.isVisibleTo(empty), "生成图形建了却藏着，空态就没有主视觉"
        assert empty.sigil.clock() is panel.thought_clock
        assert empty.sigil.mapTo(empty, empty.sigil.rect().topLeft()).x() == empty.title.mapTo(
            empty, empty.title.rect().topLeft()).x(), "印记与标题共用一条安静的内容轴"
        assert empty.sigil.height() <= 96, "空态装饰不能重新成为大主角"
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()
