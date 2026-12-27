"""A2 · 原会话计划、工作区判据、核对回执与两类额度。"""
import os
from dataclasses import replace
from types import SimpleNamespace

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

import pytest

pytest.importorskip('PySide6')

from PySide6.QtCore import QPoint, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QLineEdit, QScrollArea

from pet.assistant import budget_top_up, goal_attest, plan_mode as pm
from pet.assistant.goal_conversation_card import GoalConversationCard, _GoalRow
from pet.assistant.goal_page import SpentLimit
from pet.assistant.plan_card import PlanCard
from pet.assistant.reconcile_card import ReconcileCard
from tests.test_assistant_goal_conversation import (
    Owner, _button, _model, _texts, _visible_buttons, _wait_for_update, attest_identity_source,
)
from tests.test_assistant_goal_waiting_review import MANUAL_STATEMENT, WaitingReviewConnection
from tests.test_assistant_panel import _panel, _pump_deferred

app = QApplication.instance() or QApplication([])


def test_plan_readonly_and_rendered_revision():
    card = PlanCard()
    seen = []
    card.approve_requested.connect(seen.append)
    draft = pm.PlanSnapshot(state=pm.STATE_PLANNING, present=True, steps=('查资料', '写报告'),
                            goal='报告' + 'A' * 160, revision=4)
    try:
        for state in (pm.STATE_PLANNING, pm.STATE_AWAITING_APPROVAL):
            card.render(replace(draft, state=state))
            assert '第 4 版' in card.meta_label.text()
            assert all(word in card.hint_label.text() for word in ('只读', '写', '删', '执行命令'))
            assert card.minimumSizeHint().width() < 540
            card.approve_button.click()
        assert seen == [4]
        assert '第 4 版' in card.approve_button.accessibleDescription()
        card.render(replace(draft, status=pm.STATUS_APPROVED, state=pm.STATE_EXECUTING,
                            steps=('写报告',)))
        assert card.text().count('已批准') == 1 and '只读' not in card.text()
        assert card.steps_layout.count() == 1
        card.approve_button.click()
        assert seen == [4]
    finally:
        card.deleteLater()


def test_review_signs_one_criterion_and_resume_is_separate():
    goal, = _model(WaitingReviewConnection(), Owner()).load().cards()
    calls = []
    row = _GoalRow(goal, lambda *args: calls.append(args))
    row.show()
    try:
        text = '\n'.join(_texts(row))
        assert text.count(MANUAL_STATEMENT) == 1
        assert '人工核对' in text and '[manual]' not in text and '不代替签认' in text
        assert '目标属于当前工作区' in text
        sign = _button(row, '签认')
        note = row.findChild(QLineEdit)
        for invalid in ('', '  ', '中' * goal_attest.CONFIRMATION_MAX_BYTES):
            note.setText(invalid)
            assert not sign.isEnabled()
        note.setText('看过原表')
        assert abs(sign.mapTo(row, QPoint()).y() - note.mapTo(row, QPoint()).y()) < 8
        QTest.keyClick(sign, Qt.Key.Key_Space)
        assert calls == [('attest', goal.goal_id, goal.criteria[-1].criterion_id, '看过原表')]
        row.disclosure.click()
        _button(row, '继续').click()
        assert calls[-1] == ('resume', goal.goal_id)
    finally:
        row.close()


