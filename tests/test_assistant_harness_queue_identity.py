"""真实 Qt + 脚本 Harness：两个线上历史共用同一个本地面板会话。"""
from pathlib import Path
from threading import Event

import pytest
from PySide6.QtCore import Qt, QTimer
from shiboken6 import isValid

from pet.assistant import message_recall
from pet.harness_client import HarnessClient
from scripts.bench_session_open import events, seed_store
from tests import test_assistant_harness_sessions as ui
from tests.assistant_qt_support import wait_for_qt

pytestmark = ui.pytestmark
A, B = 'session:bench-8', 'session:bench-12'
RAW = '  只给 A 的排队原文  '


@pytest.fixture
def history(tmp_path, monkeypatch):
    with ui.isolated(tmp_path):
        work = tmp_path / 'workspace'
        work.mkdir()
        script = ui._write_question_script(tmp_path)
        config = ui._config(tmp_path / 'config', workspace=work, script=script,
                            assistant_harness_approval='ask')
        root = Path(config.get('assistant_harness_root'))
        with HarnessClient.open_stdio(root, binary=str(ui.HARNESS_BINARY),
                                      script=str(script), workspace=str(work)):
            pass
        seed_store(root, [*events(8), *events(12)])
        calls = []
        request = HarnessClient._request

        def observe(self, method, params, *args, **kwargs):
            calls.append((method, params.get('identity', {}).get('sessionId')))
            return request(self, method, params, *args, **kwargs)

        monkeypatch.setattr(HarnessClient, '_request', observe)
        monkeypatch.setattr(message_recall, '_MEMORY_BRANCHES', {})
        monkeypatch.setattr(message_recall, '_UNSAVED', set())
        panel = ui.asst_panel.AssistantPanel(config, service=ui._FakeService())
        try:
            panel.show()
            lane = ui.lane_mod.lane_for(panel)
            assert panel.select_session(A) and lane.harness_session_id() == A
            yield panel, lane, calls
        finally:
            if isValid(panel):
                ui._release(panel)


def _switch(panel, lane):
    local = panel.current_session_id()
    assert local and local not in (A, B)
    assert panel.select_session(B)
    assert panel.current_session_id() == local and lane.harness_session_id() == B


def test_fault_switch_reconnect_then_late_terminal(history, monkeypatch):
    panel, lane, calls = history
    client = lane.assistant().client()
    next_event = client.next_event
    disconnect = Event()

    def read(*args, **kwargs):
        if disconnect.is_set():
            disconnect.clear()
            raise ConnectionError('consumer disconnected')
        return next_event(*args, **kwargs)

    monkeypatch.setattr(client, 'next_event', read)
    _, question = ui._send_to_question(panel)
    assert wait_for_qt(lambda: lane.pending_question() is not None)
    turn = lane.turn
    disconnect.set()
    assert wait_for_qt(lambda: lane.can_reconnect() and not panel._busy)
    turn.join(10)
    assert turn.fault is lane.fault
    bar = lane.need_confirm_bar()
    assert bar.reconnect_button.isVisible()
    _switch(panel, lane)
    panel.set_input_text('B 草稿')
    before = [bubble.text() for bubble in panel._bubbles]
    calls.clear()
    bar.reconnect_button.click()
    renewed = lane.turn
    assert client.respond_question(question, 'Continue').resolved
    assert wait_for_qt(lambda: turn.view().terminal_state)
    if renewed is not None:
        renewed.join(10)
    # 即使故障消费线程已退出，仍将引擎真实末帧经 GUI 投递给已切换的面板。
    delivered = []
    lane._hop.finished.connect(delivered.append)
    lane._hop.finished.emit(turn.view())
    assert wait_for_qt(lambda: delivered)
    ui.app.processEvents()
    assert not panel._busy and not panel.stop_button.isVisible(), calls
    assert not lane.can_reconnect() and not lane.reconnect()
    assert lane.turn is None and lane.fault is None and lane.pending_question() is None
    assert not bar.isVisible() and ui.lane_mod.PROBLEM_FAULT not in panel._problems
    assert panel.input_text() == 'B 草稿' and [b.text() for b in panel._bubbles] == before
    panel.stop_message()
    assert not any(method in ('session.attach', 'turn.cancel', 'session.submit') for method, _ in calls)


