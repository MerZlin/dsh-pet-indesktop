"""关窗与发送交接必须保留尚未交出去的输入。"""
import time
from collections import Counter
from pathlib import Path

import pytest
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from shiboken6 import isValid

from pet.assistant import attachment_ref, draft_store, entry, message_recall, turn_journal
from pet.assistant.turn_queue import ComposerOwner
from pet.harness_client.errors import HarnessRpcError
from tests import test_assistant_harness_queue_identity as online
from tests import test_assistant_panel as ui
from tests import test_assistant_release_candidate_regressions as rc
from tests.assistant_qt_support import wait_for_qt
from tests.test_assistant_close_reopen import _Instance

history = online.history
A, B = online.A, online.B


def _store(panel, owner):
    return draft_store.DraftStore(panel.config, owner.draft_key, owner_session_id=owner.session_id,
                                  branch_id=owner.branch_id)


@online.pytestmark
@pytest.mark.parametrize('saved,change', [(False, True), (True, True), (True, False)])
def test_close_merges_by_loaded_owner(history, tmp_path, monkeypatch, saved, change):
    panel, lane, _ = history
    config = panel.config
    online._switch(panel, lane)
    b = panel._composer_owner()
    b_doc = rc._attachment(tmp_path, 'b.txt')
    assert panel.add_attachments([b_doc])
    online._queue(panel, 'B queued')
    panel.set_input_text('B draft')
    assert panel.select_session(A)
    main = panel._composer_owner()
    queued = rc._attachment(tmp_path, 'queued.txt')
    edited = rc._attachment(tmp_path, 'edited.txt')
    assert panel.add_attachments([queued])
    online._queue(panel)
    panel.hold_queue()
    if saved:
        panel.set_input_text('saved')
        assert panel._stash_draft()
    panel.set_input_text('edited')
    assert panel.add_attachments([edited])
    fork = _store(panel, ComposerOwner(A, 'branch:other'))
    assert fork.write('fork draft').saved
    if change:
        assert message_recall.remember_branch(config, A, fork.branch_id)
        assert panel._composer_owner() != main
    writes = Counter()
    write = draft_store.DraftStore.write

    def record(store, *args, **kwargs):
        writes[store.session_id] += 1
        return write(store, *args, **kwargs)

    monkeypatch.setattr(draft_store.DraftStore, 'write', record)
    assert panel.close()
    ui._pump_deferred()
    assert not isValid(panel)
    reopened = ui.asst_panel.AssistantPanel(config, service=ui._FakeService())
    try:
        assert reopened.select_session(A)
        assert reopened.input_text() == 'edited\n\n' + online.RAW, writes
        assert reopened.attachment_paths == [edited, queued]
        assert reopened.select_session(B)
        assert reopened.input_text() == 'B draft\n\nB queued'
        assert reopened.attachment_paths == [b_doc]
        assert fork.read().draft.text == 'fork draft'
        assert writes[main.draft_key] == writes[b.draft_key] == 1
    finally:
        online.ui._release(reopened)


@pytest.mark.parametrize('mode', ['done', 'esc', 'prior', 'empty'])
def test_release_requires_final_flush(tmp_path, monkeypatch, mode):
    panel, service, config = rc._old_panel(tmp_path)
    instance = _Instance(config)
    instance.assistant_panel = panel
    finished, destroyed, attempts = [], [], []
    panel.finished.connect(lambda result: entry._forget(instance, panel))
    panel.finished.connect(lambda result: finished.append((result, panel._release_committed)))
    panel.destroyed.connect(lambda: destroyed.append(True))
    a, b = rc._two_local_sessions(panel)
    target = draft_store.DraftStore(config, a)
    write = turn_journal._supplement_write

    def fail_a(path, data):
        if Path(path) == target.path:
            attempts.append(True)
            return False
        return write(path, data)

    try:
        if mode != 'empty':
            rc._queue_foreign_a_message(panel, a, b)
            panel.hold_queue()
        else:
            assert panel.select_session(b)
        monkeypatch.setattr(turn_journal, '_supplement_write', fail_a)
        panel.show()
        if mode == 'done':
            panel.done(0)
        else:
            if mode == 'prior':
                assert not panel.flush_queue_to_input().ok
            rid = ui._send(panel, service, 'B running')
            assert panel._busy
            panel.set_input_text(rc.B_DRAFT_TEXT)
            QTest.keyClick(panel.input, Qt.Key.Key_Escape)
            assert not panel.isVisible() and panel._hidden_while_busy
            assert bool(attempts) == (mode == 'prior')
            ui._note_generation_done(panel)
            service.finished.emit(rid, 'B finished')
            if mode == 'esc':
                assert wait_for_qt(lambda: bool(attempts))
            else:
                assert wait_for_qt(lambda: finished or (attempts and not panel._hidden_while_busy
                                                        and not panel._deferred_release))
        ui._pump_deferred()
        assert draft_store.DraftStore(config, b).read().draft.text == rc.B_DRAFT_TEXT
        if mode != 'empty':
            assert attempts == [True]
            assert isValid(panel) and instance.assistant_panel is panel, (finished, destroyed)
            assert not service.detached and not finished and not destroyed
            assert not panel._release_scheduled and not panel._release_committed
            assert not panel._deferred_release and not panel._hidden_while_busy
            entry.open_panel(instance)
            assert instance.assistant_panel is panel and panel.isVisible()
            assert panel.queued_items() == (rc.A_QUEUE_TEXT,) and panel.queue_held()
            monkeypatch.setattr(turn_journal, '_supplement_write', write)
            panel.done(0)
            ui._pump_deferred()
            assert target.read().draft.text == rc.A_QUEUE_TEXT
        assert finished == [(0, True)] and destroyed == [True] and service.detached
        assert instance.assistant_panel is None
    finally:
        if isValid(panel):
            panel.deleteLater()
            ui._pump_deferred()


