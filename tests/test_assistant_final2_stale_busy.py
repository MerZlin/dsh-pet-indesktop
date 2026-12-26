"""上下文在准备期间切换的拒发收尾：不得把面板留在假忙状态。"""
import pytest
from PySide6.QtCore import QTimer

from pet.assistant import harness_lane as lane_mod
from tests import test_assistant_harness_queue_identity as online
from tests.assistant_qt_support import wait_for_qt

A, B = online.A, online.B
history = online.history
pytestmark = online.pytestmark


def _submits(calls):
    return [sid for method, sid in calls if method in ('session.submit', 'turn.submit')]


def test_stale_context_during_send_assembly_restores_ui_and_allows_resend(history, monkeypatch):
    panel, lane, calls = history
    settled = []
    original_settle = panel._settle_prepare_release

    def settle():
        settled.append(True)
        return original_settle()

    monkeypatch.setattr(panel, '_settle_prepare_release', settle)
    panel.set_input_text('这一句还在输入区')
    calls.clear()
    QTimer.singleShot(0, lane.clear_turn_context)
    panel.send_message()
    assert not panel._busy
    assert lane.turn is None
    assert panel._active_request_id is None
    assert panel.state_text() != lane_mod.SUBMIT_STATE_TEXT, panel.state_text()
    assert '没有发出去' in panel.state_text() and '重新发送' in panel.state_text(), panel.state_text()
    assert panel.state_text() == lane_mod.STALE_DISPATCH_STATE_TEXT
    assert panel.state_label.property('state') == 'failed'
    assert _submits(calls) == []
    assert panel.input_text() == '这一句还在输入区'
    assert not panel.preparing_attachments()
    assert settled
    panel.stop_message()
    assert not panel._busy
    assert panel.state_text() == lane_mod.STALE_DISPATCH_STATE_TEXT
    assert panel.select_session(B)
    assert lane.harness_session_id() == B


def test_stale_context_after_history_prepare_restores_state(history, monkeypatch):
    panel, lane, calls = history
    original = lane._prepare_history_context

    def trigger(*args, **kwargs):
        QTimer.singleShot(0, lane.clear_turn_context)
        return original(*args, **kwargs)

    monkeypatch.setattr(lane, '_prepare_history_context', trigger)
    panel.set_input_text('重读期间上下文变了')
    calls.clear()
    panel.send_message()
    assert not panel._busy
    assert lane.turn is None
    assert panel._active_request_id is None
    assert panel.state_text() != lane_mod.SUBMIT_STATE_TEXT, panel.state_text()
    assert '没有发出去' in panel.state_text() and '重新发送' in panel.state_text(), panel.state_text()
    assert panel.state_text() == lane_mod.STALE_DISPATCH_STATE_TEXT
    assert panel.state_label.property('state') == 'failed'
    assert _submits(calls) == []
    assert panel.input_text() == '重读期间上下文变了'


def test_stale_refusal_keeps_draft_and_resend_after_reread(history):
    panel, lane, calls = history
    panel.set_input_text('草稿保留')
    assert panel._stash_draft()
    calls.clear()
    QTimer.singleShot(0, lane.clear_turn_context)
    panel.send_message()
    assert panel.state_text() != lane_mod.SUBMIT_STATE_TEXT, panel.state_text()
    assert '没有发出去' in panel.state_text() and '重新发送' in panel.state_text(), panel.state_text()
    assert panel.state_text() == lane_mod.STALE_DISPATCH_STATE_TEXT
    assert not panel._busy and lane.turn is None
    assert panel.input_text() == '草稿保留'
    assert panel._draft_store().read().draft.text == '草稿保留'
    assert _submits(calls) == []
    panel.send_message()
    assert _submits(calls) == [A]
    assert lane.turn is not None and wait_for_qt(lambda: lane.pending_question() is not None)
    lane.pending_question()._skip.click()
    assert wait_for_qt(lambda: lane.turn is None and not panel._busy)


def test_old_stale_settlement_does_not_clear_new_turn(history):
    panel, lane, calls = history
    panel.set_input_text('新一轮')
    panel.send_message()
    turn = lane.turn
    active = panel._active_request_id
    state = panel.state_text()
    assert turn is not None and panel._busy and active
    calls.clear()
    lane._settle_stale_dispatch('stale-old-turn')
    assert panel._busy and panel._active_request_id == active
    assert panel.state_text() == state and lane.turn is turn
    assert _submits(calls) == []
    assert wait_for_qt(lambda: lane.pending_question() is not None)
    lane.pending_question()._skip.click()
    assert wait_for_qt(lambda: lane.turn is None and not panel._busy)
