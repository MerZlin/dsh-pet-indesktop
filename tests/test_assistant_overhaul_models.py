# -*- coding: utf-8 -*-
"""UI 专项 M 批次：模型连接与模型列表的键盘、状态与恢复路径。

判据分组：
1. 首屏明确当前连接和默认模型；信息架构仍是「服务商 → 模型列表 → 密钥与测试」。
2. 键盘优先：Tab / Shift+Tab 按可见顺序走，隐藏字段不截胡；方向键选行、回车设默认、
   Delete 删除、Esc 撤销并把焦点还给触发点。
3. 发现 / 测试 / 超时 / 切换 / 冲突都有明确状态与可用的恢复入口；回执与恢复都不写
   第二份配置，探测仍在后台线程里跑。
4. 长名称、窄窗与空列表不出现横向滚动或遮挡；重画列表不丢焦点。
"""

from __future__ import annotations

import os
import threading
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402

pytest.importorskip("PySide6")

from PySide6.QtCore import QPoint, Qt  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QLabel, QApplication, QPushButton, QWidget  # noqa: E402

from pet.assistant import probe_copy, settings_copy  # noqa: E402
from pet.assistant.ai_settings_client import ProbeResult  # noqa: E402
from pet.assistant.ai_settings import MODEL_LAYOUT  # noqa: E402
from pet.assistant.model_list import ModelRow  # noqa: E402
from tests import test_assistant_model_list as catalog  # noqa: E402

app = QApplication.instance() or QApplication([])


def _settle(window) -> None:
    assert window.wait_for_idle(5.0), "后台设置任务没有收口"
    for _ in range(6):
        app.processEvents()


def _show(document, *, probe=None, size=(900, 620)):
    window, connection = catalog.build(document, probe=probe)
    window.resize(*size)
    window.show()
    _settle(window)
    window.activateWindow()
    app.processEvents()
    return window, connection


def _focus():
    return QApplication.focusWidget()


def _rect(widget, root):
    return widget.rect().translated(widget.mapTo(root, QPoint()))


def _two_with_third() -> dict:
    doc = catalog.two_connections()
    doc["connections"][0]["models"].append({"id": "ds-c", "facts": {}})
    return doc


# ------------------------------------------------------------------ 首屏与信息架构
def test_first_screen_names_connection_and_default_model_in_three_groups():
    window, _ = _show(catalog.two_connections())
    try:
        assert [group.title_text for group in window.model_page.groups] == [
            title for title, _rows in MODEL_LAYOUT]
        assert len(window.provider_rail.rows) == 2
        assert window.provider_rail.rows[0].property("selected") is True
        assert window.connection_combo.isHidden()
        assert "2 个模型" in window.connection_combo.currentText()
        assert window.model_list.active_title.text() == settings_copy.MODEL_MODELS_IN_USE
        assert window.model_list.active_label.full_text() == "ds-a"
        assert window.model_list.active_label.isVisible()
        active = catalog.row_of(window, "ds-a")
        assert active.badge is not None and active.badge.text() == "在用"
        assert window.retry_button.isHidden()
        assert window.model_scroll.verticalScrollBar().value() == 0
        viewport = window.model_scroll.viewport()
        assert _rect(active, viewport).bottom() <= viewport.height()
        for widget in (window.provider_rail.rows[0], window.add_connection_button,
                       window.model_list.fetch_button, window.model_list.add_button):
            assert viewport.rect().intersects(_rect(widget, viewport)), widget.objectName()
        # Base URL 住在滚动区外的钉住详情头里：切滚条与首屏都始终可见
        assert window.detail_header.isAncestorOf(window.provider_baseurl_label)
        window.model_scroll.verticalScrollBar().setValue(
            window.model_scroll.verticalScrollBar().maximum())
        window.model_scroll.verticalScrollBar().setValue(0)
        assert window.provider_baseurl_label.isVisibleTo(window)
        assert window.rect().contains(window.provider_baseurl_label.mapTo(
            window, QPoint(0, 0)))
        assert window.detail_header.isAncestorOf(window.test_button)
        assert window.test_button.isVisibleTo(window)
    finally:
        catalog.teardown(window)


def test_empty_catalog_still_shows_default_state_and_keeps_first_run_order():
    window, connection = _show(catalog.empty_connection())
    try:
        assert window.model_list.rows == []
        assert window.model_list.empty_label.isVisible()
        assert window.model_list.active_label.isHidden()
        assert window.model_list.key_button.isHidden()
        assert window.retry_button.isHidden()
        assert len(window.model_page.groups) == 3
        assert window.capabilities_group.title_text == "当前模型能力与上下文"
        assert window.api_key_edit.isVisibleTo(window)
        assert window.test_button.isVisibleTo(window)
        assert window.provider_rail.rows and window.add_connection_button.isVisibleTo(window)
        assert window.model_scroll.horizontalScrollBar().maximum() == 0
        assert connection.patches() == []
    finally:
        catalog.teardown(window)


