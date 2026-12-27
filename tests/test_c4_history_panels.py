from pathlib import Path
from threading import Event, get_ident
from time import perf_counter

import pytest
from PySide6.QtCore import QTimer

from pet.assistant import harness_sessions
from pet.assistant.panel import AssistantPanel
from pet.harness_client import HarnessClient
from pet.harness_client.transport import NamedPipeTransport
from scripts.bench_session_open import body, events, seed_store
from tests.test_assistant_harness_sessions import _config, _pump, _release, app
from tests.test_harness_client_support import harness_binary, isolated, write_script
import sys


@pytest.mark.skipif(sys.platform != "win32", reason="非 Windows 命名管道传输语义（POSIX 为 stdio）")
@pytest.mark.parametrize("mode", ["clear", "delete"])
def test_mutation_retires_hidden_second_panels_page_and_late_fetch(tmp_path, monkeypatch, mode):
    size = 240
    key = f'session:bench-{size}'
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    gui = get_ident()
    with isolated(tmp_path):
        config = _config(tmp_path / 'config', workspace=workspace, script=write_script(tmp_path, []),
                         assistant_harness_engine='pipe')
        root = config.get('assistant_harness_root')
        with HarnessClient.open_stdio(root, binary=str(harness_binary()), workspace=str(workspace),
                                      script=config.get('assistant_harness_script')):
            pass
        seed_store(Path(root), list(events(size)))
        harness_sessions.note_session(config, key, title='history fixture')
        a, b = AssistantPanel(config), AssistantPanel(config)
        loaded, release, returned = Event(), Event(), Event()
        goal_read, release_goal, goal_returned = Event(), Event(), Event()
        initial = harness_sessions.older_transcript

        def delayed(*args, **kwargs):
            assert get_ident() != gui
            answer = initial(*args, **kwargs)
            loaded.set()
            assert release.wait(15)
            returned.set()
            return answer

        try:
            a.show()
            b.show()
            assert a.select_session(key) and b.select_session(key)
            pager = b._harness_lane._history_pager
            reader = pager.client
            assert isinstance(reader.transport, NamedPipeTransport)
            assert body(size // 4, '提问') in [bubble.text() for bubble in b._bubbles]
            epoch = pager.generation
            monkeypatch.setattr(harness_sessions, 'older_transcript', delayed)
            pager._load()
            assert loaded.wait(15)
            b.hide()
            with HarnessClient(NamedPipeTransport(reader.profile_id, store_root=root, connect_timeout=15),
                               profile_id=reader.profile_id) as writer:
                params = {'identity': pager.identity.to_wire(instance_id=writer.instance_id,
                          instance_epoch=writer.instance_epoch), 'mode': mode}
                started = perf_counter()
                assert writer.call('history.invalidate', params)['invalidated']
                acknowledged = perf_counter()
                assert _pump(lambda: pager.generation > epoch and not b._bubbles and not a._bubbles,
                             budget=5)
                print(f'{mode}: mutation RPC {(acknowledged - started) * 1000:.2f} ms; '
                      f'ack→both panels retired {(perf_counter() - acknowledged) * 1000:.2f} ms')
                assert not a._bubbles and not pager.events and not b._harness_lane.history
                release.set()
                assert returned.wait(15)
                b.show()
                app.processEvents()
                assert not b._bubbles and not pager.events
                if mode == 'delete':
                    card = b.goal_conversation_card
                    card.refresh()
                    settled = Event()
                    QTimer.singleShot(0, settled.set)
                    assert _pump(lambda: settled.is_set() and not card._busy, budget=5)
                    assert '已删除' in card._notice.text()
                    assert not card._refresh_timer.isActive() and not card.isEnabled()
        finally:
            release.set()
            _release(b)
            _release(a)


@pytest.mark.parametrize('disposition', ['stay', 'switch', 'destroy'])
def test_real_recall_rebinds_only_current_panel_scope(tmp_path, disposition):
    size, other_size = 32, 12
    key, other = (f'session:bench-{n}' for n in (size, other_size))
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    with isolated(tmp_path):
        config = _config(tmp_path / 'config', workspace=workspace, script=write_script(tmp_path, []),
                         assistant_harness_engine='pipe')
        root = config.get('assistant_harness_root')
        with HarnessClient.open_stdio(root, binary=str(harness_binary()), workspace=str(workspace),
                                      script=config.get('assistant_harness_script')):
            pass
        seed_store(Path(root), [*events(size), *events(other_size)])
        harness_sessions.note_session(config, key, title='recall fixture')
        harness_sessions.note_session(config, other, title='other conversation')
        a, b = AssistantPanel(config), AssistantPanel(config)
        try:
            a.show()
            b.show()
            assert a.select_session(key) and b.select_session(key)
            ap = a._harness_lane._history_pager
            bp = b._harness_lane._history_pager
            source = bp.identity
            anchor = [row for row in bp.events if row.category == 'user_intent'][-1]
            before = bp.generation
            mode_delivered = Event()
            remove = bp.client.subscribe(lambda item: mode_delivered.set()
                if getattr(item, 'kind', '') == 'history_invalidated' and item.params.get('mode') == 'recall' else None)
            try:
                result = ap.client.recall(source, anchor_event_id=anchor.envelope['eventId'], turn_id=anchor.identity.turn_id)
                assert result.status == 'forked'
                assert mode_delivered.wait(10)
                if disposition == 'switch':
                    assert b.select_session(other)
                elif disposition == 'destroy':
                    _release(b)
                    b = None
                assert _pump(lambda: ap.identity is not None and ap.identity.branch_id == result.branch_id,
                             budget=10)
                if disposition == 'stay':
                    assert _pump(lambda: bp.identity is not None and bp.identity.branch_id == result.branch_id,
                                 budget=10)
                    assert bp.generation > before
                elif disposition == 'switch':
                    assert bp.identity.session_id == other
                    assert body(other_size // 4, '提问') in [bubble.text() for bubble in b._bubbles]
                assert body(size // 4, '提问') not in [bubble.text() for bubble in a._bubbles]
            finally:
                remove()
        finally:
            if b is not None:
                _release(b)
            _release(a)
