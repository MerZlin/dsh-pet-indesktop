"""Astra C02 / C03 / C06：编辑区只交出写入或受理成功的内容。"""
from dataclasses import replace
from pathlib import Path
from threading import Event

import pytest
from PySide6.QtCore import Qt, QTimer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication
from shiboken6 import isValid

from pet.assistant import attachment_ref, draft_store, message_recall, turn_journal
from pet.chat import attachments, question_card
from pet.harness_client.errors import HarnessRpcError
from tests import test_assistant_final2_editor_release as editor
from tests import test_assistant_final2_identity_regressions as identity
from tests import test_assistant_panel as ui
from tests import test_assistant_queue_recall as recall
from tests import test_assistant_release_candidate_regressions as rc
from tests.assistant_qt_support import wait_for_qt
import sys

history = editor.history


@pytest.mark.parametrize('route', ['flush', 'close', 'deferred'])
@pytest.mark.parametrize('body', ['  queued  ', ''])
def test_c02_current_queue_survives_failed_save(tmp_path, monkeypatch, route, body):
    panel, service, _ = rc._old_panel(tmp_path)
    finished, attempts = [], []
    panel.finished.connect(finished.append)
    try:
        panel.show()
        if route == 'deferred':
            rid = ui._send(panel, service, 'running')
        queued = rc._attachment(tmp_path, 'queued.txt')
        assert panel.add_attachments([queued])
        panel.set_input_text(body)
        assert panel.queue_message()
        panel.hold_queue()
        items = panel._turn_queue.items()
        if body:
            panel.set_input_text('edited')
            panel._set_composer_cursor(2)
            assert panel.add_attachments([rc._attachment(tmp_path, 'edited.txt')])
        before = panel._composer_state()
        target = panel._draft_store()
        write = turn_journal._supplement_write

        def fail_current(path, data):
            if Path(path) == target.path:
                attempts.append(data['text'])
                return False
            return write(path, data)

        monkeypatch.setattr(turn_journal, '_supplement_write', fail_current)
        if route == 'deferred':
            QTest.keyClick(panel.input, Qt.Key.Key_Escape)
            assert panel._hidden_while_busy
            ui._note_generation_done(panel)
            service.finished.emit(rid, 'finished')
            assert wait_for_qt(lambda: finished or (attempts and not panel._hidden_while_busy
                                                    and not panel._deferred_release))
        elif route == 'close':
            panel.close()
        else:
            flushed = panel.flush_queue_to_input()
            assert not flushed.ok and not flushed.complete and flushed.unwritten == items
            assert flushed == 0
        ui._pump_deferred()
        assert attempts and isValid(panel) and not finished and not service.detached
        assert not panel._release_scheduled and not panel._release_committed
        assert not panel._deferred_release and panel._queue_flush_blocked
        panel.show()
        assert not panel.close()
        ui._pump_deferred()
        assert panel.isVisible() and panel._composer_state() == before
        assert panel._turn_queue.items() == items and panel.queue_held()
        assert panel._queue_paths[items[0].message_id] == (queued,)
        monkeypatch.setattr(turn_journal, '_supplement_write', write)
        assert panel.close()
        ui._pump_deferred()
        assert not isValid(panel) and service.detached and finished == [0]
        draft = target.read().draft
        assert draft.text == ('edited\n\n' + body if body else '')
        assert [ref.name for ref in draft.refs] == (['edited.txt'] if body else []) + [queued.name]
    finally:
        if isValid(panel):
            panel.deleteLater()
            ui._pump_deferred()


def test_c02_close_veto_is_final_for_this_gesture(tmp_path, monkeypatch):
    panel, service, _ = rc._old_panel(tmp_path)
    try:
        panel.show()
        panel.set_input_text('edited')
        target = panel._draft_store()
        attempts = []
        write = turn_journal._supplement_write

        def fail_once(path, data):
            if Path(path) == target.path:
                attempts.append(data['text'])
                if len(attempts) == 1:
                    return False
            return write(path, data)

        monkeypatch.setattr(turn_journal, '_supplement_write', fail_once)
        panel.close()
        ui._pump_deferred()
        assert attempts == ['edited'] and isValid(panel) and panel.isVisible()
        assert not service.detached and panel.close()
        ui._pump_deferred()
        assert not isValid(panel) and target.read().draft.text == 'edited'
    finally:
        if isValid(panel):
            panel.deleteLater()
            ui._pump_deferred()