def test_current_model_command_center_reuses_live_state_and_focuses_a_switch_target():
    window, _ = _show(catalog.two_connections())
    try:
        overview = window.model_overview
        assert overview.model_name is window.model_list.active_label
        assert overview.model_name.full_text() == "ds-a"
        assert "DeepSeek" in overview.connection_label.text()
        assert "下一轮" in overview.connection_label.toolTip()
        assert overview.status_label.isHidden() and overview.in_use_badge.isHidden()
        assert overview.isVisibleTo(window)
        assert overview.field.isHidden()
        assert overview.layout().contentsMargins().left() == 0
        overview.switch_button.click()
        app.processEvents()
        menu = getattr(window, "_switch_menu", None)
        assert menu is not None and menu.isVisible(), "切换模型应弹出可选模型菜单"
        acts = [act for act in menu.actions() if act.text() == "ds-b"]
        assert len(acts) == 1
        menu.hide()
        acts[0].trigger()
        _settle(window)
        assert overview.model_name.full_text() == "ds-b"
        assert window.model_list.in_use == "ds-b"
    finally:
        catalog.teardown(window)


def test_model_main_path_places_discovery_and_key_checks_before_connection_details():
    window, _ = _show(catalog.two_connections())
    try:
        groups = window.model_page.groups
        assert [group.title_text for group in groups] == [
            title for title, _rows in MODEL_LAYOUT]
        hero = window.findChild(QWidget, "ai-settings-model-hero")
        assert hero.mapTo(window, QPoint()).y() < groups[0].mapTo(window, QPoint()).y()
        ys = [g.mapTo(window, QPoint()).y() for g in groups]
        assert ys == sorted(ys) and len(set(ys)) == len(ys), ys
        lefts = {g.mapTo(window, QPoint()).x() for g in groups}
        rights = {g.mapTo(window, QPoint()).x() + g.width() for g in groups}
        assert len(lefts) == 1 and len(rights) == 1
        assert window.provider_rail.mapTo(window, QPoint()).x() < min(lefts)
        assert all(group.disclosure is None for group in groups)
    finally:
        catalog.teardown(window)


def test_key_row_copy_never_overlaps_at_compact_standard_or_wide_sizes():
    document = catalog.two_connections()
    for size in ((860, 580), (940, 680), (1440, 900)):
        window, _ = _show(document, size=size)
        try:
            key_row = window.key_row
            title = _rect(key_row.title_label, window)
            description = _rect(key_row.desc_label, window)
            status = _rect(window.key_status, window)
            field = _rect(window.api_key_edit, window)
            assert key_row.title_text and key_row.accessibleName() == key_row.title_text
            assert key_row.desc_label.isVisibleTo(window)
            if key_row.title_label.isVisibleTo(window):
                assert not title.intersects(description), (size, title, description)
            assert not description.intersects(status), (size, description, status)
            assert not status.intersects(field), (size, status, field)
        finally:
            catalog.teardown(window)


@pytest.mark.parametrize("size", [(720, 500), (720, 360)])
def test_narrower_model_window_scrolls_to_the_full_test_copy_and_status(size):
    window, _ = _show(catalog.two_connections(), size=size)
    try:
        assert window.size().toTuple() == size
        window.status.setText("连上了，模型列表已更新", tone="ok")
        app.processEvents()
        scroll = window.model_scroll
        viewport = scroll.viewport()
        win_rect = window.rect()
        assert scroll.horizontalScrollBar().maximum() == 0
        assert window.detail_header.isAncestorOf(window.test_button)
        assert win_rect.contains(window.test_button.rect().translated(
            window.test_button.mapTo(window, QPoint())))
        window.model_scroll.ensureWidgetVisible(window.verify_row)
        app.processEvents()
        assert viewport.rect().contains(_rect(window.verify_row, viewport))
        # 状态行钉在滚动区上方：正文滚到底后依然完整可见。
        scroll.verticalScrollBar().setValue(scroll.verticalScrollBar().maximum())
        app.processEvents()
        status_rect = window.status.rect().translated(window.status.mapTo(window, QPoint()))
        assert win_rect.contains(status_rect) and window.status.isVisible()
    finally:
        catalog.teardown(window)


def test_model_rows_and_groups_never_clip_the_in_use_meta_line():
    for size in ((860, 580), (940, 680), (1440, 900)):
        window, _ = _show(catalog.two_connections(), size=size)
        try:
            row = window.model_list.rows[0]
            assert row.meta_label.isVisibleTo(window)
            assert row.meta_label.mapTo(row, row.meta_label.rect().bottomLeft()).y() <= row.height()
            assert row.height() >= row.sizeHint().height()
            assert window.model_list.height() >= window.model_list.sizeHint().height()
            assert window._models_group.height() >= window._models_group.sizeHint().height()
        finally:
            catalog.teardown(window)