def _external_fork(lane):
    assistant = lane.assistant()
    turn = lane.history[-1].turn_id
    anchor = next(e['eventId'] for e in online.events(8) if e['category'] == 'user_intent'
                  and e['identity']['turnId'] == turn)
    report = assistant.client().recall(assistant.identity(A), anchor_event_id=anchor, turn_id=turn)
    assert report.forked
    return ComposerOwner(A, report.branch_id)


@online.pytestmark
@pytest.mark.parametrize('saved', [False, True])
@pytest.mark.parametrize('outcome', ['subscribe', 'refused', 'accepted'])
def test_unknown_editor_waits_for_acceptance(history, tmp_path, monkeypatch, saved, outcome):
    # 本条测草稿/订阅与提交交接，不测附件卡死阈值：放宽准备停滞上限，避免满载 CI 准备期误杀挡在发送前
    monkeypatch.setattr("pet.prepare_wait.stall_window", lambda: 30.0)
    panel, lane, _ = history
    main = panel._draft_store()
    assert main.write('main draft').saved
    fork = _external_fork(lane)
    store = _store(panel, fork)
    other = rc._attachment(tmp_path, 'fork.txt')
    if saved:
        assert store.write('fork draft', refs=[attachment_ref.make_ref(other)]).saved
    registry = message_recall._branches_path(panel.config)
    registry.write_bytes(b'{')
    message_recall.reset_memory()
    panel._restore_draft()
    assert panel._draft_store() is None and not panel._composer_owner().branch_id
    panel.set_input_text('  unsent  ')
    assert panel.add_attachments([rc._attachment(tmp_path, 'unsent.txt')])
    assert wait_for_qt(lambda: not panel.preparing_attachments())
    panel._set_composer_cursor(3)
    assert wait_for_qt(lambda: not panel._busy and lane.turn is None and lane.pending_question() is None,
                       budget=15)
    # recall fork 触发的分支/历史回执经订阅线程异步投到 Qt 队列；wait_for_qt 在条件已成立时
    # 直接返回不泵事件，残留信号若落到 send_message 的嵌套循环里会推进 _composer_epoch，
    # 让准备阶段按 stale 拒发而根本走不到 subscribe。先泵到会话/输入代次连续多轮不变。
    prev_ctx, stable = None, 0
    settle_deadline = time.monotonic() + 10.0
    while time.monotonic() < settle_deadline and stable < 5:
        ui._pump_deferred()
        cur_ctx = (panel._current_session_id(), panel._composer_epoch, lane._context_token())
        stable = stable + 1 if cur_ctx == prev_ctx else 0
        prev_ctx = cur_ctx
    assert stable >= 5, 'composer/context did not settle before send'
    before = panel._composer_state()
    client = lane.assistant().client()
    seen = []
    lane.unwatch_questions()
    submit = client.submit

    subscribe = client.subscribe

    def reject_subscription(callback):
        if 'watch_questions' not in callback.__qualname__:
            return subscribe(callback)
        seen.append(panel._composer_state())
        raise ConnectionError('subscribe failed')

    def observe(submission, **kwargs):
        assert fork.matches(submission.identity)
        seen.append(panel._composer_state())
        if outcome == 'refused':
            raise HarnessRpcError(-32000, 'denied', 'refused')
        return submit(submission, **kwargs)

    if outcome == 'subscribe':
        monkeypatch.setattr(client, 'subscribe', reject_subscription)
    monkeypatch.setattr(client, 'submit', observe)
    panel.send_message()
    if outcome == 'accepted':
        assert lane.turn is not None and fork.matches(lane.turn.identity)
        assert wait_for_qt(lambda: lane.pending_question() is not None)
        lane.pending_question()._skip.click()
        assert wait_for_qt(lambda: not panel._busy)
        assert panel._composer_owner() == fork
        assert panel.input_text() == ('fork draft' if saved else '')
        assert panel.attachment_paths == ([other] if saved else [])
    else:
        assert lane.turn is None and not panel._busy
        assert panel._composer_state() == before
        assert not panel._composer_owner().branch_id and not panel._stash_draft()
    assert seen == [before], (seen, panel._busy, lane.turn, lane.pending_question(), panel.input_text(), panel.state_text())
    assert main.read().draft.text == 'main draft'
    assert registry.read_bytes() == b'{'
    if saved:
        assert store.read().draft.text == 'fork draft'
    else:
        assert store.read().state == draft_store.READ_MISSING
