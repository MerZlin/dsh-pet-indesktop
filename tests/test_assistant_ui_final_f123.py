# -*- coding: utf-8 -*-
"""Astra UI 终审 F1 / F2 / F3 回归：快捷键作用域、草稿交接回执、Esc 归属。

全部走真实 Qt 面板与 QTest；不启动真实 provider。
"""
from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QEvent, QPoint, Qt  # noqa: E402
from PySide6.QtGui import QInputMethodEvent  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import (  # noqa: E402
    QApplication,
    QLineEdit,
    QMenu,
    QPushButton,
    QTextEdit,
)

from pet.assistant import composer_draft, entry as asst_entry, harness_lane as lane_mod  # noqa: E402
from pet.assistant import inline_surface, turn_journal  # noqa: E402
from pet.assistant.turn_queue import ComposerOwner  # noqa: E402
from pet.assistant.harness_lane import ApprovalCard, HarnessLane  # noqa: E402
from tests.test_assistant_panel import _panel, _pump_deferred  # noqa: E402
from tests.test_assistant_session_draft import _doc, _make_turn, _type, _two_sessions  # noqa: E402

app = QApplication.instance() or QApplication([])


# ------------------------------------------------------------------ 辅助
@pytest.fixture
def window(tmp_path, monkeypatch):
    monkeypatch.setenv('DSH_PET_ASSISTANT_ENGINE', 'off')
    panel, service, _cfg = _panel(tmp_path)
    panel.resize(940, 680)
    panel.show()
    panel.activateWindow()
    _pump_deferred()
    try:
        yield panel, service
    finally:
        panel.setProperty('petAppExit', True)
        panel.close()
        _pump_deferred()


def _approval_view(request_id='request:r', **fields):
    request = SimpleNamespace(
        request_id=request_id, summary='写入 项目笔记.md', options=('allow', 'deny'),
        child_task='', raw={'toolName': 'fs.write', 'normalizedTarget': '项目笔记.md',
                            'summary': '写入 项目笔记.md', **fields},
    )
    return SimpleNamespace(pending_approvals=(request,))


class _ApprovalTurn:
    def __init__(self):
        self.calls = []
        self.pending_approvals = lambda: ()

    def approve(self, request_id, decision):
        self.calls.append((request_id, decision))


def _mount_approval(panel, request_id='request:r'):
    lane = HarnessLane(panel)
    lane.assistant = lambda: None
    lane._sync_approval_card(_approval_view(request_id))
    _pump_deferred()
    card = lane._approval_card
    turn = _ApprovalTurn()
    lane.turn = turn
    answered = []
    card.answered.connect(lambda *args: answered.append(args))
    return lane, card, turn, answered


def _fail_writes_for(monkeypatch, store):
    real = turn_journal._supplement_write
    attempts = []

    def fail(path, body):
        if Path(path) == store.path:
            attempts.append(body.get('text'))
            return False
        return real(path, body)

    monkeypatch.setattr(turn_journal, '_supplement_write', fail)
    return attempts


# ================================================================== F1
@pytest.mark.parametrize('page', ['task_log', 'settings'])
def test_f1_ctrl_enter_is_scoped_to_visible_conversation_editor(window, page):
    panel, _service = window
    panel.set_input_text('draft-A')
    calls = []
    real = panel.send_message

    def spy(*, steer=False, queue=False):
        calls.append((steer, queue))
        return real(steer=steer, queue=queue)

    panel.send_message = spy

    if page == 'task_log':
        panel.open_task_log()
    else:
        panel.open_settings()
    _pump_deferred()
    assert panel.current_page() == page
    back = panel.page_back_button()
    assert back is not None

    controls = [back]
    line_edits = [w for w in panel.findChildren(QLineEdit) if w.isVisible()]
    if line_edits:
        controls.append(line_edits[0])
    multiline = QTextEdit(panel.page_stack.currentWidget())
    multiline.setObjectName('f1-aux-multiline')
    multiline.setFixedHeight(40)
    multiline.show()
    controls.append(multiline)
    _pump_deferred()

    for control in controls:
        control.setFocus(Qt.FocusReason.OtherFocusReason)
        app.processEvents()
        for key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            QTest.keyClick(control, key, Qt.KeyboardModifier.ControlModifier)
            app.processEvents()
            assert calls == [], (page, control, key, calls)
    assert panel.input_text() == 'draft-A', '辅助页按键不许动隐藏草稿'

    panel.back_to_conversation()
    _pump_deferred()
    panel.input.setFocus(Qt.FocusReason.OtherFocusReason)
    app.processEvents()
    QTest.keyClick(panel.input, Qt.Key.Key_Return, Qt.KeyboardModifier.ControlModifier)
    app.processEvents()
    assert calls == [(True, False)]
    panel.set_input_text('draft-A')
    QTest.keyClick(panel.input, Qt.Key.Key_Enter, Qt.KeyboardModifier.ControlModifier)
    app.processEvents()
    assert calls == [(True, False), (True, False)]


