"""设置宿主的纵向合同。量窗口里的文字基线和实际分配给正文的空间。"""

import pytest
from PySide6.QtCore import QPoint, Qt
from PySide6.QtTest import QSignalSpy, QTest
from PySide6.QtWidgets import QAbstractButton, QLabel, QScrollArea

from tests import test_assistant_settings_simplified
from tests.test_assistant_settings_simplified import app

panel = test_assistant_settings_simplified.panel


@pytest.fixture(autouse=True)
def _offline(monkeypatch):
    from pet.assistant import ai_settings_entry, fish_settings
    from pet.assistant.ai_settings_client import ProbeResult

    monkeypatch.setattr(ai_settings_entry, "connection_probe",
                        lambda target: ProbeResult(False, "network_error", "离线"))


def _baseline(widget):
    bounds = widget.contentsRect()
    metrics = widget.fontMetrics()
    y = bounds.top() + (bounds.height() - metrics.height()) // 2 + metrics.ascent()
    return widget.mapTo(widget.window(), QPoint(0, y)).y()


def _settle():
    for _ in range(3):
        app.processEvents()


def _assert_collapsed(host):
    _settle()
    assert not host.save_notice.text() and not host.subpage()
    assert host._body.mapTo(host, QPoint()).y() == host.nav.height()
    assert host.header.height() == host.save_notice.parentWidget().height() == 0
    assert not host.save_notice.isVisible()
    assert host._body.verticalScrollBar().maximum() == 0


def test_primary_content_stays_below_horizontal_nav_on_every_primary_page(panel):
    host = panel.settings_host
    items = host.nav.findChildren(QAbstractButton, "assistant-settings-nav-item")
    assert [item.category_key for item in items] == ["models", "exec", "memory", "fish", "drawer"]
    for size in ((1440, 900), (860, 580), (940, 680), (1440, 900)):
        panel.resize(*size)
        for item in items:
            item.click()
            _settle()
            title = min((label for label in host.findChildren(QLabel, "settings-group-title")
                         if label.isVisible()), key=_baseline)
            single = title.heightForWidth(title.width())
            assert title.wordWrap() is False, (size, item.text(), title.text())
            assert single == title.sizeHint().height(), (
                size, item.text(), title.text(), single, title.sizeHint().height())
            assert title.height() == single, (
                size, item.text(), title.text(), title.height(), single)
            content = host.ai_window().model_overview if item.category_key == "models" else title
            nav_bottom = items[0].mapTo(host, QPoint()).y() + items[0].height()
            content_top = content.mapTo(host, QPoint()).y()
            assert content_top > nav_bottom, (size, item.text(), content_top, nav_bottom)
            _assert_collapsed(host)
            areas = [area for area in host.findChildren(QScrollArea) if area.isVisible()]
            assert all(area.horizontalScrollBar().maximum() == 0 for area in areas)
            assert sum(area.verticalScrollBar().maximum() > 0 for area in areas) <= 1


def test_receipt_expires_without_leaving_a_gap_or_hiding_the_tools_path(panel):
    host = panel.settings_host
    host.select("drawer")
    notice = host.save_notice
    expired = QSignalSpy(notice.expiry.timeout)
    toggle = panel.settings_drawer.rows["chat_agent_tools"]
    toggle.setFocus()
    toggle.click()
    _settle()
    assert notice.isVisible() and notice.text() == "已保存"
    assert notice.height() >= notice.fontMetrics().height()
    assert notice.mapTo(host, QPoint(0, notice.height())).y() <= host._body.mapTo(host, QPoint()).y()
    assert expired.wait(4000)
    assert toggle.hasFocus()
    _assert_collapsed(host)
    notice.show_saved()
    host.open_category("skills")
    _settle()
    assert notice.isVisible() and host._back.isVisible()
    notice.clear()
    _settle()
    assert host._subpage_crumb.isVisible() and host._back.isVisible()
    host._back.setFocus()
    QTest.keyClick(host._back, Qt.Key.Key_Space)
    assert host.current_category() == "drawer"
    _assert_collapsed(host)


def test_keyboard_tools_roundtrip_restores_the_trigger(panel):
    host = panel.settings_host
    host.select("drawer")
    _settle()
    manage = panel.settings_drawer._manage_btn
    manage.setFocus()
    QTest.keyClick(manage, Qt.Key.Key_Space)
    _settle()
    assert host.subpage() == "skills" and host._back.hasFocus()
    QTest.keyClick(host._back, Qt.Key.Key_Space)
    _assert_collapsed(host)
    assert manage.hasFocus()


def test_compact_model_action_is_pinned_even_while_receipt_is_visible(panel):
    panel.resize(860, 580)
    host = panel.settings_host
    window = host.ai_window()
    window.api_key_edit.setText("geometry-only")
    host.save_notice.show_saved()
    _settle()
    button = window.save_key_button
    bar = window.model_scroll.verticalScrollBar()
    assert button.isVisible() and bar.maximum() > 0
    top = button.mapTo(panel, QPoint()).y()
    assert 0 <= top <= panel.height() - button.height()
    bar.setValue(bar.maximum())
    _settle()
    assert button.mapTo(panel, QPoint()).y() == top
    window.api_key_edit.clear()
    host.save_notice.clear()
    _assert_collapsed(host)