def _queue(panel, text=RAW):
    panel.set_input_text(text)
    assert panel.queue_message()
    return panel._turn_queue.items()[-1].message_id


def test_auto_dispatch_rechecks_at_qt_delivery(history):
    panel, lane, calls = history
    _, question = ui._send_to_question(panel)
    assert panel._busy
    _queue(panel)
    switched = []

    def after_terminal(_view):
        if not switched:
            switched.append(panel.select_session(B))

    local = panel.current_session_id()
    lane._hop.finished.connect(after_terminal, Qt.ConnectionType.QueuedConnection)
    calls.clear()
    assert lane.turn.client.respond_question(question, 'Continue').resolved
    assert wait_for_qt(lambda: switched)
    assert switched == [True] and panel.current_session_id() == local
    drained = []
    QTimer.singleShot(0, lambda: drained.append(True))
    assert wait_for_qt(lambda: drained)
    assert [sid for method, sid in calls if method == 'session.submit'] == []
    assert panel.queued_items() == (RAW.strip(),) and panel.queue_held()
    assert '上一个会话' in panel.queue_strip.summary_text()


@pytest.mark.parametrize('action', ['recall', 'release'])
def test_foreign_queue_survives_until_back_in_a(history, tmp_path, action):
    panel, lane, calls = history
    doc = tmp_path / 'a.txt'
    doc.write_text('A only', encoding='utf-8')
    assert panel.add_attachments([doc])
    key = _queue(panel)
    panel.hold_queue()
    _switch(panel, lane)
    panel.set_input_text('B 草稿')
    calls.clear()
    if action == 'recall':
        assert panel.recall_queued(key).status == 'other_session'
    else:
        assert not panel.release_queued()
    assert panel.queue_held() and panel.queue_count() == 1
    assert not panel.queue_strip.send_now_button.isEnabled()
    assert panel.input_text() == 'B 草稿' and not panel.attachment_paths
    assert not any(method == 'session.submit' for method, _ in calls)
    assert panel.select_session(A)
    assert panel.recall_queued(key).ok
    assert panel.input_text() == RAW and panel.attachment_paths == [doc]
    _switch(panel, lane)
    assert panel.input_text() == 'B 草稿' and not panel.attachment_paths


def test_close_recovers_mixed_queue_in_each_owner_draft(history, tmp_path):
    panel, lane, _ = history
    config = panel.config
    doc = tmp_path / 'a.txt'
    doc.write_text('A only', encoding='utf-8')
    assert panel.add_attachments([doc])
    _queue(panel)
    panel.set_input_text('A 草稿')
    _switch(panel, lane)
    _queue(panel, '给 B 的消息')
    panel.set_input_text('B 草稿')
    assert panel.close()
    assert panel.input_text() == 'B 草稿\n\n给 B 的消息' and not panel.attachment_paths
    ui._pump_deferred()
    reopened = ui.asst_panel.AssistantPanel(config, service=ui._FakeService())
    try:
        assert reopened.select_session(B)
        assert reopened.input_text() == 'B 草稿\n\n给 B 的消息' and not reopened.attachment_paths
        assert reopened.select_session(A)
        assert reopened.input_text() == 'A 草稿\n\n' + RAW
        assert reopened.attachment_paths == [doc]
    finally:
        ui._release(reopened)