def test_f1_aux_shortcut_does_not_dispatch_command_or_question(window):
    panel, _service = window
    panel.set_input_text('/help')
    sent = []
    real_send = panel._send_text
    panel._send_text = lambda text, **kw: sent.append((text, kw)) or real_send(text, **kw)
    panel.open_task_log()
    _pump_deferred()
    back = panel.page_back_button()
    back.setFocus(Qt.FocusReason.OtherFocusReason)
    app.processEvents()
    QTest.keyClick(back, Qt.Key.Key_Return, Qt.KeyboardModifier.ControlModifier)
    QTest.keyClick(back, Qt.Key.Key_Enter, Qt.KeyboardModifier.ControlModifier)
    app.processEvents()
    assert sent == [] and panel.state_text() != '帮助'
    assert panel.input_text() == '/help'


# ================================================================== F2
@pytest.mark.parametrize('b_disabled', [False, True])
def test_f2_failed_write_blocks_new_session_and_keeps_owner_content(tmp_path, monkeypatch,
                                                                    b_disabled):
    panel, service, _cfg = _panel(tmp_path)
    try:
        panel.show()
        first, second = _two_sessions(panel, service)
        assert panel.select_session(first)
        doc = _doc(tmp_path)
        assert panel.add_attachments([doc])
        panel.set_input_text('未发A')
        panel._set_composer_cursor(2)
        owner = panel._composer_owner()
        store = panel._draft_store()
        if b_disabled:
            panel.config.dir = ''
        attempts = _fail_writes_for(monkeypatch, store)

        panel.new_session()
        _pump_deferred()

        assert attempts, '写盘必须真的尝试过'
        assert panel.current_session_id() == first
        assert panel._composer_owner() == owner
        assert panel.input_text() == '未发A'
        assert panel.attachment_paths == [doc]
        assert panel.input.isEnabled() and not panel.input.isReadOnly()
        assert second != first
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_f2_failed_write_blocks_local_online_and_notice_switch(tmp_path, monkeypatch):
    panel, service, _cfg = _panel(tmp_path)
    try:
        panel.show()
        first, second = _two_sessions(panel, service)
        assert panel.select_session(first)
        doc = _doc(tmp_path)
        assert panel.add_attachments([doc])
        panel.set_input_text('未发A')
        owner = panel._composer_owner()
        store = panel._draft_store()
        attempts = _fail_writes_for(monkeypatch, store)

        assert panel.select_session(second) is False
        assert panel.current_session_id() == first and panel._composer_owner() == owner
        assert panel.input_text() == '未发A' and panel.attachment_paths == [doc]

        class _Instance:
            enable_chat = False

        instance = _Instance()
        instance.assistant_panel = panel
        assert asst_entry.reveal_session(instance, second) is False
        assert panel.current_session_id() == first and panel._composer_owner() == owner
        assert panel.input_text() == '未发A' and panel.attachment_paths == [doc]
        assert attempts

        # 线上切换：stash 失败必须在 open_session 之前阻断，回执被消费。
        lane = HarnessLane(panel)
        lane.assistant = lambda: None
        panel._harness_lane = lane
        lane.owns_session = lambda *_a, **_k: True
        opened = []
        lane.open_session = lambda sid, **_kw: opened.append(sid) or True
        before_lane_session = lane.session_id
        reasons = []
        assert lane.open_if_owned('session:target', on_failure=reasons.append) is False
        assert reasons, '失败回执不能只停在提示里'
        assert opened == [] and lane.session_id == before_lane_session
        assert panel.current_session_id() == first and panel._composer_owner() == owner
        assert panel.input_text() == '未发A' and panel.attachment_paths == [doc]
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_f2_failed_write_can_retry_after_storage_recovers(tmp_path, monkeypatch):
    panel, service, _cfg = _panel(tmp_path)
    try:
        panel.show()
        first, second = _two_sessions(panel, service)
        assert panel.select_session(first)
        panel.set_input_text('可重试')
        store = panel._draft_store()
        real_write = turn_journal._supplement_write
        attempts = _fail_writes_for(monkeypatch, store)
        panel.new_session()
        assert panel.current_session_id() == first and panel.input_text() == '可重试'
        assert attempts

        # 只还原这一处写盘注入：monkeypatch.undo() 会连带撤掉 conftest 的
        # DSH_PET_ASSISTANT_ENGINE=off，面板随后懒建 HarnessLane 并切到线上草稿归属。
        monkeypatch.setattr(turn_journal, '_supplement_write', real_write)
        panel.new_session()
        _pump_deferred()
        assert panel.current_session_id() != first
        assert panel.input_text() == ''
        old = composer_draft.store_for_owner(panel, ComposerOwner(first))
        assert old.read().draft.text == '可重试'
        assert panel.select_session(first)
        assert panel.input_text() == '可重试'
    finally:
        panel.deleteLater()
        _pump_deferred()