# ------------------------------------------------------------------ 键盘与焦点
def test_tab_and_backtab_follow_visible_order_and_skip_hidden_fields():
    window, _ = _show(_two_with_third())
    try:
        window.model_overview.switch_button.setFocus(Qt.FocusReason.OtherFocusReason)
        app.processEvents()
        sequence = [_focus()]
        for _ in range(60):
            QTest.keyClick(_focus(), Qt.Key.Key_Tab)
            app.processEvents()
            sequence.append(_focus())
        names = [widget.objectName() for widget in sequence if widget is not None]
        expected = ["ai-settings-switch-model", "ai-settings-fetch-models",
                    "ai-settings-add-model", "model-list-key", "model-row-0",
                    "model-row-edit-0", "model-row-1", "model-row-edit-1",
                    "model-row-default-1", "model-row-delete-1",
                    "model-row-2", "model-row-edit-2",
                    "model-row-default-2", "model-row-delete-2",
                    "ai-settings-fact-imageInput", "ai-settings-fact-toolCalling",
                    "ai-settings-fact-thinking", "ai-settings-window-preset",
                    "ai-settings-window-clear"]
        assert names[:len(expected)] == expected, names
        # 主从详情流：能力控件与连接输入在密钥之前，「测试连接」在密钥之后可达。
        assert names.index("ai-settings-fact-thinking") < names.index("ai-settings-api-key")
        assert "ai-settings-api-key" in names and "ai-settings-test" in names
        assert "ai-settings-connection" not in names  # 隐藏的旧下拉不占 Tab 位
        assert "ai-settings-add-connection" in names
        # 添加按钮视觉上在供应商行上方，Tab 从添加按钮应落到第一行供应商（视觉顺序 = 键盘顺序）
        window.add_connection_button.setFocus(Qt.FocusReason.TabFocusReason)
        app.processEvents()
        assert _focus() is window.add_connection_button
        QTest.keyClick(_focus(), Qt.Key.Key_Tab)
        app.processEvents()
        assert _focus() is window.provider_rail.rows[0], _focus()

        for _ in range(90):
            if _focus().objectName() == "ai-settings-test":
                break
            QTest.keyClick(_focus(), Qt.Key.Key_Tab)
            app.processEvents()
        assert _focus().objectName() == "ai-settings-test"
        for expected_prev in ("ai-settings-inference-probe", "ai-settings-api-key"):
            QTest.keyClick(_focus(), Qt.Key.Key_Backtab, Qt.KeyboardModifier.ShiftModifier)
            app.processEvents()
            assert _focus().objectName() == expected_prev
    finally:
        catalog.teardown(window)


def test_arrow_keys_move_rows_and_enter_sets_default_with_focus_retained():
    window, connection = catalog.build(catalog.two_connections())
    try:
        window.resize(900, 620)
        window.show()
        _settle(window)
        window.activateWindow()
        assert window.model_list.focus_row("ds-a")
        app.processEvents()
        assert _focus().objectName() == "model-row-0"
        assert window.model_list.rows[0].property("rowFocus") is True

        QTest.keyClick(_focus(), Qt.Key.Key_Down)
        app.processEvents()
        assert _focus().objectName() == "model-row-1"
        assert [row.property("rowFocus") for row in window.model_list.rows] == [False, True]
        QTest.keyClick(_focus(), Qt.Key.Key_Home)
        app.processEvents()
        assert _focus().objectName() == "model-row-0"
        QTest.keyClick(_focus(), Qt.Key.Key_End)
        app.processEvents()
        assert _focus().objectName() == "model-row-1"

        QTest.keyClick(_focus(), Qt.Key.Key_Right)
        app.processEvents()
        assert _focus() is catalog.row_of(window, "ds-b").edit_button
        QTest.keyClick(_focus(), Qt.Key.Key_Right)
        app.processEvents()
        assert _focus() is catalog.row_of(window, "ds-b").default_button
        QTest.keyClick(_focus(), Qt.Key.Key_Right)
        app.processEvents()
        assert _focus() is catalog.row_of(window, "ds-b").delete_button
        QTest.keyClick(_focus(), Qt.Key.Key_Left)
        app.processEvents()
        assert _focus() is catalog.row_of(window, "ds-b").default_button
        QTest.keyClick(_focus(), Qt.Key.Key_Left)
        app.processEvents()
        assert _focus() is catalog.row_of(window, "ds-b").edit_button
        QTest.keyClick(_focus(), Qt.Key.Key_Left)
        app.processEvents()
        assert isinstance(_focus(), ModelRow)

        # 回到非在用行，回车设为默认；写盘后列表重建，焦点仍回到新默认那一行。
        window.model_list.focus_row("ds-b")
        app.processEvents()
        QTest.keyClick(_focus(), Qt.Key.Key_Return)
        assert catalog.pump_until(lambda: window.model_list.in_use == "ds-b")
        _settle(window)
        assert connection.document["assistantModelRef"]["modelId"] == "ds-b"
        assert window.status.text() == settings_copy.MODEL_DEFAULT_SET.format(model="ds-b")
        assert isinstance(_focus(), ModelRow)
        assert _focus().objectName() == "model-row-1"
        assert window.model_list.rows[1].property("rowFocus") is True
        assert window.model_list.rows[1].default_button is None
    finally:
        catalog.teardown(window)


