import time
from contextlib import contextmanager

import pytest
from PySide6.QtCore import QTimer

from pet.assistant import harness_context, harness_digest, harness_lane, harness_session, panel as panel_mod
from pet.config import Config
from tests.test_assistant_harness_wiring import app
from tests.test_assistant_panel import _FakeService, _pump_deferred
from tests.test_harness_client_support import harness_binary, isolated, write_script
import sys


@pytest.fixture
def live(tmp_path):
    if harness_binary() is None:
        pytest.skip('requires a built pet-harness')
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    with isolated(tmp_path):
        config = Config(base=tmp_path / 'config-root')
        config.set('assistant_harness_engine', harness_session.ENGINE_STDIO)
        config.set('assistant_harness_script', str(write_script(
            tmp_path, [{'text': 'ack', 'finishReason': 'stop'}] * 5)))
        config.set('assistant_harness_approval', 'allow')
        config.set('assistant_harness_root', str(tmp_path / 'store'))
        config.set('chat_agent_write_root', str(workspace))
        assert config.save()
        yield config, workspace


@contextmanager
def _open(config):
    panel = panel_mod.AssistantPanel(config, service=_FakeService())
    panel.show()
    lane = harness_lane.lane_for(panel)
    try:
        yield panel, lane
    finally:
        from shiboken6 import isValid

        if isValid(panel):
            harness_lane.close_lane(panel)
            panel.deleteLater()
            _pump_deferred()


def _wait(lane, count):
    until = time.monotonic() + 40
    while True:
        app.processEvents()
        assistant = lane._assistant
        if assistant is not None:
            client = assistant.client()
            identity = assistant.identity(lane.harness_session_id())
            if not lane.panel._busy:
                rows = [row for row in client.list_all_sessions() if row.session_id == identity.session_id]
                if rows:
                    events = client.fetch_range(identity, 1, rows[0].last_published_sequence)
                    if sum(e.category == 'turn_terminal' for e in events) >= count:
                        return client, identity, [e for e in events if e.category == 'user_intent']
        assert time.monotonic() < until, lane.panel.state_text()


def _send(panel, raw):
    panel.set_input_text(raw)
    panel.send_message()


def test_editor_change_and_queue_dispatch_keep_original_snapshot(live):
    config, workspace = live
    path = workspace / 'attachment.txt'
    path.write_text('real attachment', encoding='utf-8')
    first = '  第一轮🙂\n现场快照  '
    queued = '  第二句\n排队原话𐐀 '
    with _open(config) as (panel, lane):
        assert panel.add_attachments([path]) == [path]
        def edit():
            if panel.preparing_attachments():
                panel.set_input_text('late edit')
        QTimer.singleShot(0, edit)
        _send(panel, first)
        assert panel.input_text() == 'late edit'
        panel.set_input_text(queued)
        assert panel.queue_message(queued)
        panel.set_input_text('unrelated later text')
        _wait(lane, 1)
        if panel._turn_queue.items():
            assert panel.release_queued()
        client, identity, events = _wait(lane, 2)
        assert [harness_digest.read_original(client, identity, e.envelope['eventId'])
                for e in events] == [first, queued]


def test_cold_attachment_retry_uses_parent_event_not_editor_text(live):
    config, workspace = live
    path = workspace / 'retry.txt'
    path.write_text('retry real attachment', encoding='utf-8')
    raw = '  冷重启🙂\n附件重试  '
    with _open(config) as (panel, lane):
        assert panel.add_attachments([path]) == [path]
        _send(panel, raw)
        _, identity, _ = _wait(lane, 1)
    with _open(config) as (panel, lane):
        assert lane.open_session(identity.session_id)
        panel.set_input_text('not the retry body')
        assert panel.retry_last_turn()
        client, identity, events = _wait(lane, 2)
        assert harness_digest.read_original(client, identity, events[-1].envelope['eventId']) == raw