def test_c02_large_accepted_file_can_return_to_editor(tmp_path):
    panel, _, _ = rc._old_panel(tmp_path)
    try:
        path = rc._attachment(tmp_path, 'long.txt', 'x' * (attachments.MAX_TEXT_TOTAL_CHARS + 1))
        assert panel.add_attachments([path]) and panel.queue_message()
        assert panel.flush_queue_to_input().ok
        assert panel.attachment_paths == [path]
    finally:
        panel.deleteLater()
        ui._pump_deferred()


@pytest.mark.skipif(sys.platform != "win32", reason="非 Windows 准备期嵌套事件循环原生崩溃或时序差异（留专项核查）")
@editor.online.pytestmark
@pytest.mark.parametrize('saved,change,accept', [
    (False, 'edit', True), (True, 'edit', True), (True, 'append', True),
    (False, 'retype', True), (True, 'edit', False), (False, 'none', True),
])
def test_c03_unknown_head_adopts_only_sent_snapshot(history, tmp_path, monkeypatch,
                                                    saved, change, accept):
    panel, lane, _ = history
    main = panel._draft_store()
    assert main.write('main').saved
    fork = editor._external_fork(lane)
    target = editor._store(panel, fork)
    old = rc._attachment(tmp_path, 'old.txt')
    if saved:
        assert target.write('fork', refs=[attachment_ref.make_ref(old)]).saved
    message_recall._branches_path(panel.config).write_bytes(b'{')
    message_recall.reset_memory()
    panel._restore_draft()
    assert panel._draft_store() is None
    sent = rc._attachment(tmp_path, 'sent.txt')
    later = rc._attachment(tmp_path, 'later.txt')
    panel.set_input_text('sent')
    assert panel.add_attachments([sent])
    client = lane.assistant().client()
    submit = client.submit
    observed = []

    def edit():
        if change in ('edit', 'retype'):
            panel.set_input_text('new unsent')
            if change == 'retype':
                panel.set_input_text('sent')
            panel._set_composer_cursor(2)
        if change in ('edit', 'append'):
            assert panel.add_attachments([later])
    if change == 'edit':
        from pet.assistant import harness_context

        entered, edited = Event(), Event()
        build = harness_context.build

        def blocked_build(*args, **kwargs):
            entered.set()
            assert edited.wait(30)
            return build(*args, **kwargs)

        def edit_while_preparing():
            if not entered.is_set():
                QTimer.singleShot(1, panel, edit_while_preparing)
                return
            edit()
            edited.set()

        monkeypatch.setattr(harness_context, 'build', blocked_build)
        QTimer.singleShot(0, panel, edit_while_preparing)

    def before_ack(submission, **kwargs):
        assert fork.matches(submission.identity)
        if change != 'edit':
            edit()
        observed.append(panel._composer_state())
        if not accept:
            raise HarnessRpcError(-32000, 'denied', 'refused')
        return submit(submission, **kwargs)

    monkeypatch.setattr(client, 'submit', before_ack)
    panel.send_message()
    assert len(observed) == 1 and main.read().draft.text == 'main'
    if not accept:
        assert panel._composer_state() == observed[0] and not panel._busy
        assert target.read().draft.text == 'fork' and not panel._composer_owner().branch_id
        return
    assert wait_for_qt(lambda: lane.pending_question() is not None)
    lane.pending_question()._skip.click()
    assert wait_for_qt(lambda: not panel._busy)
    assert panel._composer_owner() == fork
    expected = {'edit': 'new unsent', 'retype': 'sent'}.get(change, '')
    paths = [later] if change in ('edit', 'append') else []
    if saved:
        expected = '\n\n'.join(filter(None, (expected, 'fork')))
        paths.append(old)
    assert panel.input_text() == expected
    assert list(panel.attachment_paths) == paths
    if change in ('edit', 'retype'):
        assert panel.input.textCursor().position() == 2
    if expected or paths:
        draft = target.read().draft
        assert draft.text == expected and [ref.name for ref in draft.refs] == [p.name for p in paths]
    else:
        assert target.read().state == draft_store.READ_MISSING