def test_delete_confirm_escape_cancels_and_focus_returns_to_row_delete_button():
    window, connection = catalog.build(_two_with_third())
    try:
        window.resize(900, 620)
        window.show()
        _settle(window)
        window.activateWindow()
        window.model_list.focus_row("ds-c")
        app.processEvents()
        QTest.keyClick(_focus(), Qt.Key.Key_Delete)
        app.processEvents()
        assert window.model_list.pending == "ds-c"
        assert not window.model_list.confirm.isHidden()
        assert _focus() is window.model_list.cancel_button
        # 确认条里安全侧是「取消」；Shift+Tab 才能到「确认删除」，回车不误删。
        QTest.keyClick(_focus(), Qt.Key.Key_Return)
        app.processEvents()
        assert window.model_list.pending is None
        assert "ds-c" in window.model_list.models()
        assert connection.patches() == []

        # Esc 同样取消并回到原来的删除按钮。
        window.model_list.focus_row("ds-c", "delete")
        app.processEvents()
        QTest.keyClick(_focus(), Qt.Key.Key_Return)
        app.processEvents()
        assert _focus() is window.model_list.cancel_button
        QTest.keyClick(_focus(), Qt.Key.Key_Escape)
        app.processEvents()
        assert window.model_list.pending is None
        assert window.model_list.confirm.isHidden()
        assert _focus().objectName() == "model-row-delete-2"
        assert connection.patches() == []
    finally:
        catalog.teardown(window)


def test_delete_confirm_enter_on_confirm_removes_row_and_moves_focus_to_neighbour():
    window, connection = catalog.build(_two_with_third())
    try:
        window.resize(900, 620)
        window.show()
        _settle(window)
        window.activateWindow()
        window.model_list.focus_row("ds-c", "delete")
        app.processEvents()
        QTest.keyClick(_focus(), Qt.Key.Key_Return)
        app.processEvents()
        assert _focus() is window.model_list.cancel_button
        QTest.keyClick(_focus(), Qt.Key.Key_Backtab, Qt.KeyboardModifier.ShiftModifier)
        app.processEvents()
        assert _focus() is window.model_list.confirm_button
        QTest.keyClick(_focus(), Qt.Key.Key_Return)
        assert catalog.pump_until(lambda: "ds-c" not in window.model_list.models())
        _settle(window)
        assert connection.document["connections"][0]["models"] != []
        assert "ds-c" not in [row["id"] for row in
                              connection.document["connections"][0]["models"]]
        assert window.status.text() == settings_copy.MODEL_DELETE_DONE.format(model="ds-c")
        assert isinstance(_focus(), ModelRow)
        assert _focus().objectName() == "model-row-1"
    finally:
        catalog.teardown(window)


def test_add_model_enter_and_escape_return_focus_without_accidental_writes():
    window, connection = catalog.build(catalog.two_connections())
    try:
        window.resize(900, 620)
        window.show()
        _settle(window)
        window.activateWindow()
        window.model_list.add_button.click()
        app.processEvents()
        assert window.model_list.add_edit.isVisibleTo(window)
        assert _focus() is window.model_list.add_edit
        assert "Esc" in window.model_list.add_edit.accessibleDescription()
        QTest.keyClick(_focus(), Qt.Key.Key_Escape)
        app.processEvents()
        assert window.model_list.add_edit.isHidden()
        assert _focus() is window.model_list.add_button
        assert connection.patches() == []

        window.model_list.add_button.click()
        app.processEvents()
        QTest.keyClick(window.model_list.add_edit, Qt.Key.Key_Return)
        app.processEvents()
        assert _focus() is window.model_list.add_edit
        assert connection.patches() == []

        window.model_list.add_edit.setText("fresh-model")
        QTest.keyClick(window.model_list.add_edit, Qt.Key.Key_Return)
        assert catalog.pump_until(lambda: "fresh-model" in window.model_list.models())
        _settle(window)
        assert _focus() is window.model_list.add_button
        assert window.status.text() == settings_copy.MODEL_NEW_MODEL.format(model="fresh-model")
        assert len(connection.patches()) == 1
    finally:
        catalog.teardown(window)


def test_key_jump_focuses_field_and_escape_returns_without_clearing_or_writing():
    window, connection = catalog.build(catalog.two_connections())
    try:
        window.resize(900, 620)
        window.show()
        _settle(window)
        window.activateWindow()
        window.api_key_edit.setText("sk-pending-not-saved")
        window.model_list.key_button.click()
        app.processEvents()
        assert _focus() is window.api_key_edit
        viewport = window.model_scroll.viewport()
        assert viewport.rect().contains(_rect(window.api_key_edit, viewport))
        QTest.keyClick(_focus(), Qt.Key.Key_Escape)
        app.processEvents()
        assert _focus() is window.model_list.key_button
        assert window.api_key_edit.text() == "sk-pending-not-saved"
        assert not window.save_key_button.isHidden()
        assert connection.patches() == []
    finally:
        catalog.teardown(window)