def test_delete_confirmation_prevents_later_outbound_digest(live, monkeypatch):
    config, _ = live
    raw = '  删除后不可复活 🙂 '
    with _open(config) as (panel, lane):
        _send(panel, raw)
        client, identity, events = _wait(lane, 1)
        key = events[-1].envelope['eventId']
        assert harness_digest.read_original(client, identity, key) == raw
        assert panel.delete_session(identity.session_id) is False
        assert panel.session_delete_confirm.is_open()
        panel.session_delete_confirm.confirm_button.click()
        assert harness_digest.read_original(client, identity, key) is None
        assert not any(row.session_id == identity.session_id for row in client.list_all_sessions())
        sent = []
        original = harness_context.payload_for
        def capture(*args, **kwargs):
            outgoing = original(*args, **kwargs)
            sent.append(outgoing)
            return outgoing
        monkeypatch.setattr(harness_context, 'payload_for', capture)
        panel.new_session()
        _send(panel, 'new request')
        _wait(lane, 1)
        payload, = sent
        assert key not in payload['text']
        assert '删除后不可复活' not in payload['text']


def test_attachment_only_does_not_become_typed_text(live):
    config, workspace = live
    path = workspace / 'alone.txt'
    path.write_text('attachment with no user text', encoding='utf-8')
    with _open(config) as (panel, lane):
        assert panel.add_attachments([path]) == [path]
        _send(panel, '')
        client, identity, events = _wait(lane, 1)
        assert 'userTextRef' not in events[-1].payload
        assert harness_digest.render(client, identity) == ''


@pytest.mark.parametrize('second_attachment', [None, 'different.txt', 'same.txt'])
def test_cold_retry_selects_attachments_of_anchored_turn(live, second_attachment):
    config, workspace = live
    a = workspace / 'same.txt'
    b = workspace / 'different.txt'
    a.write_text('only first attachment', encoding='utf-8')
    b.write_text('only second attachment', encoding='utf-8')
    raw = '  相同正文🙂\n再次输入  '
    with _open(config) as (panel, lane):
        assert panel.add_attachments([a]) == [a]
        _send(panel, raw)
        _wait(lane, 1)
        if second_attachment:
            second = workspace / second_attachment
            assert panel.add_attachments([second]) == [second]
        _send(panel, raw)
        client, identity, events = _wait(lane, 2)
        assert harness_digest.read_original(client, identity, events[-1].envelope['eventId']) == raw
    with _open(config) as (panel, lane):
        assert lane.open_session(identity.session_id)
        panel.set_input_text('not the retry original')
        assert panel.retry_last_turn()
        client, identity, events = _wait(lane, 3)
        assert harness_digest.read_original(client, identity, events[-1].envelope['eventId']) == raw
        content = client.read_blob_text(events[-1].payload['contentRef']['digest'])
        assert ('only first attachment' in content) is (second_attachment == 'same.txt')
        assert ('only second attachment' in content) is (second_attachment == 'different.txt')


def test_cold_retry_refuses_unbound_legacy_attachment(live):
    import json

    config, workspace = live
    path = workspace / 'old.txt'
    path.write_text('legacy attachment', encoding='utf-8')
    raw = '  旧附件账本不猜  '
    with _open(config) as (panel, lane):
        assert panel.add_attachments([path]) == [path]
        _send(panel, raw)
        _, identity, _ = _wait(lane, 1)
        ledger_path = panel._attachment_ledger(identity.session_id).path
    legacy = json.loads(ledger_path.read_text(encoding='utf-8'))
    assert legacy['turns'][0].pop('harness_anchor')
    ledger_path.write_text(json.dumps(legacy), encoding='utf-8')
    with _open(config) as (panel, lane):
        assert lane.open_session(identity.session_id)
        assert not panel.retry_last_turn()
        _, _, events = _wait(lane, 1)
        assert len(events) == 1


def test_history_preparation_cancellation_drops_late_result(live, monkeypatch):
    from threading import Event

    config, _ = live
    entered, release, returned = Event(), Event(), Event()
    original = harness_context.with_history_memory

    def block(*args, **kwargs):
        entered.set()
        assert release.wait(10)
        try:
            return original(*args, **kwargs)
        finally:
            returned.set()

    monkeypatch.setattr(harness_context, 'with_history_memory', block)
    with _open(config) as (panel, lane):
        def stop():
            if entered.is_set():
                panel.stop_message()
                release.set()
            else:
                QTimer.singleShot(4, stop)

        QTimer.singleShot(0, stop)
        _send(panel, '取消后不发送')
        assert returned.wait(10)
        app.processEvents()
        assert not lane._assistant.client().list_all_sessions()
        assert not panel._busy
        assert panel.input_text() == '取消后不发送'