# ================================================================== F3
def test_f3_aux_page_escape_does_not_deny_hidden_approval(window):
    panel, _service = window
    lane, card, turn, answered = _mount_approval(panel)
    assert card.isVisible()
    panel.open_task_log()
    _pump_deferred()
    back = panel.page_back_button()
    back.setFocus(Qt.FocusReason.OtherFocusReason)
    app.processEvents()
    assert not card.isVisible()
    QTest.keyClick(back, Qt.Key.Key_Escape)
    app.processEvents()
    assert answered == [] and turn.calls == []
    assert panel.current_page() == 'conversation'


def test_f3_inline_confirm_strip_escape_cancels_only_the_strip(window):
    panel, _service = window
    lane, card, turn, answered = _mount_approval(panel)
    strip = inline_surface.InlineConfirmStrip(panel, confirm_text='确认删除')
    strip.ask('要删除这一项吗？')
    _pump_deferred()
    cancelled = []
    strip.cancelled.connect(lambda: cancelled.append(True))
    assert strip.cancel_button.hasFocus() or strip.isVisible()
    strip.cancel_button.setFocus(Qt.FocusReason.OtherFocusReason)
    app.processEvents()
    QTest.keyClick(strip.cancel_button, Qt.Key.Key_Escape)
    app.processEvents()
    assert cancelled == [True] and not strip.is_open()
    assert answered == [] and turn.calls == []
    strip.deleteLater()
    _pump_deferred()


def test_f3_folded_approval_does_not_take_escape(window):
    panel, _service = window
    lane, card, turn, answered = _mount_approval(panel)
    # 折叠的真实形态：另一张决策卡占住展开位时审批卡被折叠（隐藏）。决策坞按
    # SLOT_ORDER 只展开一张，审批优先级最高，所以用切换行把写确认摆出来。
    from pet.assistant import write_confirm as wc

    receipts = []
    wc.mount(panel, wc.write_confirm_copy('create', path='项目/笔记.md'), wc.ALLOW_TEXT,
             lambda *args: receipts.append(args), pytest.fail)
    _pump_deferred()
    assert panel.decision_dock.expanded_key() == 'approval'
    panel.decision_dock._on_switcher_clicked()
    _pump_deferred()
    # 审批被折叠（隐藏），写确认占据展开位。
    assert not card.isVisible()
    assert panel.decision_dock.expanded_key() == 'write-confirm'
    # 页内确认条的 Esc 只收自己这一条，绝不把**隐藏的**审批当成"不允许"。
    strip = panel.decision_dock.cards('write-confirm')[0]
    strip.cancel_button.setFocus(Qt.FocusReason.OtherFocusReason)
    QTest.keyClick(strip.cancel_button, Qt.Key.Key_Escape)
    app.processEvents()
    assert receipts == [(False, 'escape')]
    assert answered == [] and turn.calls == []
    assert not card.is_resolved()


def test_f3_ime_preedit_escape_does_not_deny_approval(window):
    panel, _service = window
    lane, card, turn, answered = _mount_approval(panel)
    panel.input.setFocus(Qt.FocusReason.OtherFocusReason)
    app.processEvents()
    event = QInputMethodEvent('ni', [])
    QApplication.sendEvent(panel.input, event)
    app.processEvents()
    assert panel._ime_composing is True
    QTest.keyClick(panel.input, Qt.Key.Key_Escape)
    app.processEvents()
    assert answered == [] and turn.calls == []
    # 组合态结束后，可见活跃的审批卡仍然能由 Esc 安全拒绝一次。
    QApplication.sendEvent(panel.input, QInputMethodEvent('', []))
    app.processEvents()
    assert panel._ime_composing is False
    QTest.keyClick(panel.input, Qt.Key.Key_Escape)
    app.processEvents()
    assert answered == [('request:r', 'deny')] and turn.calls == [('request:r', 'deny')]


def test_f3_popup_escape_closes_popup_not_approval(window):
    panel, _service = window
    lane, card, turn, answered = _mount_approval(panel)
    menu = QMenu(panel)
    menu.addAction('复制')
    menu.popup(panel.mapToGlobal(QPoint(20, 20)))
    _pump_deferred()
    assert QApplication.activePopupWidget() is menu
    # 弹层是独立窗口、抓住键盘：Esc 归它，真实按下会被路由到弹层而不是面板的审批兜底。
    QTest.keyClick(menu, Qt.Key.Key_Escape)
    _pump_deferred()
    assert answered == [] and turn.calls == []
    assert QApplication.activePopupWidget() is None


def test_f3_escape_on_visible_active_card_denies_once_after_focus_loss(window):
    panel, _service = window
    lane, card, turn, answered = _mount_approval(panel)
    card.deny_button.setFocus(Qt.FocusReason.OtherFocusReason)
    app.processEvents()
    QTest.keyClick(card.deny_button, Qt.Key.Key_Escape)
    app.processEvents()
    assert answered == [('request:r', 'deny')]
    # 失焦/再按一次不能再发第二次。
    panel.input.setFocus(Qt.FocusReason.OtherFocusReason)
    app.processEvents()
    QTest.keyClick(panel.input, Qt.Key.Key_Escape)
    app.processEvents()
    assert answered == [('request:r', 'deny')] and turn.calls == [('request:r', 'deny')]
    assert card.is_resolved() and lane._approval_shortcut is None