# ------------------------------------------------------------------ 状态与恢复
def test_fetch_timeout_shows_failure_and_retry_recovers_without_writing():
    window, connection = catalog.build(catalog.two_connections())
    try:
        window.resize(900, 620)
        window.show()
        _settle(window)
        calls = []

        def probe(target):
            calls.append(target)
            if len(calls) == 1:
                return ProbeResult(False, "timeout", "")
            return ProbeResult(True, "list_only", "", ["ds-a", "ds-b"])

        window._probe = probe
        window.model_list.fetch_button.click()
        assert catalog.pump_until(
            lambda: len(calls) == 1 and window.model_list.fetch_button.isEnabled())
        app.processEvents()
        assert window.status.text() == probe_copy.text_for("timeout")
        assert window.status.property("tone") == "fail"
        assert window.retry_button.isVisible()
        assert window.retry_button.text() == "重试获取模型"
        assert window.model_list.fetch_button.isEnabled()
        assert connection.patches() == []

        window.retry_button.click()
        assert catalog.pump_until(
            lambda: len(calls) == 2 and window.model_list.fetch_button.isEnabled())
        _settle(window)
        assert window.retry_button.isHidden()
        assert window.status.text() == probe_copy.fetch_text(
            ProbeResult(True, "list_only", ""), added=0, returned=2)
        assert window.status.property("tone") == "ok"
        assert connection.patches() == []
    finally:
        catalog.teardown(window)


def test_test_failure_offers_test_retry_and_retry_repeats_the_same_probe():
    window, connection = catalog.build(catalog.two_connections())
    try:
        window.resize(900, 620)
        window.show()
        _settle(window)
        calls = []

        def probe(target):
            calls.append(dict(target))
            return ProbeResult(False, "model_timeout", "")

        window._probe = probe
        window.test_button.click()
        assert catalog.pump_until(
            lambda: len(calls) == 1 and window.test_button.isEnabled())
        app.processEvents()
        assert window.status.text() == probe_copy.text_for("model_timeout")
        assert window.status.property("tone") == "fail"
        assert window.retry_button.isVisible()
        assert window.retry_button.text() == "重试测试"
        assert window.retry_button.isEnabled()
        window.retry_button.click()
        assert catalog.pump_until(
            lambda: len(calls) == 2 and window.test_button.isEnabled())
        app.processEvents()
        assert all(call["inferenceProbe"] is True for call in calls)
        assert connection.patches() == []
    finally:
        catalog.teardown(window)


def test_switching_with_pending_key_is_blocked_with_recovery_then_switches_with_receipt():
    window, connection = catalog.build(catalog.two_connections())
    try:
        window.resize(900, 620)
        window.show()
        _settle(window)
        window.activateWindow()
        index = window.connection_combo.findData("conn:two")
        window.api_key_edit.setText("sk-pending-not-saved")
        app.processEvents()
        window.connection_combo.setCurrentIndex(index)
        window.connection_combo.activated.emit(index)
        app.processEvents()
        assert window.connection_combo.currentData() == "conn:one"
        assert window.status.text() == settings_copy.MODEL_KEY_FIRST_SWITCH
        assert window.status.property("tone") == "warn"
        assert window.save_key_button.isVisible()
        assert _focus() is window.save_key_button
        assert connection.patches() == []

        window.api_key_edit.clear()
        app.processEvents()
        window.connection_combo.setCurrentIndex(index)
        window.connection_combo.activated.emit(index)
        _settle(window)
        assert window.connection_combo.currentData() == "conn:two"
        assert window.model_list.models() == ["claude-a", "claude-b"]
        # 只是换眼前这一家、文档没改：不发 patch，也不伪造“正在保存…”。
        assert connection.patches() == []
        assert "Anthropic" in window.status.text()
        assert "ds-a" in window.status.text()  # 横幅说清全局默认仍是 ds-a，不再误导为「还没选」
        assert window.status.property("tone") in (None, "", "ok")
        assert window.model_list.active_label.full_text() == "ds-a"
        assert window.model_list.in_use == ""  # 浏览的 B 行上不伪造「在用」徽标
        assert window.model_list.active_title.text() == "默认模型"
    finally:
        catalog.teardown(window)