def test_fork_cannot_inherit_queued_input(history):
    panel, lane, _ = history
    key = _queue(panel)
    head = lane.history[-1]
    anchor = next(e['eventId'] for e in events(8) if e['category'] == 'user_intent'
                  and e['identity']['turnId'] == head.turn_id)
    # 历史页预绑定原话摘要。合成历史的提问 blob 只存原话。
    from pet.assistant.harness_context import digest_of
    from scripts.bench_session_open import body

    original = body(2, '提问')
    intent = message_recall.Intent(turn_id=head.turn_id, event_id=anchor,
                                   original_digest=digest_of(original))
    result = message_recall.recall_message(panel, turn_id=head.turn_id, session_id=A,
                                           anchor_event_id=anchor, bound_intent=intent)
    assert result.restored, result.reason
    assert panel.input_text() == result.text == original
    assert result.branch_id != ui.session_mod.BRANCH_DEFAULT
    assert lane.harness_session_id() == A
    assert panel.recall_queued(key).status == 'other_session'
    assert not panel.release_queued() and RAW.strip() not in panel.input_text()


@pytest.mark.parametrize('empty,corrupt', [(False, False), (True, False), (False, True)])
def test_rejected_queue_switches_editor_with_head(history, tmp_path, empty, corrupt, monkeypatch):
    from pet.assistant import attachment_ref, draft_store
    from pet.assistant.turn_queue import ComposerOwner

    panel, lane, calls = history
    _queue(panel)
    main = panel._draft_store()
    panel.set_input_text('saved main')
    assert panel._stash_draft()
    doc, other = tmp_path / 'main.txt', tmp_path / 'fork.txt'
    for path in (doc, other):
        path.write_text(path.name, encoding='utf-8')
    panel.set_input_text('' if empty else 'editing main')
    if not empty:
        assert panel.add_attachments([doc])
    turn = lane.history[-1].turn_id
    anchor = next(e['eventId'] for e in events(8) if e['category'] == 'user_intent'
                  and e['identity']['turnId'] == turn)
    assistant = lane.assistant()
    submit = assistant.submit_turn
    snapshot = []

    def change_head(*args, **kwargs):
        report = assistant.client().recall(assistant.identity(A), anchor_event_id=anchor, turn_id=turn)
        assert report.forked
        owner = ComposerOwner(A, report.branch_id)
        fork = draft_store.DraftStore(panel.config, owner.draft_key, owner_session_id=A,
                                      branch_id=owner.branch_id)
        assert fork.write('saved fork', refs=[attachment_ref.make_ref(other)]).saved
        path = draft_store.draft_path(panel.config, owner.draft_key)
        if corrupt:
            message_recall._branches_path(panel.config).write_bytes(b'{')
        snapshot.append((owner, path, path.read_bytes()))
        return submit(*args, **kwargs)

    monkeypatch.setattr(assistant, 'submit_turn', change_head)
    calls.clear()
    nested = []
    QTimer.singleShot(0, panel, lambda: nested.append(panel._prepare_job is not None))
    assert not panel.release_queued()
    assert nested == [True] and panel.queue_held()
    assert not any(method == 'session.submit' for method, _ in calls)
    [(owner, path, before)] = snapshot
    panel.hide()
    assert path.exists() and path.read_bytes() == before
    assert panel._composer_owner() == owner
    assert panel.input_text() == 'saved fork' and panel.attachment_paths == [other]
    panel.show()
    _switch(panel, lane)
    assert panel.select_session(A)
    assert panel.input_text() == 'saved fork' and panel.attachment_paths == [other]
    assert path.read_bytes() == before
    if empty:
        assert main.read().state == draft_store.READ_MISSING
    else:
        draft = main.read().draft
        assert draft.text == 'editing main' and Path(attachment_ref.resolve(draft.refs[0]).path) == doc


def test_history_head_wins_over_stale_local_branch(history):
    panel, lane, _ = history
    key = _queue(panel)
    identity = lane.assistant().identity(A)
    anchor = next(e['eventId'] for e in events(8) if e['category'] == 'user_intent'
                  and e['identity']['turnId'] == lane.history[-1].turn_id)
    # 另一客户端改变服务器分支，本地没有收到 remember_branch。
    report = lane.assistant().client().recall(
        identity, anchor_event_id=anchor, turn_id=lane.history[-1].turn_id)
    assert report.forked
    _switch(panel, lane)
    assert panel.select_session(A)
    assert lane._history_pager.identity.branch_id == report.branch_id
    assert panel.recall_queued(key).status == 'other_session'
