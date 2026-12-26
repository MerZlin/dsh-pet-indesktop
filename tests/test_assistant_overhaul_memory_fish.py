# -*- coding: utf-8 -*-
"""UI 专项 R 批次：记忆页与鱼群设置页的行为 / 键盘焦点回归。"""
from __future__ import annotations

import copy
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402

pytest.importorskip("PySide6")

from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from pet.assistant import fish_catalog, settings_copy  # noqa: E402
from pet.assistant.ai_settings_client import (  # noqa: E402
    PAGE_MODELS,
    AiSettingsClient,
)
from pet.assistant.fish_settings import FishSettingsWidget  # noqa: E402
from tests.test_assistant_fish_settings import StoreConnection, _document  # noqa: E402
from tests.test_assistant_memory_page_mutation import _FakeMemoryStore, _entry  # noqa: E402

app = QApplication.instance() or QApplication([])


def _pump(times: int = 6) -> None:
    for _ in range(times):
        app.processEvents()


def _wait_memory(widget, budget: float = 5.0) -> None:
    assert widget.wait_for_idle(budget), widget.pending_text()
    _pump()


# ---------------------------------------------------------------- 记忆页

def _memory_widget(entries):
    from pet.assistant import memory_page

    store = _FakeMemoryStore(entries)
    widget = memory_page.MemoryWidget(memory_page.MemoryPage(store))
    _wait_memory(widget)
    widget.widget.resize(720, 700)
    widget.widget.show()
    _pump()
    return widget, store


def test_memory_body_is_first_and_long_text_wraps_in_full():
    from pet.assistant import theme

    long_text = "这是一条很长的记忆正文，" * 8
    widget, _store = _memory_widget([_entry("mem:long", text=long_text)])
    try:
        row = widget.rows_list.row_widget(0)
        assert row.text_label.font().pixelSize() == theme.BODY_PX
        assert row.meta_label.font().pixelSize() == theme.AUX_PX
        assert row.text_label.mapTo(row, row.text_label.rect().topLeft()).y() < (
            row.meta_label.mapTo(row, row.meta_label.rect().topLeft()).y())
        assert row.text_label.text() == long_text
        needed = row.text_label.heightForWidth(row.text_label.width())
        assert row.text_label.height() >= needed
        assert row.height() >= row.heightForWidth(row.width())
    finally:
        widget.widget.deleteLater()


def test_memory_body_font_survives_host_generic_label_rule():
    from PySide6.QtWidgets import QWidget
    from pet.assistant import memory_page

    class _Host(QWidget):
        pass

    host = _Host()
    host.setObjectName("assistant-settings-host")
    host.setStyleSheet("QWidget#assistant-settings-host QLabel { font-size: 13px; }")
    store = _FakeMemoryStore([_entry("mem:1", text="正文要压过宿主泛化字号")])
    widget = memory_page.MemoryWidget(memory_page.MemoryPage(store), parent=host)
    _wait_memory(widget)
    host.resize(720, 600)
    host.show()
    _pump()
    try:
        row = widget.rows_list.row_widget(0)
        assert row.text_label.font().pixelSize() == 16
        assert row.meta_label.font().pixelSize() == 13
        assert row.text_label.font().weight() == row.text_label.font().Weight.Medium
    finally:
        host.deleteLater()


def test_search_no_result_keeps_focus_and_escape_clears_the_query():
    widget, _store = _memory_widget([_entry("mem:1", text="pytest 跑测试")])
    try:
        widget.search.setFocus()
        widget.search.setText("不会命中的词")
        _pump()
        assert not widget.empty_label.isHidden()
        assert "只在已加载" in widget.empty_label.text()
        assert app.focusWidget() is widget.search
        assert not widget.rows_list.isVisible()

        QTest.keyClick(widget.search, Qt.Key.Key_Escape)
        _pump()
        assert widget.page.query() == ""
        assert widget.search.text() == ""
        assert app.focusWidget() is widget.search
        assert widget.rows_list.isVisible()
        assert widget.rows_list.count() == 1
    finally:
        widget.widget.deleteLater()


