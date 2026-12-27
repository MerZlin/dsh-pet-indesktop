"""C2 顶栏选择、取消、窄窗与用量的离屏回归。"""
from __future__ import annotations

import pytest

pytest.importorskip('PySide6')
from PySide6.QtCore import QPoint, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QLabel, QMenu

from pet.assistant import context_ring, conversation_usage, harness_session, mode_chip, model_switcher
from pet.assistant.harness_usage import TurnTotals
from tests.test_assistant_context_ring import _close, _shown
from tests.test_assistant_model_menu_grouping import Connection, Panel, _document
from tests.test_assistant_panel import _send
import sys

SIZES = ((860, 580), (940, 680), (1440, 900))
TITLE = '十二月项目归档清单与数据核对结果汇总和资料整理工作进度记录第二版'
MODEL = 'deepseek-' + 'production-' * 6 + 'v4-pro'


def settle():
    for _ in range(6):
        QApplication.processEvents()


def reading(window=128000):
    return context_ring.ContextComposition(system=5000, tools=2000, history=3000, tail=2000,
                                          estimated=True, window=window)


def fill(panel, path, model=MODEL):
    path.mkdir(exist_ok=True)
    panel.config.set('chat_agent_write_root', str(path))
    settings = panel.config.chat_settings()
    settings.active_config.model = model
    panel.config.set_chat_settings(settings)
    panel.refresh_status()
    view = conversation_usage.ConversationView(
        latest_assembly=reading(), turns=(('t', {}),), roles_pending=True,
        totals=TurnTotals(requests=2, input=34000, output=1300, measured=1, missing=1,
                          cached=1200, cache_reported=1, cache_unreported=1))
    panel.context_ring.set_view(view)
    conversation_usage.apply_label(panel.usage_label, view.text(), view.detail())
    settle()


def conversation(panel, service):
    rid = _send(panel, service, '周报整理到哪一步了？')
    service.finished.emit(rid, '已经核对了本周的记录，下一步整理归档清单。')
    settle()
    assert panel.rename_session(panel.current_session_id(), TITLE)
    panel._sync_header_title()
    settle()


@pytest.fixture
def panel(tmp_path, monkeypatch):
    monkeypatch.setenv(harness_session.ENGINE_ENV, 'off')
    window, service, _ = _shown(tmp_path, *SIZES[0])
    try:
        conversation(window, service)
        yield window
    finally:
        window.mode_menu().hide()
        window.workspace_menu.hide()
        _close(window)


def test_long_names_leave_room_for_title_and_controls(panel, tmp_path):
    directory = tmp_path / ('项目周报' * 12 + '归档')
    fill(panel, directory)
    for size in (*SIZES, SIZES[0]):
        panel.resize(*size)
        settle()
        title, workspace, model = panel.title_label, panel.workspace_button, panel.status_label
        assert panel.size().toTuple() == size
        assert title.width() >= title.fontMetrics().horizontalAdvance('周报…')
        assert title.toolTip() == TITLE or title.text() == TITLE
        assert str(directory) in workspace.accessibleName()
        assert MODEL in model.accessibleName()
        for button, suffix in ((workspace, '归档'), (model, 'v4-pro')):
            assert button.text().endswith(suffix)
            assert button.sizeHint().width() <= button.width(), button.text()
        badge = panel.exec_trust_badge
        assert badge.width() >= badge.sizeHint().width()
        assert badge.mapTo(panel, badge.rect().topRight()).x() < panel.minimize_button.mapTo(panel, QPoint()).x()
        assert panel.usage_label.mapTo(panel, QPoint()).y() > panel.composer.mapTo(
            panel, panel.composer.rect().bottomLeft()).y()
        assert panel.usage_label.text() == "用量明细"
        assert panel.usage_label.accessibleName() in panel.usage_label.toolTip()


def test_partial_usage_wraps_without_losing_unknowns(panel):
    label = panel.usage_label
    text = '本对话 约 35k tokens · 缓存部分未知（1/2 次未报） · 含 1 次无报文（估算） · 子任务用量未提供'
    conversation_usage.apply_label(label, text, '明细')
    settle()
    assert label.wordWrap() and label.height() >= label.heightForWidth(label.width())
    assert label.text() == "用量明细" and text == label.accessibleName()
    assert text in label.toolTip()
    assert label.accessibleDescription() == '明细'
    conversation_usage.apply_label(label, '', '')
    assert label.isHidden() and not label.accessibleName() and not label.accessibleDescription()


def test_unknown_window_estimate_fits_sheet(panel):
    ring = panel.context_ring
    ring.set_view(conversation_usage.ConversationView(latest_assembly=reading(None)))
    sheet = ring.open_sheet()
    try:
        settle()
        assert '估算' in ring.accessibleDescription()
        assert '约' in ring.toolTip() and '%' not in ring.toolTip()
        for label in sheet.findChildren(QLabel):
            if label.isVisible() and not label.wordWrap():
                assert label.width() >= label.fontMetrics().horizontalAdvance(label.text()), label.text()
    finally:
        sheet.hide()


