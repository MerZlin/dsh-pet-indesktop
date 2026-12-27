"""面板延迟动作必须继续属于按下时的会话。"""
import pytest
from PySide6.QtCore import Qt, QTimer
from PySide6.QtTest import QTest
from shiboken6 import isValid

from pet.assistant import draft_store, heavy_imports, session
from pet.assistant.harness_session import session_token
from pet.assistant.turn_queue import ComposerOwner
from pet.chat.session_store import _meta_path
from pet.harness_client.client import BackgroundList
from tests import test_assistant_harness_attachments as harness
from tests import test_assistant_harness_queue_identity as online
from tests.assistant_qt_support import wait_for_command_card, wait_for_command_decision, wait_for_qt
from tests.test_assistant_attachment_cleanup import _seed_session_turn, _seeded_current_session
from tests.test_assistant_background_view import _list_wire, _service_wire
from tests.test_assistant_panel import _FakeService, _menu_action, _pump_deferred
from tests.test_assistant_session_draft import _doc

A, B = online.A, online.B
history = online.history


@pytest.fixture
def engine(tmp_path):
    # 构造期侧栏也会发现会话，等测试连接注入后再启用线上模式。
    panel, lane, fake, workspace = harness._panel(
        tmp_path, assistant_harness_engine=harness.session_mod.ENGINE_OFF)
    panel.config.set('assistant_harness_engine', harness.session_mod.ENGINE_STDIO)
    try:
        fake.client().sessions.add(lane.harness_session_id())
        yield panel, lane, fake.client(), workspace
    finally:
        if isValid(panel):
            harness._release(panel)


def _warm_send(panel, monkeypatch):
    monkeypatch.setattr(heavy_imports, 'warm_running', lambda: True)
    monkeypatch.setattr(heavy_imports, 'chat_service', lambda: _FakeService)
    panel._service = None
    panel._warm_ready_done = False
    panel.send_message()
    assert panel._send_when_ready and panel._service is None


def _ready(panel):
    QTimer.singleShot(0, panel, panel._on_heavy_ready)
    assert wait_for_qt(lambda: panel._warm_ready_done)
    assert not panel._send_when_ready


@online.pytestmark
@pytest.mark.parametrize('back', [False, True])
def test_warm_send_cannot_follow_a_switch(history, tmp_path, monkeypatch, back):
    panel, lane, calls = history
    local = panel.current_session_id()
    docs = {sid: _doc(tmp_path, name + '.txt') for sid, name in [(A, 'a'), (B, 'b')]}
    assert panel.select_session(B)
    panel.set_input_text('B draft')
    assert panel.add_attachments([docs[B]])
    assert panel.select_session(A)
    panel.set_input_text('A draft')
    assert panel.add_attachments([docs[A]])
    _warm_send(panel, monkeypatch)
    assert panel.select_session(B)
    if back:
        assert panel.select_session(A)
    assert panel.current_session_id() == local
    _ready(panel)
    assert not [call for call in calls if call[0] == 'session.submit']
    for sid, text in [(B, 'B draft'), (A, 'A draft')]:
        assert panel.select_session(sid) and lane.harness_session_id() == sid
        assert panel.input_text() == text and panel.attachment_paths == [docs[sid]]


@pytest.mark.parametrize('change', ['edit', 'undo', 'replace', 'reattach', 'branch', 'close', 'same'])
def test_warm_send_tracks_content_version(engine, tmp_path, monkeypatch, change):
    panel, lane, _, _ = engine
    fake = lane.assistant()
    panel.show()
    _pump_deferred()
    doc = _doc(tmp_path)
    assert panel.add_attachments([doc])
    panel.set_input_text('original')
    store = panel._draft_store()
    _warm_send(panel, monkeypatch)
    if change == 'close':
        assert panel.close()
        _pump_deferred()
        assert not fake.turns and store.read().draft.text == 'original'
        return
    if change == 'branch':
        from pet.assistant import message_recall

        monkeypatch.setattr(message_recall, '_MEMORY_BRANCHES', {})
        assert message_recall.remember_branch(panel.config, lane.harness_session_id(), 'branch:other')
    if change in ('edit', 'undo'):
        panel.input.insertPlainText('new')
        if change == 'undo':
            panel.input.undo()
    if change in ('replace', 'reattach'):
        panel.attachments.remove_attachment(doc)
        assert panel.add_attachments([doc if change == 'reattach' else _doc(tmp_path, 'new.txt')])
    intended = panel.input_text(), panel.attachment_paths[:]
    _ready(panel)
    panel._on_heavy_ready()
    if change == 'same':
        assert len(fake.turns) == 1 and fake.turns[0].submitted
        assert fake.turns[0].identity.session_id == lane.harness_session_id()
    else:
        assert not fake.turns
        assert (panel.input_text(), panel.attachment_paths) == intended
        assert '装好引擎就发出去' not in panel.state_text()


