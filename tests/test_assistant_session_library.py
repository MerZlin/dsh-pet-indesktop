# -*- coding: utf-8 -*-
"""Compact brand rail, on-demand session library and horizontal settings navigation."""
from __future__ import annotations

import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6")

from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtWidgets import QHBoxLayout  # noqa: E402

from tests.test_assistant_panel import _panel, _pump_deferred, app  # noqa: E402


def test_session_library_reuses_existing_widgets_and_restores_focus(tmp_path):
    panel, _service, _config = _panel(tmp_path)
    try:
        panel.resize(940, 680)
        panel.show()
        app.processEvents()
        assert panel.sidebar.width() == 64
        assert panel.sidebar.task_log_button.parentWidget() is panel.header
        assert panel._header_row.indexOf(panel.exec_trust_badge) == panel._header_row.indexOf(panel.workspace_button) + 1
        assert panel.status_label.parentWidget() is panel.composer
        assert panel.status_label.menu() is panel.model_menu
        assert panel.composer.height() == 96
        panel.input.setPlainText('文本\n' * 30)
        app.processEvents()
        assert 180 <= panel.composer.height() <= min(220, panel.height() * .35)
        assert panel.input.verticalScrollBar().maximum() > 0
        panel.input.clear()
        app.processEvents()
        assert panel.composer.height() == 96
        assert panel.sidebar.brand_mark.isVisibleTo(panel.sidebar)
        assert not panel.session_list.isVisibleTo(panel)
        panel.sessions_button.setFocus(Qt.FocusReason.OtherFocusReason)
        panel.sessions_button.click()
        app.processEvents()
        assert panel.session_library.isVisibleTo(panel)
        assert panel.session_list.isVisibleTo(panel.session_library)
        assert panel.session_search.hasFocus()
        assert panel.sessions_button.property("open") is True
        assert panel.session_library.close_button.isVisibleTo(panel.session_library)
        panel.session_library.close_button.click()
        app.processEvents()
        assert panel.session_library.isHidden()
        assert panel.sessions_button.hasFocus()
        panel.sessions_button.click()
        app.processEvents()
        QTest.keyClick(panel.session_library, Qt.Key.Key_Escape)
        app.processEvents()
        assert panel.session_library.isHidden()
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_settings_keep_the_brand_rail_and_use_horizontal_categories(tmp_path):
    panel, _service, _config = _panel(tmp_path)
    try:
        panel.open_settings()
        app.processEvents()
        assert panel.sidebar.isVisibleTo(panel)
        nav = panel.settings_host.nav
        assert isinstance(nav.layout(), QHBoxLayout)
        assert nav.height() == 48
        assert panel.settings_host._nav_width() == 0
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()