def test_empty_model_has_a_visible_action(panel, tmp_path):
    fill(panel, tmp_path / '资料', '')
    assert '模型' in panel.status_label.text()
    assert '尚未配置模型' in panel.status_label.toolTip()


@pytest.mark.skipif(sys.platform == "darwin", reason="macOS offscreen 菜单/弹窗焦点语义与 Windows 不同")
def test_permission_popup_and_safe_cancel_from_both_entries(panel):
    badge = panel.exec_trust_badge
    menu = panel.mode_menu()
    old = panel.current_mode()
    assert badge.focusPolicy() & Qt.FocusPolicy.TabFocus
    for shortcut in (False, True):
        badge.setFocus()
        if shortcut:
            QTest.keyClick(badge, Qt.Key.Key_M, Qt.KeyboardModifier.AltModifier)
        else:
            QTest.mouseClick(badge, Qt.MouseButton.LeftButton)
        settle()
        assert menu.isVisible() and menu.mode() == old
        assert menu.buttons()[old].hasFocus()
        for confirm in (False, True):
            if confirm:
                menu.buttons()['host-auto'].click()
                settle()
                assert menu.confirm_strip.cancel_button.hasFocus()
            assert panel.rect().contains(panel.mapFromGlobal(menu.frameGeometry().bottomRight()))
        QTest.keyClick(menu.confirm_strip.cancel_button, Qt.Key.Key_Escape)
        settle()
        assert not menu.isVisible() and badge.hasFocus()
        assert panel.current_mode() == old == menu.mode()


def test_custom_permission_clears_previous_check():
    menu = mode_chip.ModeChipMenu()
    menu.set_mode('workspace')
    menu.set_mode(mode_chip.MODE_CUSTOM)
    assert menu.mode() == mode_chip.MODE_CUSTOM
    assert not any(b.isChecked() for b in menu.buttons().values())


def test_model_directory_failure_differs_from_empty(monkeypatch):
    panel = Panel(Connection({}))
    menu = QMenu()
    model_switcher.populate(panel, menu)
    assert menu.actions()[0].text() == '还没有已保存的模型'
    def offline(*args):
        raise OSError('offline')

    monkeypatch.setattr(panel.connection, 'call', offline)
    model_switcher.populate(panel, menu)
    assert [action.text() for action in menu.actions()] == ['暂时无法读取模型目录']
    assert '读取' in menu.actions()[0].text() and not menu.actions()[0].isEnabled()
    assert all(not action.isEnabled() for action in menu.actions())


def test_same_named_connections_remain_distinguishable_and_one_is_checked():
    doc = _document()
    for row in doc['connections']:
        row['label'] = '项目连接' * 24
    panel = Panel(Connection(doc))
    menu = QMenu()
    model_switcher.populate(panel, menu)
    rows = [a for a in menu.actions() if a.text().endswith('gpt-6.2-sol')]
    assert len({a.text() for a in rows}) == 2
    assert menu.sizeHint().width() <= 520
    rows[1].trigger()
    assert panel.connection.document['assistantModelRef']['connectionId'] == 'conn:work'
    assert [a for a in menu.actions() if a.isChecked() and a.data() is None] == [rows[1]]


@pytest.mark.parametrize('window', [None, 10000])
def test_estimate_survives_unknown_window_and_overflow(window):
    composition = reading(window)
    _, percent, _, basis = context_ring.sheet_head(composition)
    assert '估算' in basis
    assert ('窗口未知' in basis) == (window is None)
    assert percent == ('约 120%' if window else '')
    assert '约' in context_ring.role_text('核对', composition, has_totals=True)


def test_switching_sessions_retires_the_open_detail(panel):
    ring = panel.context_ring
    ring.set_view(conversation_usage.ConversationView(latest_assembly=reading()), key='A')
    sheet = ring.open_sheet()
    try:
        assert sheet.isVisible()
        ring.set_view(conversation_usage.ConversationView(latest_assembly=reading(10000)), key='B')
        assert not sheet.isVisible()
        assert '估算' in ring.accessibleDescription()
        assert '估算' in ring.toolTip() and '120%' in ring.toolTip()
    finally:
        sheet.hide()


def test_missing_reading_is_not_evidence_that_role_never_ran(panel):
    ring = panel.context_ring
    ring.set_view(conversation_usage.ConversationView(
        latest_assembly=reading(), role_assemblies=(('核对', None),)))
    ring.select_role('核对')
    sheet = ring.open_sheet()
    try:
        text = ' '.join(label.text() for label in sheet.findChildren(QLabel))
        assert '没有可用的装配读数' in text and '没有跑过' not in text
    finally:
        sheet.hide()