def _ask_clear(panel):
    panel.set_input_text('/clear')
    panel.send_message()
    return wait_for_command_card(panel)


def _allow(panel, dialog):
    QTest.mouseClick(dialog.allow_button, Qt.MouseButton.LeftButton)
    wait_for_command_decision(panel)


@pytest.mark.parametrize('empty', [False, True])
def test_clear_unrelated_online_preserves_local_bytes(engine, tmp_path, empty):
    panel, lane, client, workspace = engine
    local = _seeded_current_session(panel)
    if empty:
        panel.session = panel.store.clear(panel.session)
    panel.store.flush()
    path = session.session_path(panel.config, local)
    ledger = _seed_session_turn(tmp_path, workspace, local, 'turn-local')
    files = [path, _meta_path(path), ledger.path, *harness._staged_files(workspace)]
    assert len(files) > 3
    before = {file: file.read_bytes() for file in files}
    client.sessions.add(A)
    lane.session_id, lane._bound_panel_session_id = A, local
    assert lane.harness_session_id() == A != session_token(local)
    _allow(panel, _ask_clear(panel))
    panel.store.flush()
    assert client.invalidations == [(A, 'clear')]
    assert all(file.exists() and file.read_bytes() == data for file, data in before.items())
    assert not panel._bubbles and lane.harness_session_id() == A
    assert bool(panel.session.messages) != empty


@online.pytestmark
@pytest.mark.parametrize('back', [False, True])
def test_clear_confirmation_expires_on_switch(history, back):
    panel, lane, calls = history
    dialog = _ask_clear(panel)
    assert panel.select_session(B)
    if back:
        assert panel.select_session(A)
    panel.set_input_text('new draft')
    _allow(panel, dialog)
    assert not [call for call in calls if call[0] == 'history.invalidate']
    assert panel.input_text() == 'new draft' and panel._bubbles
    assert '没有清空' in panel.state_text()


@online.pytestmark
def test_clear_cleanup_cannot_empty_next_page(history, monkeypatch):
    panel, lane, calls = history
    client = lane.assistant().client()
    call = client.call
    switched = []

    def switch():
        switched.append(panel.select_session(B))
        panel.set_input_text('B draft')

    def schedule_switch(method, params, **kwargs):
        reply = call(method, params, **kwargs)
        if method == 'history.invalidate':
            QTimer.singleShot(0, panel, switch)
        return reply

    monkeypatch.setattr(client, 'call', schedule_switch)
    assert panel.clear_current_conversation().startswith('已清')
    assert wait_for_qt(lambda: switched)
    assert switched == [True] and ('history.invalidate', A) in calls
    assert panel._bubbles and panel.input_text() == 'B draft'


@online.pytestmark
def test_confirmed_clear_rechecks_pending_and_keeps_history(history):
    panel, lane, calls = history
    dialog = _ask_clear(panel)
    identity = lane.assistant().identity(A)
    panel._pending_submissions = {identity: 'submission:unconfirmed'}
    pager = lane._history_pager
    _allow(panel, dialog)
    assert '核对' in panel.state_text() and '没有清空' in panel.state_text()
    assert panel._pending_submissions and pager.events and panel._bubbles
    assert not any(method in ('history.invalidate', 'session.submit') for method, _ in calls)


@pytest.mark.parametrize('mode', ['clear', 'delete'])
def test_missing_engine_receipt_is_visible(engine, monkeypatch, mode):
    panel, lane, client, _ = engine
    target = lane.harness_session_id()
    panel.set_input_text('keep')
    assert panel._stash_draft()
    original = client.call
    attempts = []

    def refuse(method, params):
        if method == 'history.invalidate':
            attempts.append((params['identity']['sessionId'], params['mode']))
            return {'kind': 'historyInvalidated', 'invalidated': False}
        return original(method, params)

    monkeypatch.setattr(client, 'call', refuse)
    if mode == 'delete':
        assert panel.queue_message('keep queued')
        panel.set_input_text('keep')
        _confirm_delete(panel, target)
        assert panel.queued_items() == ('keep queued',)
    else:
        _allow(panel, _ask_clear(panel))
    assert attempts == [(target, mode)] and target in client.sessions
    assert '引擎' in panel.state_text() and ('删除' if mode == 'delete' else '清空') in panel.state_text()