def test_delete_keeps_focus_in_recycle_and_restore_returns_to_live_row():
    widget, _store = _memory_widget([
        _entry("mem:1", text="第一条"),
        _entry("mem:2", text="第二条"),
    ])
    try:
        row = widget.rows_list.row_for("mem:1")
        assert row is not None and row.action_button is not None
        row.action_button.setFocus()
        _pump()
        row.action_button.click()
        _wait_memory(widget)
        disclosure = widget.trash_group.disclosure
        assert app.focusWidget() is disclosure, (
            "移入回收站后焦点丢了：",
            getattr(app.focusWidget(), "objectName", lambda: None)())
        assert not widget.undo_bar.isHidden()

        widget.trash_group.set_detail_open(True)
        _pump()
        restore = widget.trash_list.row_for("mem:1").action_button
        restore.setFocus()
        _pump()
        restore.click()
        _wait_memory(widget)
        live = widget.rows_list.row_for("mem:1").action_button
        assert app.focusWidget() is live, (
            "恢复后焦点没有回到主列表那一行：",
            getattr(app.focusWidget(), "objectName", lambda: None)())
    finally:
        widget.widget.deleteLater()


def test_delete_with_recycle_open_focuses_restore_action_directly():
    widget, _store = _memory_widget([
        _entry("mem:1", text="第一条"),
        _entry("mem:2", text="第二条"),
        _entry("mem:9", text="早先删掉的一条", status="archived",
               retainUntil="2026-12-30T00:00:00.000Z"),
    ])
    try:
        widget.trash_group.set_detail_open(True)
        _pump()
        row = widget.rows_list.row_for("mem:1")
        row.action_button.setFocus()
        row.action_button.click()
        _wait_memory(widget)
        restore = widget.trash_list.row_for("mem:1").action_button
        assert restore is not None and app.focusWidget() is restore
    finally:
        widget.widget.deleteLater()


# ---------------------------------------------------------------- 鱼群页（全自动单开关）

def _fish_doc():
    document = _document()
    document["fishSchool"] = {"enabled": True, "roles": [{"roleId": "executor"}]}
    return document


def _fish_widget(document=None, *, fail_school=False):
    store = StoreConnection(document or _fish_doc())
    original = store.call

    def call(method, params):
        if (fail_school and method == "config.patch"
                and params.get("namespace") == PAGE_MODELS):
            raise ConnectionRefusedError("offline")
        return original(method, params)

    store.call = call
    page = FishSettingsWidget(AiSettingsClient(store))
    assert page.wait_for_idle(5.0), page.pending_text()
    _pump()
    page.tab.resize(720, 700)
    page.tab.show()
    page.tab.activateWindow()
    _pump()
    return page, store


def test_fish_switch_loads_old_config_and_saves_normalized():
    page, store = _fish_widget()
    try:
        assert page.school_switch.isChecked() is True
        page.school_switch.click()
        assert page.wait_for_idle(5.0), page.pending_text()
        _pump()
        assert store.document["fishSchool"] == {"enabled": False}
        assert "roles" not in store.document["fishSchool"]
        assert store.document["connections"] and "assistantModelRef" in store.document
        assert "已保存" in page.status.text(), page.status.text()
        assert not page.has_unsaved_draft()
    finally:
        page.tab.deleteLater()


def test_fish_failed_save_keeps_the_switch_draft():
    page, store = _fish_widget(fail_school=True)
    try:
        page.school_switch.click()
        assert page.wait_for_idle(5.0), page.pending_text()
        _pump()
        assert "没保存" in page.status.text(), page.status.text()
        assert page.school_switch.isChecked() is True
        assert not page.has_unsaved_draft()
        assert store.writes == 0
    finally:
        page.tab.deleteLater()


# ---------------------------------------------------------------- 焦点可见几何

GEOMETRY_SIZES = ((860, 580), (940, 680), (1440, 900))


