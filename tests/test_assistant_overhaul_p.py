"""P · 真实布局、编辑现场与页内保护。"""
import pytest
from PySide6.QtCore import QPoint, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QLineEdit, QScrollArea

from tests.test_assistant_decision_priority import _show_approval
from tests.test_assistant_goal_conversation import Owner, _wait_for_update, attest_identity_source
from tests.test_assistant_goal_waiting_review import WaitingReviewConnection
from tests.test_assistant_panel import _panel, _pump_deferred, _send, app


@pytest.fixture
def window(tmp_path, monkeypatch):
    monkeypatch.setenv('DSH_PET_ASSISTANT_ENGINE', 'off')
    p, service, _ = _panel(tmp_path)
    p.resize(940, 680)
    p.show()
    p.activateWindow()
    _pump_deferred()
    try:
        yield p, service
    finally:
        p.setProperty('petAppExit', True)
        p.close()
        _pump_deferred()


def mount_goal(p):
    from pet.assistant.goal_conversation_card import GoalConversationCard

    owner = Owner()
    conn = WaitingReviewConnection()
    goal = GoalConversationCard(lambda: conn, lambda link: attest_identity_source(owner, link))
    p.activity_dock.set_widget('goals', goal)
    _wait_for_update(goal, goal.refresh)
    return goal


def edges(p, widget):
    x = widget.mapTo(p, QPoint()).x()
    return x, x + widget.width()


def test_docks_share_header_axis_and_leave_visible_text(window, tmp_path):
    p, service = window
    p.resize(860, 580)
    rid = _send(p, service, '整理项目')
    service.finished.emit(rid, '需要核对。\n\n' * 40)
    _pump_deferred()
    goal = mount_goal(p)
    lane, approval = _show_approval(p)
    doc = tmp_path / '说明.txt'
    doc.write_text('资料', encoding='utf8')
    assert p.attachments.add_attachments([doc]) == [doc]
    for size in ((860, 580), (1440, 900), (860, 580), (940, 680)):
        p.resize(*size)
        for text in ('短句', '多行输入\n' * 12):
            p.set_input_text(text)
            _pump_deferred()
            assert p.size().toTuple() == size
            assert p.conversation.isVisible() and goal.isVisible() and approval.isVisible()
            assert p.conversation.viewport().visibleRegion().boundingRect().height() >= 160
            expected = min(960, p.main_frame.width() - 2 * p.content_axis())
            assert abs(p.composer.width() - expected) <= 2
            for widget in (p.activity_dock, p.decision_dock):
                assert edges(p, widget) == edges(p, p.composer)
            assert (edges(p, p.sidebar.task_log_button)[0], edges(p, p.close_button)[1]) == edges(p, p.composer)
            assert edges(p, p.exec_trust_badge)[1] <= edges(p, p.window_controls)[0]
            assert abs(p.send_button.geometry().center().y() - p.attach_button.geometry().center().y()) <= 1
            assert p.conversation.horizontalScrollBar().maximum() == 0
            assert approval.deny_button.hasFocus()
            viewport = p.decision_dock.scroll_area().viewport()
            deny = approval.deny_button
            assert viewport.rect().contains(deny.rect().translated(deny.mapTo(viewport, QPoint())))
            for control, area in [(goal.findChild(QLineEdit), goal.findChild(QScrollArea)),
                                  (approval.deny_button, p.decision_dock.scroll_area())]:
                control.setFocus(Qt.FocusReason.TabFocusReason)
                app.processEvents()
                view = area.viewport()
                assert view.rect().contains(control.mapTo(view, control.rect().center()))
    lane._drop_approval_card()
    assert not p.decision_dock.height()


def test_cancel_delete_restores_focus(window):
    p, service = window
    rid = _send(p, service)
    service.finished.emit(rid, '保留')
    _pump_deferred()
    p.sidebar.show_library()
    p.session_search.setFocus()
    assert not p.delete_session(p.current_session_id())
    assert p.session_delete_confirm.cancel_button.hasFocus()
    p.session_delete_confirm.cancel_button.click()
    assert p.session_search.hasFocus()


def test_page_returns_to_original_control_without_replacing_a_newer_draft(window):
    p, _ = window
    p.set_input_text('编辑中')
    p.attach_button.setFocus()
    p.open_task_log()
    assert p.page_back_button().hasFocus()
    p.back_to_conversation()
    assert p.attach_button.hasFocus()
    p.input.setFocus()
    p.open_task_log()
    p.set_input_text('更新后的草稿')
    p.back_to_conversation()
    assert p.input_text() == '更新后的草稿' and p.input.hasFocus()


@pytest.mark.parametrize('key', [Qt.Key.Key_Return, Qt.Key.Key_Escape])
def test_close_click_and_repeat_close_return_focus_without_settling(window, key):
    p, service = window
    rid = _send(p, service)
    p.set_input_text('下一句')
    p.input.setFocus()
    QTest.mouseClick(p.close_button, Qt.MouseButton.LeftButton)
    assert p.close_confirm.cancel_button.hasFocus()
    assert not p.close()
    assert p._busy and p.input_text() == '下一句'
    QTest.keyClick(p.close_confirm.cancel_button, key)
    assert not p.close_confirm.is_open()
    assert p.input.hasFocus() and p._busy and p.input_text() == '下一句'
    service.finished.emit(rid, '答复')
    _pump_deferred()
    assert not p._busy and len(service.sent) == 1


def test_busy_close_preserves_role_and_composer_drafts(tmp_path):
    from tests.test_assistant_overhaul_s5 import School, opened

    store = School()
    with opened(tmp_path, store, (1440, 900)) as (p, fish):
        p.back_to_conversation()
        rid = _send(p, p.service)
        p.set_input_text('草稿保留')
        p.open_settings()
        p.settings_host.select('fish')
        _pump_deferred()
        fish.school_switch.click()
        assert fish.wait_for_idle(5.0)
        assert fish.school_switch.isChecked() is False
        assert not fish.has_unsaved_draft()
        assert store.document['fishSchool'] == {'enabled': False}
        fish.school_switch.setFocus()
        app.processEvents()
        assert fish.school_switch.hasFocus()
        QTest.mouseClick(p.close_button, Qt.MouseButton.LeftButton)
        p.close_confirm.cancel_button.click()
        assert fish.school_switch.hasFocus()
        assert fish.school_switch.isChecked() is False
        p.back_to_conversation()
        assert p.input_text() == '草稿保留' and p._busy
        p.service.finished.emit(rid, '完成')
        _pump_deferred()
