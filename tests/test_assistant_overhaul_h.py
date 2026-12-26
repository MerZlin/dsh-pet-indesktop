"""授权与终态的真实决策坞、问题行和回执。"""
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QPoint, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QLabel, QTextEdit

from pet.assistant import harness_lane as lane_mod
from pet.harness_client import HarnessRpcError
from pet.harness_client.errors import RpcCode
from tests.test_assistant_decision_priority import _lane, _pump_deferred, _shell, app
from tests.test_assistant_harness_w2_ui2a import _ApprovalTurn

SIZES = [(860, 580), (940, 680), (1440, 900)]
TARGET = 'D:/workspace/资料  备份/' + 'long-unbroken-folder-' * 9 + '/报告/card-allow.txt'
PATCH = '--- a/card-allow.txt\r\n+++ b/card-allow.txt\r\n@@ -1 +1 @@\r\n-旧\r\n+新\r\n'


def approval(target=TARGET, *, summary=None, child='', options=('allow', 'deny'), **fields):
    summary = summary if summary is not None else f'fs.write: fs.write on {target}'
    request = SimpleNamespace(request_id='request:write', summary=summary, options=options,
                              child_task=child, raw=dict(toolName='fs.write', normalizedTarget=target,
                                                       summary=summary, **fields))
    return SimpleNamespace(pending_approvals=(request,))


@pytest.fixture
def panel(tmp_path):
    window, _, _ = _shell(tmp_path, *SIZES[0])
    window._add_bubble('user', '请更新项目报告。')
    yield window
    window.close()
    window.deleteLater()
    _pump_deferred()


def mount(lane, view):
    lane._sync_approval_card(view)
    _pump_deferred()
    return lane._approval_card


def visible_text(card):
    return '\n'.join([label.text() for label in card.findChildren(QLabel) if label.isVisible()]
                     + [edit.toPlainText() for edit in card.findChildren(QTextEdit) if edit.isVisible()])


@pytest.mark.parametrize('size', SIZES)
def test_structured_target_once_and_original_available(panel, size):
    panel.resize(*size)
    view = approval()
    card = mount(_lane(panel), view)
    assert '写入「card-allow.txt」' in card.question_text()
    assert TARGET not in card.question_text()
    assert visible_text(card).count(TARGET) == 1
    assert '仅操作摘要' in card._diff_display.toPlainText()
    assert not card.view_changes.isVisible()
    assert card._diff_display.horizontalScrollBar().maximum() == 0
    assert card._diff_display.verticalScrollBar().maximum() == 0
    assert '同一版本' in card.info_label.text()
    assert card.deny_button.hasFocus()
    scroll = panel.decision_dock.scroll_area()
    assert scroll.horizontalScrollBar().maximum() == 0
    for button in (card.deny_button, card.allow_button):
        assert scroll.viewport().rect().contains(button.mapTo(scroll.viewport(), QPoint()))
    card.view_original.click()
    _pump_deferred()
    original = card.original_display
    assert original.isVisible() and original.isReadOnly()
    original.selectAll()
    assert original.createMimeDataFromSelection().text() == view.pending_approvals[0].summary


def test_different_sources_keep_distinct_paths_and_preview(panel):
    summary = '写入 D:/other/card-allow.txt\r\n  保留末尾空格  '
    change = '预览：' + '对照' * 160 + '\r\n末尾'
    card = mount(_lane(panel), approval(summary=summary, changeSummary=change, child='task:9'))
    shown = visible_text(card)
    assert TARGET in shown and 'D:/other/card-allow.txt' in shown and '末尾' in shown
    assert '来自子任务 task:9' in shown and lane_mod.APPROVAL_SCOPE_FACT in shown
    card.view_original.click()
    assert summary in card.original_display.source and change in card.original_display.source