@pytest.mark.parametrize('with_attachment', [False, True])
def test_real_panel_history_memory_uses_worker_in_paired_sends(live, monkeypatch, with_attachment):
    from collections import Counter
    from threading import current_thread, main_thread

    config, workspace = live
    attachment = workspace / 'profile.txt'
    attachment.write_text('real attachment for dispatch', encoding='utf-8')
    owners = []
    payloads = []
    tapped = ('_references', '_original', 'select_scales')

    def tap(name, operation):
        def record(*args, **kwargs):
            owners.append((name, current_thread()))
            return operation(*args, **kwargs)
        return record

    original_payload = harness_context.payload_for
    original_memory = harness_context.with_history_memory

    def capture(*args, **kwargs):
        outgoing = original_payload(*args, **kwargs)
        payloads.append(outgoing)
        return outgoing

    with _open(config) as (panel, lane):
        _send(panel, '作为可见历史的原话')
        _wait(lane, 1)
        for name in tapped:
            monkeypatch.setattr(harness_digest, name, tap(name, getattr(harness_digest, name)))
        monkeypatch.setattr(harness_context, 'payload_for', capture)
        for enabled in (True, False):
            monkeypatch.setattr(harness_context, 'with_history_memory',
                                original_memory if enabled else lambda context, *_: context)
            owners.clear()
            if with_attachment:
                assert panel.add_attachments([attachment]) == [attachment]
            _send(panel, '测量同条件的真实出站')
            client, identity, events = _wait(lane, 2 if enabled else 3)
            key = events[-1].identity.turn_id
            assert len(client.usage(identity, turn_id=key).requests) == 1
            assert ('近期纪要' in payloads[-1]['context']['history']) == enabled
            if enabled:
                counts = Counter(name for name, _ in owners)
                assert counts['_references'] == 2 and counts['select_scales'] == 1
                assert counts['_original'] >= 1
                assert all(owner is not main_thread() for _, owner in owners)
            else:
                assert owners == []
        on, off = payloads
        assert on['context']['structured']['originalUserText'] == off['context']['structured']['originalUserText']
        if with_attachment:
            assert all('real attachment for dispatch' in item['context']['user'] for item in (on, off))
        else:
            assert on['context']['user'] == off['context']['user']


def test_attachment_ledger_write_does_not_occupy_gui_thread(live, monkeypatch):
    from threading import current_thread, main_thread

    from pet.assistant.attachment_store import AttachmentLedger

    config, workspace = live
    attachment = workspace / 'ledger-thread.txt'
    attachment.write_text('ledger worker evidence', encoding='utf-8')
    owners = []
    original = AttachmentLedger.record

    def observe(ledger, *args, **kwargs):
        owners.append(current_thread())
        return original(ledger, *args, **kwargs)

    monkeypatch.setattr(AttachmentLedger, 'record', observe)
    with _open(config) as (panel, lane):
        assert panel.add_attachments([attachment]) == [attachment]
        _send(panel, '采样附件账本线程')
        _wait(lane, 1)
        assert len(owners) == 1
        assert owners[0] is not main_thread(), 'AttachmentLedger.record ran on GUI thread'


def test_closed_assistant_cannot_restart_a_real_connection(live):
    config, _ = live
    with _open(config) as (_panel, lane):
        assistant = lane.assistant()
        client = assistant.client()
        assert client.instance_id
        assistant.close()
        with pytest.raises(harness_session.HarnessUnavailable):
            assistant.client()


def test_cold_plain_retry_never_sends_the_next_draft_attachment(live):
    config, workspace = live
    next_file = workspace / 'next-draft.txt'
    next_file.write_text('NEXT_DRAFT_NOT_FOR_RETRY', encoding='utf-8')
    with _open(config) as (panel, lane):
        _send(panel, '  原来是纯文本 🙂  ')
        _, identity, _ = _wait(lane, 1)
    with _open(config) as (panel, lane):
        assert lane.open_session(identity.session_id)
        assert panel.add_attachments([next_file]) == [next_file]
        assert panel.retry_last_turn()
        client, _, events = _wait(lane, 2)
        content = client.read_blob_text(events[-1].payload['contentRef']['digest'])
        assert 'NEXT_DRAFT_NOT_FOR_RETRY' not in content
        assert panel.attachments.send_snapshot() == (next_file,)