def _confirm_delete(panel, target):
    assert not panel.delete_session(target)
    assert panel.session_delete_confirm.is_open()
    panel.session_delete_confirm.confirm_button.click()


@online.pytestmark
def test_delete_then_close_never_revives_queued_owner(history, tmp_path):
    panel, lane, _ = history
    config, local = panel.config, panel.current_session_id()
    a = panel._composer_owner()
    fork = ComposerOwner(A, 'branch:fork')
    assert panel.add_attachments([_doc(tmp_path, 'a.txt')])
    online._queue(panel, 'queued A')
    assert panel._turn_queue.offer('fork A', session_id=A, branch_id=fork.branch_id).accepted
    assert panel._turn_queue.offer('queued P', session_id=local).accepted
    panel.hold_queue()
    panel.set_input_text('draft A')
    assert panel.select_session(B)
    doc = _doc(tmp_path, 'b.txt')
    assert panel.add_attachments([doc])
    online._queue(panel, 'queued B')
    panel.set_input_text('draft B')
    assert panel.select_session(A)
    index = draft_store.owner_index_path(config, A)
    assert index.exists()
    _confirm_delete(panel, A)
    assert lane.harness_session_id() != A and not index.exists()
    remaining = panel.queued_items()
    assert panel.close()
    _pump_deferred()
    reopened = online.ui.asst_panel.AssistantPanel(config, service=_FakeService())
    try:
        assert not index.exists() and not any(
            draft_store.draft_path(config, owner.draft_key).exists() for owner in (a, fork))
        assert remaining == ('queued P', 'queued B')
        assert draft_store.DraftStore(config, local).read().draft.text == 'queued P'
        assert reopened.select_session(B)
        assert reopened.input_text() == 'draft B\n\nqueued B' and reopened.attachment_paths == [doc]
    finally:
        online.ui._release(reopened)


def test_delete_waits_for_in_flight_queue_restore(engine, monkeypatch):
    panel, lane, client, _ = engine
    target = lane.harness_session_id()
    assert panel.queue_message('retry')
    assert not panel.delete_session(target) and panel.session_delete_confirm.is_open()

    def fail_send(*args, **kwargs):
        panel.session_delete_confirm.confirm_button.click()
        return False

    monkeypatch.setattr(panel, '_send_text', fail_send)
    assert not panel.release_queued()
    assert not client.invalidations and panel.queued_items() == ('retry',)
    assert '排队' in panel.state_text()


def test_delete_requires_background_stop_even_after_opening_confirmation(engine):
    panel, lane, client, _ = engine
    target = lane.harness_session_id()
    assert not panel.delete_session(target) and panel.session_delete_confirm.is_open()
    service = _service_wire(ownerScope='session', ownerSessionId=target, ownedByThisTurn=False)
    lane._on_background_refreshed(BackgroundList.from_wire(_list_wire(service)), '')
    panel.session_delete_confirm.confirm_button.click()
    assert not client.invalidations and target in client.sessions
    assert '后台服务' in panel.state_text() and '停' in panel.state_text()
    assert lane._background_panel.services()[0].is_running
    lane._on_background_refreshed(BackgroundList.from_wire(_list_wire(quiescent=True)), '')
    _confirm_delete(panel, target)
    assert client.invalidations == [(target, 'delete')]


@pytest.mark.parametrize('answer', ['running', 'unknown', 'wrong-owner'])
def test_delete_checks_target_background_even_when_viewing_another_session(engine, monkeypatch, answer):
    panel, lane, client, _ = engine
    target = lane.harness_session_id()
    panel.new_session()
    assert lane.harness_session_id() != target
    reads = []

    def background_list(identity):
        reads.append(identity.session_id)
        if answer == 'unknown':
            raise ConnectionError('offline')
        wire = _list_wire(_service_wire(ownerSessionId=target)) if answer == 'running' else _list_wire()
        wire['ownerSessionId'] = B if answer == 'wrong-owner' else target
        return BackgroundList.from_wire(wire)

    monkeypatch.setattr(client, 'background_list', background_list, raising=False)
    _confirm_delete(panel, target)
    assert not client.invalidations and target in reads
    assert '后台服务' in panel.state_text()