def test_c03_full_tray_keeps_both_sets_without_sending(tmp_path):
    panel, lane, _, _, _, turn = identity._busy_harness_panel(tmp_path)
    try:
        store = panel._draft_store()
        old = [rc._attachment(tmp_path, f'{i}.txt') for i in range(attachments.MAX_ATTACHMENTS)]
        assert store.write('saved', refs=[attachment_ref.make_ref(path) for path in old]).saved
        later = rc._attachment(tmp_path, 'later.txt')
        panel.set_input_text('sent')
        with panel._submitting_editor(panel.input.document().revision(), ()) as submission:
            assert panel.add_attachments([later])
            submission.identity = turn.identity
            submission.accepted = True
        assert panel.input_text() == 'saved' and panel.attachment_paths == old
        assert panel.queue_held() and panel.queue_count() == 1
        assert panel._turn_queue.items()[0].attachments == (later,)
        assert not panel.flush_queue_to_input().ok
        assert len(store.read().draft.refs) == len(old)
    finally:
        identity._release(panel)


@pytest.mark.parametrize('ctrl', [False, True])
@pytest.mark.parametrize('case', ['text', 'both', 'failed', 'late', 'only'])
def test_c06_question_owns_text_only(tmp_path, monkeypatch, ctrl, case):
    monkeypatch.setattr(attachments, 'CLIPBOARD_IMAGE_DIR', str(tmp_path / 'clipboard'))
    panel, lane, assistant, _, _, turn = identity._busy_harness_panel(tmp_path)
    try:
        lane.on_question(identity._pending_question_request(turn))
        ui._pump_deferred()
        card = lane.pending_question()
        assert card and card.can_answer
        paths = []
        if case != 'text':
            paths = [recall._pasted_png(panel), rc._attachment(tmp_path)]
            assert panel.add_attachments(paths[1:])
            assert attachments.is_clipboard_cache_file(paths[0])
        client = assistant.client()
        if case == 'failed':
            client.failure = 'disconnected'
        elif case == 'late':
            respond = client.respond_question
            monkeypatch.setattr(client, 'respond_question', lambda params: replace(
                respond(params), resolved=False, late=True))
        panel.set_input_text('' if case == 'only' else 'reply')
        assert panel._stash_draft()
        before = panel._composer_state()
        if ctrl:
            panel._send_from_shortcut(panel)
        else:
            QTest.keyClick(panel.input, Qt.Key.Key_Return)
        ui._pump_deferred()
        assert all(path.is_file() for path in paths)
        if case == 'only':
            assert not client.question_answers and card.can_answer and not turn.steer_calls
            if ctrl:
                assert panel.attachment_paths == paths and not panel.queue_count()
            else:
                assert list(panel._turn_queue.items()[0].attachments) == paths
            return
        assert not panel.queue_count() and not turn.steer_calls
        if case in ('failed', 'late'):
            assert panel._composer_state() == before
            assert card.status == (question_card.STATUS_EXPIRED if case == 'late' else '')
            return
        assert [row['answer'] for row in client.question_answers] == ['reply']
        assert card.status == question_card.STATUS_ANSWERED
        assert panel.input_text() == '' and panel.attachment_paths == paths
        read = panel._draft_store().read()
        if paths:
            assert not read.draft.text and [ref.name for ref in read.draft.refs] == [p.name for p in paths]
        else:
            assert read.state == draft_store.READ_MISSING
    finally:
        QApplication.clipboard().clear()
        identity._release(panel)