def _assert_focus_in_viewport(focus):
    """焦点控件必须完整落在它所在的每一个可见滚动视口内。"""
    from PySide6.QtCore import QPoint, QRect
    from PySide6.QtWidgets import QScrollArea

    assert focus is not None and focus.isVisible()
    checked = 0
    node = focus.parentWidget()
    while node is not None:
        if isinstance(node, QScrollArea) and node.isVisible():
            viewport = node.viewport()
            bounds = QRect(focus.mapTo(viewport, QPoint(0, 0)), focus.size())
            assert viewport.rect().contains(bounds), (
                type(focus).__name__, focus.objectName(), bounds.getRect(),
                viewport.rect().getRect(), node.objectName())
            checked += 1
        node = node.parentWidget()
    assert checked >= 1, "焦点控件不在任何滚动视口里（几何断言没有可判断的视口）"


class _PanelMemoryConnection:
    """面板级记忆页连接：memory.* 走真出帧的 `_FakeMemoryStore`，其余走默认面板替身。"""

    def __init__(self, store):
        from tests.test_assistant_ai_window_entry import FakeConnection

        self.store = store
        self._default = FakeConnection()

    def call(self, method, params=None):
        payload = dict(params or {})
        if method in ("memory.query", "memory.mutate"):
            return self.store.call(method, payload)
        return self._default.call(method, payload)


def _memory_panel(tmp_path, size, entries):
    from pet.assistant.harness_config import HarnessConfigLink
    from pet.assistant.panel import AssistantPanel
    from pet.config import Config
    from tests.test_assistant_panel import _FakeService

    store = _FakeMemoryStore(entries)
    connection = _PanelMemoryConnection(store)
    base = tmp_path / f"memory-{size[0]}x{size[1]}"
    cfg = Config(base=base)
    cfg.set("assistant_harness_engine", "off")
    assert cfg.save() is True
    panel = AssistantPanel(Config(base=base), service=_FakeService())
    panel._config_link = lambda: HarnessConfigLink(lambda: connection)
    panel.resize(*size)
    panel.show()
    panel.open_settings()
    panel.settings_host.select("memory")
    _pump()
    widget = panel.settings_host.ai_window().memory_widget
    assert widget.wait_for_idle(6.0), widget.pending_text()
    _pump()
    return panel, widget


@pytest.mark.parametrize("size", GEOMETRY_SIZES)
def test_memory_delete_and_restore_focus_is_scrolled_into_viewport(tmp_path, size):
    entries = [
        _entry(f"mem:{index}", text=("较长的记忆正文用于制造滚动空间，" * 3) + str(index),
               observedAt=f"2026-12-{10 + index:02d}T08:00:00.000Z")
        for index in range(1, 13)
    ]
    panel, widget = _memory_panel(tmp_path, size, entries)
    try:
        widget.widget.verticalScrollBar().setValue(0)
        _pump()
        row = widget.rows_list.row_for("mem:1")
        assert row is not None and row.action_button is not None
        row.action_button.setFocus()
        _pump()
        row.action_button.click()
        _wait_memory(widget)
        focus = app.focusWidget()
        assert focus is widget.trash_group.disclosure
        _assert_focus_in_viewport(focus)

        widget.trash_group.set_detail_open(True)
        _pump()
        restore = widget.trash_list.row_for("mem:1").action_button
        restore.setFocus()
        _pump()
        restore.click()
        _wait_memory(widget)
        live = widget.rows_list.row_for("mem:1").action_button
        assert app.focusWidget() is live
        _assert_focus_in_viewport(live)
    finally:
        panel.close()
        panel.deleteLater()
        _pump()


@pytest.mark.parametrize("size", GEOMETRY_SIZES)
def test_fish_switch_focus_is_inside_the_viewport(tmp_path, size):
    from tests.test_assistant_overhaul_s5 import School, opened

    with opened(tmp_path, School(), size) as (_panel, fish):
        fish.scroll.verticalScrollBar().setValue(0)
        _pump()
        fish.school_switch.setFocus()
        _pump()
        assert app.focusWidget() is fish.school_switch
        _assert_focus_in_viewport(fish.school_switch)