@pytest.mark.parametrize('size', [(860, 580), (940, 680), (1440, 900)])
def test_long_review_reaches_note_without_losing_messages(tmp_path, size):
    panel, _, cfg = _panel(tmp_path)
    owner = Owner()
    conn = WaitingReviewConnection()
    conn.goals[0]['acceptance']['criteria'][-1]['statement'] = '报告核对' * 240 + 'X' * 200
    try:
        panel.resize(*size)
        panel.show()
        sid = panel.current_session_id()
        pm.enter(cfg, sid, goal='整理')
        pm.submit(cfg, sid, ('整理材料',))
        panel._refresh_plan_ui()
        card = GoalConversationCard(lambda: conn, lambda link: attest_identity_source(owner, link))
        panel.activity_dock.set_widget('goals', card)
        _wait_for_update(card, card.refresh)
        for _ in range(5):
            app.processEvents()
        assert panel.size().toTuple() == size
        assert panel.conversation.viewport().height() >= 160
        scroll = card.findChild(QScrollArea)
        assert scroll and scroll.verticalScrollBar().maximum() > 0
        assert scroll.horizontalScrollBar().maximum() == 0
        edit = card.findChild(QLineEdit)
        edit.setFocus()
        edit.setText('复查了资料')
        QTest.keyClick(edit, Qt.Key.Key_Tab)
        app.processEvents()
        sign = _button(card, '签认')
        assert sign.hasFocus()
        assert scroll.viewport().rect().contains(sign.mapTo(scroll.viewport(), sign.rect().center()))
        assert conn.methods() == ['goal.list']
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_short_review_note_is_in_initial_view():
    conn = WaitingReviewConnection()
    owner = Owner()
    card = GoalConversationCard(lambda: conn, lambda link: attest_identity_source(owner, link))
    try:
        card.resize(544, 580)
        _wait_for_update(card, card.refresh)
        card.show()
        app.processEvents()
        sign = _button(card, '签认')
        assert sign.visibleRegion().boundingRect() == sign.rect()
    finally:
        card.close()


def test_unknown_reconcile_is_first_item_only_and_receipt_cannot_resubmit():
    calls = []
    items = [{'operationId': f'op:{n}', 'turnId': 'turn:9', 'target': 'C:/' + 'x' * 140}
             for n in (1, 2)]
    card = ReconcileCard(None, pending=items, detail='上一轮终态：stopped',
                         on_reconcile=lambda *args: calls.append(args), on_dismiss=None)
    card.show()
    try:
        visible = '\n'.join(_texts(card))
        assert all(x in visible for x in ('必填', '不会重放', 'turn:9', '本次核对', 'op:2'))
        assert card.minimumSizeHint().width() < 540
        card.note_edit.setText('  ')
        assert not card.confirm_button.isEnabled()
        card.note_edit.setText('暂时查不到')
        assert '先写' not in card.confirm_button.toolTip()
        card.confirm_button.click()
        assert calls == [(items[0], 'unknown', '暂时查不到')]
        card.show_result('用户自述，仍未知，产品未验证。')
        card.confirm_button.click()
        assert len(calls) == 1 and not card.confirm_button.isEnabled()
        assert '暂时查不到' in '\n'.join(_texts(card))
        assert card.dismiss_button.accessibleName() == card.dismiss_button.text()
    finally:
        card.close()


def test_machine_receipt_does_not_attribute_an_unsubmitted_draft():
    card = ReconcileCard(None, pending=[{'operationId': 'op:7'}], on_reconcile=None,
                         on_dismiss=None)
    try:
        card.show()
        card.note_edit.setText('尚未提交的猜测')
        card.show_result('机器只读核验，文件存在。')
        text = '\n'.join(_texts(card))
        assert '机器只读核验' in text and '尚未提交的猜测' not in text
        assert not card.confirm_button.isEnabled()
    finally:
        card.close()


def test_goal_and_single_turn_budgets_have_distinct_scope():
    goal, = _model(WaitingReviewConnection(), Owner()).load().cards()
    limit = SpentLimit('turns', 'turns', 'maxTurns', '续作轮数', '轮', 3, 3)
    row = _GoalRow(replace(goal, status='active', exhausted_limits=(limit,)), lambda *_: None)
    row.show()
    try:
        text = '\n'.join(_texts(row))
        assert '目标额度' in text and '证据' in text and '当前' in text
        assert not _visible_buttons(row, '继续') and '可继续' not in text
        assert not _button(row, '加预算并继续').isEnabled()
        assert '新开一轮' not in text
        offer = budget_top_up.offer(SimpleNamespace(
            is_terminal=True, turn_id='turn:1', terminal_state='budget_exhausted',
            summary='请求次数用完了', reason_codes=('budget_user_limit',),
            harness_reason_codes=({'code': 'budget_user_limit', 'detail': ''},),
            pending_items=()), None)
        assert offer is not None
        assert '本轮额度' in offer.title and '请求次数用完了' in offer.title
        assert offer.detail == '达到本轮追加的请求上限'
        assert '**' not in offer.detail
        assert '新开一轮' in offer.keep_text and '8 次请求' in offer.action_text
    finally:
        row.close()
