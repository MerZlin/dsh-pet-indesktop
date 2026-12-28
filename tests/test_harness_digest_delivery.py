import time
from contextlib import contextmanager

import pytest
from PySide6.QtCore import QTimer

from pet.assistant import harness_context, harness_digest, harness_lane, harness_session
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