def test_attachment_delete_wins_against_record_waiting_to_publish(live, monkeypatch):
    from threading import Event, Thread

    from pet.assistant import attachment_store
    from pet.assistant import turn_journal

    config, workspace = live
    path = workspace / 'pending.txt'
    path.write_text('pending bytes', encoding='utf-8')
    ledger = attachment_store.AttachmentLedger(config, 'session:cleanup-barrier')
    entered, release, deleted = Event(), Event(), Event()
    original = turn_journal._supplement_write
    def gate(target, document):
        if target == ledger.path:
            entered.set()
            assert release.wait(8)
        return original(target, document)
    monkeypatch.setattr(turn_journal, '_supplement_write', gate)
    w = Thread(target=lambda: ledger.record(turn_id='pending', text='word', display_text='word', paths=[path]))
    def remove():
        attachment_store.discard_session(config, ledger.session_id)
        deleted.set()
    d = Thread(target=remove)
    w.start()
    try:
        assert entered.wait(5)
        d.start()
        deleted.wait(1)
    finally:
        release.set()
        w.join(8)
        d.join(8)
    assert deleted.is_set()
    assert not ledger.path.exists()
    stale = ledger.record(turn_id='stale', text='word', display_text='word', paths=[path])
    assert not stale.accepted and stale.code == 'ledger_invalidated'
    assert not ledger.path.exists()


def test_cold_retry_without_provenance_does_not_turn_attachment_into_plain_text(live):
    config, workspace = live
    path = workspace / 'not-recoverable.txt'
    path.write_text('attached but did not leave a recoverable ledger', encoding='utf-8')
    with _open(config) as (panel, lane):
        assert panel.add_attachments([path]) == [path]
        _send(panel, '确认少账不当纯文本')
        _, identity, _ = _wait(lane, 1)
        ledger = panel._attachment_ledger(identity.session_id)
        ledger.path.unlink()
    with _open(config) as (panel, lane):
        assert lane.open_session(identity.session_id)
        assert not panel.retry_last_turn()
        _, _, events = _wait(lane, 1)
        assert len(events) == 1


@pytest.mark.skipif(sys.platform == "darwin", reason="macOS CI offscreen 自动续作/预热/草稿超时基线时序差异（留后续核查）")
@pytest.mark.parametrize('finish', ['stop', 'close', 'timeout'])
@pytest.mark.parametrize('phase', ['ledger', 'review'])
def test_pre_submit_barrier_does_not_consume_draft(live, monkeypatch, phase, finish):
    from threading import Event
    from pet.assistant import attachment_store

    config, workspace = live
    attachment = workspace / 'draft.txt'
    attachment.write_text('draft input', encoding='utf-8')
    entered, release, returned = Event(), Event(), Event()
    module, name = ((attachment_store.AttachmentLedger, 'record') if phase == 'ledger'
                    else (harness_context, 'with_history_memory'))
    original = getattr(module, name)

    def hold(*args, **kwargs):
        entered.set()
        assert release.wait(10)
        try:
            return original(*args, **kwargs)
        finally:
            returned.set()

    monkeypatch.setattr(module, name, hold)
    with _open(config) as (panel, lane):
        assert panel.add_attachments([attachment]) == [attachment]
        raw = '  草稿🙂\n保留  '
        assistant = lane.assistant()
        identity = assistant.identity(panel._current_session_id())
        client = assistant.client()

        def invalidate():
            if not entered.is_set():
                QTimer.singleShot(4, invalidate)
                return
            if finish == 'stop':
                panel.set_input_text('later edit wins')
                panel.stop_message()
            elif finish == 'timeout':
                panel._on_prepare_deadline()
            else:
                panel.close()
                assert panel.close_confirm.is_open()
                panel.close_confirm.confirm_button.click()
            release.set()

        QTimer.singleShot(0, invalidate)
        from PySide6.QtCore import QEventLoop

        _send(panel, raw)
        wait_loop = QEventLoop()
        deadline = time.monotonic() + 12
        def until_return():
            if returned.is_set() or time.monotonic() >= deadline:
                wait_loop.quit()
            else:
                QTimer.singleShot(4, until_return)
        QTimer.singleShot(0, until_return)
        wait_loop.exec()
        assert returned.is_set()
        if finish != 'close':
            assert panel.input_text() == ('later edit wins' if finish == 'stop' else raw)
            assert panel.attachments.send_snapshot() == (attachment,)
            assert not client.list_all_sessions()
        else:
            with _open(config) as (reopened, reopened_lane):
                assert reopened.input_text() == raw
                assert reopened.attachments.send_snapshot() == (attachment,)
                assert not reopened_lane.assistant().client().list_all_sessions()
                assert identity.session_id