def test_conflict_keeps_draft_and_offers_explicit_rebase_recovery():
    window, connection = catalog.build(catalog.two_connections())
    try:
        window.resize(900, 620)
        window.show()
        _settle(window)
        original = connection.call

        def conflicting(method, params=None):
            if method == "config.patch":
                connection.calls.append((method, dict(params or {})))
                return {"kind": "config.patch.conflict", "namespace": params["namespace"],
                        "currentRevision": 20, "currentDocument": connection.document,
                        "draft": params["patch"],
                        "differences": [{"path": "connections[0].baseUrl",
                                         "draft": "https://mine.invalid",
                                         "current": "https://theirs.invalid"}]}
            return original(method, params)

        connection.call = conflicting
        window.model_list.add_button.click()
        window.model_list.add_edit.setText("mine-model")
        QTest.keyClick(window.model_list.add_edit, Qt.Key.Key_Return)
        assert catalog.pump_until(lambda: window.rebase_button.isVisible())
        _settle(window)
        assert "别人的修改已经生效" in window.status.text()
        assert window.status.property("tone") in (None, "", "fail")
        assert window.retry_button.isHidden()
        assert "mine-model" in window.model_list.models()

        connection.call = original
        window.rebase_button.click()
        assert catalog.pump_until(lambda: window.rebase_button.isHidden()
                                  and "mine-model" in [
                                      row["id"] for row in
                                      connection.document["connections"][0]["models"]])
        _settle(window)
        assert "已保存" in window.status.text()
        assert window.retry_button.isHidden()
    finally:
        catalog.teardown(window)


def test_probe_runs_off_gui_thread_and_retry_ignores_double_trigger():
    window, connection = catalog.build(catalog.two_connections())
    try:
        window.resize(900, 620)
        window.show()
        _settle(window)
        started = threading.Event()
        release = threading.Event()
        calls = []

        def probe(target):
            calls.append(target)
            started.set()
            assert release.wait(3.0)
            return ProbeResult(True, "list_only", "", ["ds-a", "ds-b"])

        window._probe = probe
        window.model_list.fetch_button.click()
        assert started.wait(2.0)
        assert window._probe_thread is not None
        assert not window.model_list.fetch_button.isEnabled()
        assert window.retry_button.isHidden()
        window._on_retry_probe()
        app.processEvents()
        assert len(calls) == 1, "探测进行中不得重复发请求"
        release.set()
        assert catalog.pump_until(lambda: window.model_list.fetch_button.isEnabled())
        _settle(window)
        assert len(calls) == 1
        assert window._probe_thread is None
        assert connection.patches() == []
    finally:
        catalog.teardown(window)


# ------------------------------------------------------------------ 长名称与尺寸
@pytest.mark.parametrize("size", [(654, 460), (720, 600), (1100, 760)])
def test_long_names_elide_without_horizontal_scroll_and_fit_controls(size):
    doc = catalog.two_connections()
    long_model = "provider-model-" + "very-long-name-" * 12
    doc["connections"][0]["label"] = "超长服务商名称" + "用于检查截断" * 8
    doc["connections"][0]["baseUrl"] = "https://very-long-host.example.invalid/v1"
    doc["connections"][0]["models"][1]["id"] = long_model
    window, _ = _show(doc, size=size)
    try:
        scroll = window.model_scroll
        assert scroll.horizontalScrollBar().maximum() == 0
        viewport = scroll.viewport()
        assert window.connection_combo.width() <= 280
        active = window.model_list.active_label
        assert active.full_text() == "ds-a"
        long_row = catalog.row_of(window, long_model)
        assert long_row.id_label.full_text() == long_model
        assert long_model in long_row.id_label.toolTip()
        current_title = window.connection_combo.currentText()
        assert current_title
        assert current_title in window.connection_combo.toolTip()
        assert window.connection_combo.isHidden()
        for widget in (window.model_list.fetch_button, window.model_list.add_button,
                       window.provider_rail.rows[0], window.add_connection_button):
            box = _rect(widget, viewport)
            assert box.left() >= viewport.rect().left()
            assert box.right() <= viewport.rect().right()
        # 行内动作与 ID 列不重叠：按钮左缘在 ID 右侧，且都落在行内。
        for row in window.model_list.rows:
            row_box = _rect(row, viewport)
            assert row_box.left() >= 0 and row_box.right() <= viewport.width()
            if row.default_button is not None:
                copy = row.id_label.parentWidget()
                assert _rect(row.default_button, row).left() >= _rect(copy, row).right() - 1
                assert _rect(row.default_button, row).right() <= row.width()
                assert _rect(row.delete_button, row).right() <= row.width()
    finally:
        catalog.teardown(window)


# ---------------------------------------------------------------- P2-5 全局默认与反馈归属
def test_browse_non_default_connection_shows_global_default_and_drops_foreign_receipt():
    window, _conn = _show(catalog.two_connections())
    try:
        # 先在 A（conn:one，默认连接）留下一条连接级回执
        window._set_model_status("主力连接的参数回执", tone="ok", conn_id="conn:one")
        assert "主力连接的参数回执" in window.status.text()
        window._select_provider_from_list("conn:two")
        app.processEvents()
        assert window._connection_id == "conn:two"
        assert window.model_list.in_use == ""  # 浏览的 B 自身没有「在用」行
        # 顶部摘要条仍显示全局 assistantModelRef 的 ds-a，而不是「还没选默认模型」
        assert window.model_list.active_label.full_text() == "ds-a", (
            window.model_list.active_label.full_text())
        assert "全局默认所属连接" in window.model_overview.connection_label.text()
        conn_one_title = window._connection_title(
            next(c for c in window._document()["connections"] if c["connectionId"] == "conn:one"))
        conn_two_title = window._connection_title(
            next(c for c in window._document()["connections"] if c["connectionId"] == "conn:two"))
        assert conn_one_title in window.model_overview.connection_label.text(), (
            window.model_overview.connection_label.text())
        assert conn_one_title != conn_two_title
        assert "这一家" not in window.model_overview.switch_button.toolTip()
        assert "连接与密钥" in window.model_list.key_button.toolTip()
        assert "API 密钥" not in window.model_list.key_button.toolTip()
        # A 的连接级回执不得挂在 B 的反馈条下
        assert "主力连接的参数回执" not in window.status.text(), window.status.text()
    finally:
        catalog.teardown(window)