def test_delete_settles_queue_before_attachment_cleanup_can_pump_events(engine):
    panel, lane, client, _ = engine
    target = lane.harness_session_id()
    assert panel.queue_message('A')
    panel.hold_queue()
    panel.new_session()
    assert not panel.delete_session(target) and panel.session_delete_confirm.is_open()
    index = draft_store.owner_index_path(panel.config, target)
    observed = []

    def close_flush():
        if target not in client.sessions:
            observed.append(panel.queued_items())
            panel.flush_queue_to_input()

    client_call = client.call

    def after_invalidate(method, params):
        response = client_call(method, params)
        if method == 'history.invalidate':
            QTimer.singleShot(0, panel, close_flush)
        return response

    client.call = after_invalidate
    panel.session_delete_confirm.confirm_button.click()
    assert wait_for_qt(lambda: observed)
    assert observed == [()] and not index.exists()


def test_branch_registry_update_cannot_relabel_visible_draft(engine, monkeypatch):
    from pet.assistant import message_recall

    panel, lane, _, _ = engine
    monkeypatch.setattr(message_recall, '_MEMORY_BRANCHES', {})
    main = panel._draft_store()
    fork = ComposerOwner(lane.harness_session_id(), 'branch:other')
    store = draft_store.DraftStore(panel.config, fork.draft_key, owner_session_id=fork.session_id,
                                   branch_id=fork.branch_id)
    assert store.write('existing fork').saved
    panel.set_input_text('editing main')
    assert message_recall.remember_branch(panel.config, fork.session_id, fork.branch_id)
    assert panel._stash_draft()
    assert store.read().draft.text == 'existing fork'
    assert main.read().draft.text == 'editing main'
    panel._restore_draft()
    assert panel.input_text() == 'existing fork'


def test_unknown_branch_never_writes_or_queues_as_main(engine, monkeypatch):
    from pet.assistant import message_recall

    panel, lane, _, _ = engine
    monkeypatch.setattr(message_recall, '_MEMORY_BRANCHES', {})
    monkeypatch.setattr(message_recall, '_UNSAVED', set())
    main = panel._draft_store()
    assert main.write('keep main').saved
    registry = message_recall._branches_path(panel.config)
    registry.write_bytes(b'{')
    panel._restore_draft()
    assert not panel.input_text() and not panel._composer_owner().branch_id
    panel.set_input_text('unknown')
    assert not panel._stash_draft() and not panel.queue_message()
    assert main.read().draft.text == 'keep main'
    assert registry.read_bytes() == b'{'


@pytest.mark.parametrize('busy', [False, True])
def test_delete_borrowed_local_keeps_online_editor(engine, tmp_path, busy):
    panel, lane, client, _ = engine
    local = _seeded_current_session(panel)
    client.sessions.add(A)
    lane.session_id, lane._bound_panel_session_id = A, local
    if busy:
        harness._send(panel, lane)
    assert panel._busy == busy
    doc = _doc(tmp_path)
    assert panel.add_attachments([doc])
    panel.set_input_text('saved A')
    assert panel._stash_draft()
    owner = panel._composer_owner()
    paths = (draft_store.draft_path(panel.config, owner.draft_key),
             draft_store.owner_index_path(panel.config, A))
    before = [path.read_bytes() for path in paths]
    panel.set_input_text('unsent A')
    _confirm_delete(panel, local)
    assert not session.session_path(panel.config, local).exists()
    assert panel.input_text() == 'unsent A' and panel.attachment_paths == [doc]
    assert panel._composer_owner() == owner and lane.harness_session_id() == A
    assert panel.current_session_id() != local and panel._busy == busy
    assert [path.read_bytes() for path in paths] == before


@pytest.mark.parametrize('when', ['menu', 'api', 'confirm'])
def test_running_online_delete_guard(engine, when):
    panel, lane, client, _ = engine
    target = lane.harness_session_id()
    assert target != panel.current_session_id()
    client.sessions.add(B)
    if when == 'confirm':
        assert not panel.delete_session(target) and panel.session_delete_confirm.is_open()
    harness._send(panel, lane)
    assert panel._busy
    if when == 'menu':
        assert not _menu_action(panel.build_session_menu(target), '删除会话').isEnabled()
        assert _menu_action(panel.build_session_menu(B), '删除会话').isEnabled()
    elif when == 'api':
        assert not panel.delete_session(target) and not panel.session_delete_confirm.is_open()
    else:
        panel.session_delete_confirm.confirm_button.click()
        assert '跑' in panel.state_text()
    assert not client.invalidations