@pytest.mark.parametrize('change', ['connection', 'branch'])
def test_last_c4_review_cannot_cross_submit_identity(live, monkeypatch, change):
    config, _ = live
    marker = '原分支纪要不跨界'
    with _open(config) as (panel, lane):
        if change == 'branch':
            _send(panel, '保留的前缀')
            _wait(lane, 1)
        _send(panel, marker)
        client, identity, intents = _wait(lane, 2 if change == 'branch' else 1)
        assistant = lane.assistant()
        replacement = []
        original = assistant.apply_capability_policy
        renderer = harness_context.with_history_memory
        checked = []
        outgoing = []
        payload = harness_context.payload_for

        def review(*args):
            context = renderer(*args)
            assert marker in context.history and marker not in context.system
            checked.append(context)
            return context

        def transition():
            assert checked
            if change == 'connection':
                client.close()
            else:
                anchor = intents[-1]
                recalled = client.recall(identity, anchor_event_id=anchor.envelope['eventId'],
                                         turn_id=anchor.identity.turn_id)
                assert recalled.status == 'forked'
                replacement.append(recalled.branch_id)
            return original()

        def capture(*args, **kwargs):
            result = payload(*args, **kwargs)
            outgoing.append(result)
            return result

        monkeypatch.setattr(harness_context, 'with_history_memory', review)
        monkeypatch.setattr(assistant, 'apply_capability_policy', transition)
        monkeypatch.setattr(harness_context, 'payload_for', capture)
        _send(panel, '复核后这次发送')
        actual, owner, events = _wait(lane, 1 if change == 'branch' else 2)
        assert len(checked) == len(outgoing) == 1
        assert marker not in outgoing[0]['context']['history']
        assert '近期纪要' not in outgoing[0]['text']
        if change == 'branch':
            assert replacement and owner.branch_id == replacement[0]
        else:
            assert actual is not client
        assert harness_digest.read_original(actual, owner, events[-1].envelope['eventId']) == '复核后这次发送'