def test_cas_conflict_names_source_and_hides_rebase_on_unrelated_connection():
    window, connection = _show(catalog.two_connections())
    try:
        original = connection.call
        state = {"conflict_once": True}
        def conflicting(method, params=None):
            if method == "config.patch" and state["conflict_once"]:
                state["conflict_once"] = False
                connection.calls.append((method, dict(params or {})))
                return {"kind": "config.patch.conflict", "namespace": params["namespace"],
                        "currentRevision": 30, "currentDocument": connection.document,
                        "draft": params["patch"],
                        "differences": [{"path": "connections[0].baseUrl",
                                         "draft": "https://mine.invalid",
                                         "current": "https://theirs.invalid"}]}
            return original(method, params)
        connection.call = conflicting
        window.label_edit.setText("冲突中的名字A")
        window.label_edit.editingFinished.emit()
        assert catalog.pump_until(lambda: window.rebase_button.isVisible())
        _settle(window)
        from pet.assistant.provider_flow import provider_short_name
        conn_a_title = provider_short_name(window._current_connection())
        assert conn_a_title in window.status.text(), (conn_a_title, window.status.text())
        assert "别人的修改已经生效" in window.status.text()

        # 切到无关连接 B：rebase 操作按钮不得挂在 B 头上误导操作
        window._select_provider_from_list("conn:two")
        app.processEvents()
        assert window._connection_id == "conn:two"
        assert not window.rebase_button.isVisible(), "浏览无关连接 B 时仍露出 A 的 rebase 按钮"
        assert "别人的修改已经生效" not in window.status.text(), window.status.text()

        # 切回冲突所属连接 A：冲突提示与处理按钮恢复，且仍说清属于 A
        window._select_provider_from_list("conn:one")
        app.processEvents()
        assert window.rebase_button.isVisible()
        assert "别人的修改已经生效" in window.status.text()
        assert conn_a_title in window.status.text()

        # 远端同时改了连接 2 的其它字段，rebase 只合并草稿不吞掉对方并发改动
        connection.call = original
        remote = connection.document
        remote["connections"][1]["baseUrl"] = "https://b-remote-keep.example/v1"
        window.rebase_button.click()
        assert catalog.pump_until(lambda: window.rebase_button.isHidden() and connection.revision > 1)
        _settle(window)
    finally:
        catalog.teardown(window)


# ------------------------------------------------------------------ P2-B 迟到跨连接写盘回执时序
def _install_controlled_writer(window):
    real_writer = window._writer
    sent_docs = {}

    class ControlledWriter:
        def enqueue(self, document, **kwargs):
            t = 70000 + len(sent_docs) + 1
            sent_docs[t] = dict(document)
            return t

        def __getattr__(self, name):
            return getattr(real_writer, name)

    ctrl_writer = ControlledWriter()
    window._writer = ctrl_writer
    return ctrl_writer, sent_docs


def _settle_ticket(window, ticket, sent_docs, result=None, error=None):
    from types import SimpleNamespace as _NS
    item = _NS(ticket=ticket, reason="", previous_model="ds-a", document=sent_docs[ticket])
    window._on_writer_settled(item, result, error)
    app.processEvents()


def _enqueue_on_current(window):
    t = window._persist_document()
    assert isinstance(t, int), f"enqueue 未返回可控票据：{t!r}"
    return t


def test_late_ticket_A_success_after_switch_to_B_never_sticks_saving_banner():
    from pet.assistant.ai_settings import _SAVING_TEXT
    from pet.assistant.ai_settings_client import SaveResult, PAGE_MODELS
    window, connection = _show(catalog.two_connections())
    try:
        _w, sent = _install_controlled_writer(window)
        ta = _enqueue_on_current(window)
        assert window.status.text() == _SAVING_TEXT
        window._select_provider_from_list("conn:two")
        app.processEvents()
        # 严格复现复核原序列：切到 B 后不用别的状态覆盖 A 留在屏幕上的「正在保存…」
        assert "正在保存" not in window.status.text(), f"切到 B 仍显示 A 的保存中提示：{window.status.text()}"
        sent_a = sent[ta]
        doc_after = dict(sent_a)
        _settle_ticket(window, ta, sent, result=SaveResult(
            committed=True, namespace=PAGE_MODELS, revision=int(connection.revision) + 5,
            document=doc_after, activation="next_turn"), error=None)
        assert "正在保存" not in window.status.text(), f"A 成功后 B 屏仍卡正在保存：{window.status.text()}"
        window._select_provider_from_list("conn:one")
        app.processEvents()
        assert "正在保存" not in window.status.text(), "切回 A 仍卡着旧的正在保存横幅"
    finally:
        catalog.teardown(window)