def test_diff_and_source_survive_reprojection_without_approving(panel):
    lane = _lane(panel)
    view = approval(patch=PATCH, changeSummary='替换第一行')
    card = mount(lane, view)
    assert TARGET in visible_text(card) and '替换第一行' in visible_text(card)
    assert '仅操作摘要' not in visible_text(card)
    assert card._preview.verticalScrollBar().maximum() == 0
    assert panel.decision_dock.scroll_area().verticalScrollBar().maximum() == 0
    card.view_changes.click()
    _pump_deferred()
    card._diff_display.selectAll()
    assert mount(lane, view) is card
    assert card._diff_display.isVisible() and card._diff_display.textCursor().hasSelection()
    assert card._diff_display.createMimeDataFromSelection().text() == PATCH
    assert not card.is_resolved()
    mount(lane, approval(diff='@@ 只是说明'))
    assert not card.view_changes.isVisible() and '仅操作摘要' in visible_text(card)


def test_unstructured_summary_does_not_infer_target(panel):
    view = approval(summary='run on this on another: example')
    view.pending_approvals[0].raw = {}
    card = mount(_lane(panel), view)
    assert 'this on another' not in card.question_text()
    assert 'run on this on another: example' in visible_text(card)


@pytest.mark.parametrize('gesture', ['allow', 'deny', 'escape', 'identity'])
def test_decision_receipt(panel, gesture):
    lane = _lane(panel)
    error = HarnessRpcError(int(RpcCode.NOT_ATTACHED), 'not_attached', 'wrong identity')
    turn = _ApprovalTurn(error if gesture == 'identity' else None)
    lane.turn = turn
    card = mount(lane, approval())
    QTest.keyClick(card.deny_button, Qt.Key.Key_Return)
    assert not turn.calls
    if gesture == 'escape':
        QTest.keyClick(card.deny_button, Qt.Key.Key_Escape)
    elif gesture == 'deny':
        card.deny_button.click()
        assert turn.calls == []
        card.deny_button.click()
    else:
        card.allow_button.click()
    _pump_deferred()
    decision = 'deny' if gesture in ('deny', 'escape') else 'allow'
    assert turn.calls == [('request:write', decision)]
    assert card.is_resolved() and card.isVisible() and lane._approval_shortcut is None
    assert not card.deny_button.isVisible() and not card.allow_button.isVisible()
    assert not card.view_original.isVisible() and not card.view_changes.isVisible()
    assert panel.decision_dock.height() <= card.height() + 8
    if gesture == 'identity':
        assert '身份' in card.hint_text() and '已允许' not in visible_text(card)
    else:
        assert ('已拒绝' if decision == 'deny' else '已允许') in card.hint_text()
    assert app.platformName() == 'offscreen'


def test_pending_reasons_stay_distinct_and_retain_each_item(panel):
    from dataclasses import replace

    from tests.test_assistant_harness_verification_inconclusive import _inconclusive_projection
    from tests.test_delivered_unverified_surface import _fifth_terminal_view

    lane = _lane(panel)
    notice = panel.attachment_notice
    delivered = _fifth_terminal_view()
    inconclusive = _inconclusive_projection()
    # 「没人判过」两档都不常驻普通对话的问题行（细节留在状态详情/历史气泡里）。
    lane._note_pending_items(inconclusive)
    assert notice.text() == ''
    lane._note_pending_items(delivered)
    assert notice.text() == ''
    assert lane_mod.bubble_terminal_verb(delivered) == 'finish'
    assert lane_mod.bubble_terminal_verb(inconclusive) == 'inconclusive'
    recorded = notice.text(), notice.toolTip()
    lane.on_terminal(replace(inconclusive, session_id='session:elsewhere'))
    assert recorded == (notice.text(), notice.toolTip())
    lane._note_pending_items(replace(delivered, pending_items=()))
    assert not notice.isVisible() and not notice.toolTip()


@pytest.mark.parametrize('reason', ['verification_failed', 'budget_tokens', 'cancelled'])
def test_pending_work_does_not_invent_a_missing_criterion(panel, reason):
    lane = _lane(panel)
    items = ('核对报告日期', '确认附件数量')
    lane._note_pending_items(SimpleNamespace(harness_reason_codes=({'code': reason},), pending_items=items))
    notice = panel.attachment_notice
    assert '2 项待处理' in notice.text()
    assert notice.toolTip().splitlines()[-2:] == list(items)
    assert all(word not in notice.toolTip() + notice.text() for word in ('判据', '独立核验', '已验收'))