def test_cancelled_worker_refuses_new_preparation_until_actual_work_is_done(live, monkeypatch):
    from threading import Event
    from PySide6.QtCore import QEventLoop

    config, _ = live
    entered, release, returned = Event(), Event(), Event()
    original = harness_context.with_history_memory
    calls = []

    def hold(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            entered.set()
            assert release.wait(10)
        try:
            return original(*args, **kwargs)
        finally:
            returned.set()

    monkeypatch.setattr(harness_context, 'with_history_memory', hold)
    with _open(config) as (panel, lane):
        def stop_when_started():
            if entered.is_set():
                panel.stop_message()
            else:
                QTimer.singleShot(4, stop_when_started)

        QTimer.singleShot(0, stop_when_started)
        _send(panel, '第一条不发')
        try:
            _send(panel, '上一 worker 未退时的原话')
            assert len(calls) == 1 and not returned.is_set()
            assert not lane.assistant().client().list_all_sessions()
        finally:
            release.set()
        loop = QEventLoop()
        deadline = time.monotonic() + 8
        def await_worker():
            if not harness_lane.prepare_worker_active(panel) or time.monotonic() >= deadline:
                loop.quit()
            else:
                QTimer.singleShot(4, await_worker)
        QTimer.singleShot(0, await_worker)
        loop.exec()
        assert returned.is_set() and not harness_lane.prepare_worker_active(panel)
        _send(panel, '确认实际退出才发送')
        _, _, events = _wait(lane, 1)
        assert len(events) == 1 and len(calls) == 2


@pytest.mark.parametrize('damage', ['write-failure', 'evicted', 'corrupt'])
def test_cold_retry_attachment_evidence_failures_are_unknown(live, monkeypatch, damage):
    import json
    from pet.assistant import turn_journal

    config, workspace = live
    path = workspace / 'old-attachment.txt'
    next_path = workspace / 'unsent-draft.txt'
    path.write_text('was attached', encoding='utf-8')
    next_path.write_text('is not part of retry', encoding='utf-8')
    raw = '  故障后只核对原文🙂  '
    with _open(config) as (panel, lane), monkeypatch.context() as patch:
        assert panel.add_attachments([path]) == [path]
        if damage == 'write-failure':
            original = turn_journal._supplement_write
            def cannot_write(target, value):
                if target.parent.name == 'attachments':
                    return False
                return original(target, value)
            patch.setattr(turn_journal, '_supplement_write', cannot_write)
        _send(panel, raw)
        client, identity, events = _wait(lane, 1)
        original_key = events[-1].envelope['eventId']
        assert 'was attached' in client.read_blob_text(events[-1].payload['contentRef']['digest'])
        ledger = panel._attachment_ledger(identity.session_id)
        if damage == 'write-failure':
            assert not ledger.path.exists()
        elif damage == 'evicted':
            from pet.assistant.attachment_store import MAX_TURN_RECORDS

            for index in range(MAX_TURN_RECORDS):
                assert ledger.bind_harness(f'new-{index}', ('profile:local', 'backend:local-harness',
                    identity.session_id, identity.branch_id, f'turn:new-{index}'), confirmed_empty=True)
            assert len(ledger.turns()) == MAX_TURN_RECORDS
            assert all(row.harness_empty for row in ledger.turns())
        else:
            assert json.loads(ledger.path.read_text(encoding='utf-8'))['turns']
            ledger.path.write_text('{broken', encoding='utf-8')
    with _open(config) as (panel, lane):
        assert lane.open_session(identity.session_id)
        assert panel.add_attachments([next_path]) == [next_path]
        assert harness_digest.read_original(lane.assistant().client(), identity, original_key) == raw
        assert not panel.retry_last_turn()
        assert panel.attachments.send_snapshot() == (next_path,)
        _, _, events = _wait(lane, 1)
        assert len(events) == 1


def test_process_crash_after_acceptance_before_bind_does_not_admit_retry(live):
    import json
    import os
    from pathlib import Path
    import subprocess
    import sys

    config, workspace = live
    from tests.test_harness_client_support import child_env

    root = workspace.parent
    file = workspace / 'kill-attachment.txt'
    file.write_text('bytes before crash', encoding='utf-8')
    next_file = workspace / 'next-attachment.txt'
    next_file.write_text('not a retry attachment', encoding='utf-8')
    project = Path(__file__).resolve().parents[1]
    env = child_env(root)
    paths = [str(project), *(entry for entry in sys.path if entry and Path(entry).is_absolute())]
    env.update({'PYTHONPATH': os.pathsep.join(dict.fromkeys(paths)), 'QT_QPA_PLATFORM': 'offscreen',
                'PET_HARNESS_BIN': os.environ.get('PET_HARNESS_BIN', str(harness_binary()))})
    child = subprocess.run([sys.executable, '-m', 'tests.harness_digest_kill_helper', str(root)],
                           env=env, cwd=root, capture_output=True, text=True, timeout=45)
    assert child.returncode == 77, child.stderr
    receipt = json.loads((root / 'prebind.json').read_text(encoding='utf-8'))
    sid = receipt['anchor'][2]
    rows = json.loads(Path(receipt['ledger']).read_text(encoding='utf-8'))['turns']
    assert len(rows) == 1 and 'harness_anchor' not in rows[0] and rows[0]['refs']
    with _open(config) as (panel, lane):
        assert lane.open_session(sid)
        assert panel.add_attachments([next_file]) == [next_file]
        client = lane.assistant().client()
        identity = lane.assistant().identity(sid)
        before = [e for e in client.fetch_range(identity, 1, client.list_all_sessions()[0].last_published_sequence)
                  if e.category == 'user_intent']
        assert len(before) == 1
        assert harness_digest.read_original(client, identity, before[0].envelope['eventId']) == '  已受理未绑锚🙂  '
        assert not panel.retry_last_turn()
        assert panel.attachments.send_snapshot() == (next_file,)
        after = [e for e in client.fetch_range(identity, 1, client.list_all_sessions()[0].last_published_sequence)
                 if e.category == 'user_intent']
        assert len(after) == len(before)


@pytest.mark.parametrize('operation', ['delete', 'clear'])
@pytest.mark.parametrize('barrier', ['prepare', 'bind'])
def test_two_workspace_sessions_keep_shared_source_until_each_is_removed(live, monkeypatch, operation, barrier):
    from pathlib import Path
    from pet.assistant import attachment_store

    config, workspace = live
    file = workspace / 'shared.txt'
    file.write_text('shared original must never be removed', encoding='utf-8')
    with _open(config) as (panel, lane):
        assert panel.add_attachments([file]) == [file]
        _send(panel, '会话甲的附件')
        _, owner_a, _ = _wait(lane, 1)
        ledger_a = panel._attachment_ledger(owner_a.session_id)
        path_a = Path(ledger_a.turns()[0].refs[0].staged_path)
        if not path_a.is_absolute():
            path_a = workspace / path_a
        assert path_a.is_file()
        panel.new_session()
        owner_b = lane.assistant().identity(panel._current_session_id())
        assert owner_a.session_id != owner_b.session_id
        assert panel.add_attachments([file]) == [file]
        method = 'record' if barrier == 'prepare' else 'bind_harness'
        original = getattr(attachment_store.AttachmentLedger, method)
        cleaned = []

        def operation_at_barrier(ledger, *args, **kwargs):
            if ledger.session_id == owner_b.session_id and not cleaned:
                client = lane.assistant().client()
                wire = owner_a.to_wire(instance_id=client.instance_id, instance_epoch=client.instance_epoch)
                reply = client.call('history.invalidate', {'identity': wire, 'mode': operation})
                assert reply['invalidated']
                result = attachment_store.discard_session(config, owner_a.session_id)
                assert result.ok
                assert not path_a.exists() and file.exists()
                cleaned.append(result)
            return original(ledger, *args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(attachment_store.AttachmentLedger, method, operation_at_barrier)
            _send(panel, '会话乙仍然使用同一个源附件')
            client, owner_b, events = _wait(lane, 1)
        assert len(cleaned) == len(events) == 1
        ledger_b = panel._attachment_ledger(owner_b.session_id)
        path_b = Path(ledger_b.turns()[0].refs[0].staged_path)
        if not path_b.is_absolute():
            path_b = workspace / path_b
        assert path_b.is_file() and path_b != path_a
        assert path_b.read_bytes() == file.read_bytes()
        assert 'shared original' in client.read_blob_text(events[-1].payload['contentRef']['digest'])
        assert panel.delete_session(owner_b.session_id) is False
        panel.session_delete_confirm.confirm_button.click()
        assert not path_b.exists() and file.is_file()


def test_duplicate_prepare_completion_does_not_reconsume_draft_or_submit(live, monkeypatch):
    config, workspace = live
    file = workspace / 'duplicate.txt'
    file.write_text('copied once', encoding='utf-8')
    with _open(config) as (panel, lane):
        receipt_calls = []
        durable_calls = []
        notices = []
        captured = []
        hook = panel._notify_harness_terminal

        def delivery(view):
            panel.hide()
            return hook(view)

        monkeypatch.setattr(panel, '_notify_harness_terminal', delivery)
        monkeypatch.setattr(panel, '_system_notifier', lambda *args, **kwargs: notices.append(args))
        monkeypatch.setattr(panel, '_notifications_enabled', lambda: True)
        monkeypatch.setattr(panel, '_quiet_now', lambda: False)
        resolve = panel._on_attachments_prepared
        accepted = panel.goal_autocontinue.turn_accepted
        client = lane.assistant().client()
        submit = client.submit

        def duplicate(payload, token):
            captured.append((payload, token))
            resolve(payload, token)
            resolve(payload, token)

        def ack(turn):
            receipt_calls.append(turn.harness_turn_id)
            return accepted(turn)

        def count(submission, **kwargs):
            durable_calls.append(submission.submission_id)
            return submit(submission, **kwargs)

        monkeypatch.setattr(panel, '_on_attachments_prepared', duplicate)
        monkeypatch.setattr(panel.goal_autocontinue, 'turn_accepted', ack)
        monkeypatch.setattr(client, 'submit', count)
        assert panel.add_attachments([file]) == [file]
        _send(panel, '迟到重复不重复交付')
        client, identity, events = _wait(lane, 1)
        assert len(receipt_calls) == len(durable_calls) == len(events) == 1
        next_file = workspace / 'next.txt'
        next_file.write_text('next draft attachment', encoding='utf-8')
        panel.set_input_text('later draft')
        assert panel.add_attachments([next_file]) == [next_file]
        for value in captured:
            resolve(*value)
        assert len(notices) == 1
        lane.on_terminal(lane.last_view)
        app.processEvents()
        assert len(notices) == 1
        assert panel.input_text() == 'later draft'
        assert panel.attachments.send_snapshot() == (next_file,)
        assert len(receipt_calls) == len(durable_calls) == 1
        assert len(client.usage(identity, turn_id=receipt_calls[0]).requests) == 1


@pytest.mark.parametrize('damage', ['corrupt', 'read-failure', 'pin-failure'])
def test_invalid_workspace_proof_never_prunes_other_staged_files(live, monkeypatch, damage):
    from pet.assistant import harness_attachments

    _config, workspace = live
    file = workspace / 'same-source.txt'
    file.write_text('source', encoding='utf-8')
    staged = [harness_attachments.stage(workspace, f'owned-{i}', [file], protect=True)
              for i in range(harness_attachments.MAX_STAGED_TURNS + 1)]
    assert all(result.ok for result in staged)
    state = harness_attachments._state_path(workspace / harness_attachments.ATTACHMENTS_DIR_NAME)
    if damage == 'corrupt':
        state.write_text('{invalid', encoding='utf-8')
    elif damage == 'read-failure':
        real_read = type(state).read_text
        def fail_state(path, *args, **kwargs):
            if path == state:
                raise PermissionError('cannot read state')
            return real_read(path, *args, **kwargs)
        monkeypatch.setattr(type(state), 'read_text', fail_state)
    else:
        monkeypatch.setattr(harness_attachments, '_write_state', lambda *_: False)
    candidate = harness_attachments.stage(workspace, 'not-proven', [file], protect=True)
    assert not candidate.ok
    assert all((workspace / harness_attachments.ATTACHMENTS_DIR_NAME / f'owned-{i}' / file.name).exists()
               for i in range(harness_attachments.MAX_STAGED_TURNS + 1))
    assert file.is_file()


def test_cold_history_retry_asks_the_authority_for_the_exact_event(live, monkeypatch):
    from threading import get_ident

    config, _ = live
    raw = '  冷读首页原话 🙂  '
    with _open(config) as (panel, lane):
        _send(panel, raw)
        _, identity, events = _wait(lane, 1)
        key = events[-1].envelope['eventId']
    with _open(config) as (panel, lane):
        assert lane.open_session(identity.session_id)
        client = lane.assistant().client()
        requests, threads = [], []
        gui_thread = get_ident()
        call = client.call

        def record(method, params=None, **kwargs):
            if (method == 'history.memorySources' and isinstance(params, dict)
                    and params.get('eventId') is not None):
                requests.append(dict(params))
                threads.append(get_ident())
            return call(method, params, **kwargs)

        monkeypatch.setattr(client, 'call', record)
        assert panel.retry_last_turn()
        assert requests and requests[0]['eventId'] == key, 'the retry names the source it was shown'
        assert all('beforeSequence' not in request for request in requests), (
            'the exact-id read is not a sequence guess')
        assert threads and threads[0] != gui_thread, 'the authority read must not run on the GUI thread'
        assert harness_digest.read_original(client, identity, key) == raw