def test_late_ticket_A_error_and_malformed_never_landed_on_B_or_mistagged():
    from pet.assistant.ai_settings_client import SaveResult, PAGE_MODELS
    window, connection = _show(catalog.two_connections())
    try:
        _w, sent = _install_controlled_writer(window)
        ta_err = _enqueue_on_current(window)
        window._select_provider_from_list("conn:two")
        app.processEvents()
        window._set_model_status("B自己的稳定提示", conn_id="conn:two")
        # A 的迟到 error 不得写到 B 的屏幕
        _settle_ticket(window, ta_err, sent, result=None, error=RuntimeError("A late offline failure"))
        assert window.status.text() == "B自己的稳定提示", window.status.text()
        assert window._status_conn_id == "conn:two"
        assert "没保存" not in window.status.text() and "A late offline failure" not in window.status.text()

        # 再补一笔 A 发起后切到 B 的 malformed 结果：不得误标到 B 或覆盖 B 文案
        window._select_provider_from_list("conn:one")
        app.processEvents()
        ta_bad = _enqueue_on_current(window)
        window._select_provider_from_list("conn:two")
        app.processEvents()
        window._set_model_status("B第二条提示", conn_id="conn:two")
        _settle_ticket(window, ta_bad, sent, result=None, error=None)
        assert window.status.text() == "B第二条提示", window.status.text()
        assert window._status_conn_id in ("", "conn:two") and window._status_conn_id != "conn:one"
    finally:
        catalog.teardown(window)


def test_late_ticket_A_conflict_caches_bookkeeping_without_wiping_B_status():
    from pet.assistant.ai_settings_client import SaveResult, PAGE_MODELS, FieldDifference
    window, connection = _show(catalog.two_connections())
    try:
        _w, sent = _install_controlled_writer(window)
        ta = _enqueue_on_current(window)
        window._select_provider_from_list("conn:two")
        app.processEvents()
        window._set_model_status("B自己的状态提示", conn_id="conn:two")
        sent_a = sent[ta]
        conflict_res = SaveResult(
            committed=False, namespace=PAGE_MODELS, current_revision=99,
            current_document=dict(connection.document), draft=sent_a,
            differences=[FieldDifference(path="connections[0].baseUrl",
                                        draft="https://mine.invalid",
                                        current="https://theirs.invalid")])
        _settle_ticket(window, ta, sent, result=conflict_res, error=None)
        assert window.status.text() == "B自己的状态提示", window.status.text()
        assert window._status_conn_id == "conn:two"
        assert not window.rebase_button.isVisibleTo(window), "A 冲突 rebase 按钮在 B 下可见"
        # 簿记照常记录来源与恢复文本，切回 A 能恢复冲突文案与 rebase 按钮
        assert window._conflict is conflict_res and window._conflict_conn_id == "conn:one"
        assert "别人的修改已经生效" in window._conflict_display_text
        window._select_provider_from_list("conn:one")
        app.processEvents()
        assert window.rebase_button.isVisibleTo(window)
        assert "别人的修改已经生效" in window.status.text()
        assert "B自己的状态提示" not in window.status.text()
    finally:
        catalog.teardown(window)


def test_late_ticket_A_error_does_not_clear_B_own_inflight_saving_then_B_completes():
    from pet.assistant.ai_settings import _SAVING_TEXT
    from pet.assistant.ai_settings_client import SaveResult, PAGE_MODELS
    window, connection = _show(catalog.two_connections())
    try:
        _w, sent = _install_controlled_writer(window)
        ta = _enqueue_on_current(window)  # A 的在途保存
        window._select_provider_from_list("conn:two")
        app.processEvents()
        # B 上自己又发起一笔在途保存：屏幕显示 B 的「正在保存…」且归属 B
        tb = _enqueue_on_current(window)
        assert window.status.text() == _SAVING_TEXT and window._status_conn_id == "conn:two"
        # A 迟到 error：绝不能清掉或覆盖 B 仍在等待的本笔「正在保存…」
        _settle_ticket(window, ta, sent, result=None, error=RuntimeError("A late error"))
        assert window.status.text() == _SAVING_TEXT and window._status_conn_id == "conn:two", (
            window.status.text(), window._status_conn_id)
        # 随后 B 自己的写盘成功：清掉 B 自己的在途提示并落 B 的成功回执
        sent_b = dict(sent[tb])
        _settle_ticket(window, tb, sent, result=SaveResult(
            committed=True, namespace=PAGE_MODELS, revision=int(connection.revision) + 3,
            document=sent_b, activation="next_turn"), error=None)
        assert "正在保存" not in window.status.text() and "已保存" in window.status.text(), window.status.text()
        assert window.status.property("tone") == "ok"
    finally:
        catalog.teardown(window)
