from pathlib import Path
from threading import Event
from time import perf_counter

import pytest

from pet.assistant import harness_sessions
from pet.assistant.panel import AssistantPanel
from pet.harness_client import HarnessClient
from pet.harness_client.projection import (
    ApprovalRequest, EventIdentity, SessionProjection, durable_from_envelope, event_from_notification,
)
from scripts.bench_session_open import events, seed_store
from tests.test_assistant_harness_reconcile_e2e import _kill
from tests.test_assistant_harness_sessions import _config, _pump, _release, app
from tests.test_harness_client_support import harness_binary, isolated, write_script
from tests.test_harness_projection import display
from tests.test_harness_turn_scope import FIRST, SECOND, _first_turn, _identity, _terminal, _user_intent, _wire
import sys


def _fixture(tmp_path):
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    config = _config(tmp_path / 'config', workspace=workspace, script=write_script(tmp_path, []),
                     assistant_harness_engine='pipe')
    root = config.get('assistant_harness_root')
    with HarnessClient.open_stdio(root, binary=str(harness_binary()), workspace=str(workspace),
                                  script=config.get('assistant_harness_script')):
        pass
    seed_store(Path(root), list(events(32)))
    key = 'session:bench-32'
    harness_sessions.note_session(config, key, title='history fixture')
    return config, key


def _clear(client, identity):
    wire = identity.to_wire(instance_id=client.instance_id, instance_epoch=client.instance_epoch)
    return client.call('history.invalidate', {'identity': wire, 'mode': 'clear'})


@pytest.mark.skipif(sys.platform != "win32", reason="非 Windows 管道断连客户端身份或慢写顺序语义差异（留专项核查）")
def test_static_second_window_retires_on_bare_eof_and_reopens(tmp_path, monkeypatch):
    with isolated(tmp_path):
        config, key = _fixture(tmp_path)
        a, b = AssistantPanel(config), AssistantPanel(config)
        try:
            a.show()
            b.show()
            assert a.select_session(key) and b.select_session(key)
            ap, bp = a._harness_lane._history_pager, b._harness_lane._history_pager
            reader = bp.client
            assert ap.client is not reader and a._bubbles and b._bubbles
            missed = Event()
            dispatch = reader._dispatch
            observed = []
            reader.subscribe(observed.append)

            def drop_notice(frame):
                if (frame.get('params') or {}).get('kind') == 'history_invalidated':
                    missed.set()
                else:
                    dispatch(frame)

            calls = []
            call = HarnessClient._request

            def record(self, method, *args, **kwargs):
                calls.append(method)
                return call(self, method, *args, **kwargs)

            monkeypatch.setattr(reader, '_dispatch', drop_notice)
            monkeypatch.setattr(HarnessClient, '_request', record)
            ack = _clear(ap.client, ap.identity)
            assert missed.wait(10) and b._bubbles
            pid = a._harness_lane.assistant()._supervisor.read_state(reader.profile_id)['pid']
            started = perf_counter()
            _kill(pid)
            assert _pump(lambda: reader.failure is not None, budget=15)
            assert _pump(lambda: not b._bubbles, budget=5), 'bare EOF left stale history on screen'
            retired = perf_counter()
            assert _pump(lambda: bp.client is not None and bp.client is not reader
                         and bp.client.projection(bp.identity).history_revision ==
                         (ack['historyVersion'], ack['visibleThroughSequence']), budget=30)
            assert not b._bubbles and not b._harness_lane.history
            notices = [ev for ev in observed if getattr(ev, 'kind', '') == 'disconnect']
            assert len(notices) == 1
            assert (notices[0].instance_id, notices[0].instance_epoch) == (reader.instance_id, reader.instance_epoch)
            assert 'session.submit' not in calls
            print(f'kill→retire {(retired - started)*1000:.1f} ms, kill→restore {(perf_counter()-started)*1000:.1f} ms')
        finally:
            _release(b)
            _release(a)


def test_rejected_first_page_rereads_without_consuming_view(tmp_path, monkeypatch):
    with isolated(tmp_path):
        config, key = _fixture(tmp_path)
        panel = AssistantPanel(config)
        original = harness_sessions.open_transcript
        reads = []

        def invalidate_between_read_and_watch(*args, **kwargs):
            page = original(*args, **kwargs)
            reads.append(page)
            if len(reads) == 1:
                assert _clear(page.client, page.identity)['invalidated']
            return page

        monkeypatch.setattr(harness_sessions, 'open_transcript', invalidate_between_read_and_watch)
        try:
            panel.show()
            assert panel.select_session(key)
            lane = panel._harness_lane
            assert not lane.rewind_turn and lane.last_view is not reads[0].view
            assert _pump(lambda: len(reads) == 2, budget=10)
            app.processEvents()
            assert not panel._bubbles and not lane.history and not lane.rewind_turn
        finally:
            _release(panel)


@pytest.mark.parametrize('reseed', [False, True])
def test_boundary_requires_evidence_after_previous_turns_are_evicted(reseed):
    projection = SessionProjection(_identity())
    _first_turn(projection)
    projection.apply_history_boundary(3)
    seq = 4
    for index in range(12):
        turn = f'turn:{index}'
        projection.apply_durable(durable_from_envelope(_user_intent(turn, seq)))
        projection.apply_durable(durable_from_envelope(_terminal(turn, seq + 1, 'completed', [])))
        seq += 2
    projection.apply_history_boundary(seq - 1)
    if reseed:
        seq += 2
        projection.apply_recent((durable_from_envelope(_user_intent(SECOND, seq)),))
    else:
        projection.apply_durable(durable_from_envelope(_user_intent(SECOND, seq)))
    projection.apply_durable(durable_from_envelope(_terminal(SECOND, seq + 1, 'completed', [])))

    def frame(turn, text):
        return event_from_notification(dict(display(1, 1, text, mode='snapshot'), identity=_wire(turn)))

    def approval(turn):
        return ApprovalRequest(EventIdentity.from_wire(_wire(turn)), 'request:' + turn, 1, '', '', 'approve')

    projection.apply_display(frame(FIRST, 'old'))
    projection.note_approval(approval(FIRST))
    assert projection.terminal_turn_id == SECOND
    assert not projection.pending_approvals()
    fresh = 'turn:fresh'
    projection.apply_display(frame(fresh, 'first frame'))
    projection.note_approval(approval(fresh))
    assert projection.terminal_turn_id == SECOND and not projection.display_text()
    projection.apply_durable(durable_from_envelope(_user_intent(fresh, seq + 2)))
    assert projection.display_text() == 'first frame'
    assert projection.pending_approvals() == (approval(fresh),)
    projection.apply_durable(durable_from_envelope(_terminal(fresh, seq + 3, 'completed', [])))
    assert projection.terminal_turn_id == fresh
    projection.reset()
    projection.apply_display(frame(FIRST, 'old after reset'))
    assert not projection.current_turn and not projection.display_text()



def _live(turn, seq):
    return durable_from_envelope(_user_intent(turn, seq))


def _approval_frame(turn, *, delegated=False, suffix='', summary='approval'):
    route = _wire(turn)
    child = dict(route, sessionId='session:child', branchId='branch:child', turnId='turn:child')
    params = dict(identity=child if delegated else route, requestId='request:' + turn + suffix,
                  operationId='operation:child', targetDigest='sha256:' + 'a'*64, summary=summary)
    if delegated:
        params['delegation'] = dict(parentIdentity=route, taskId='task:test', expiresAt='2099-01-01T00:00:00Z')
    return dict(method='approval.request', params=params)


@pytest.mark.parametrize('early', [False, True])
def test_delegated_route_survives_claim_boundary_and_reseed(early):
    from pet.harness_client.projection import approval_from_notification

    projection = SessionProjection(_identity())
    _first_turn(projection)
    projection.apply_history_boundary(3)
    request = approval_from_notification(_approval_frame(SECOND, delegated=True)['params'])
    if early:
        assert not projection.note_approval(request)
        assert projection.apply_durable(_live(SECOND, 4)) == [request]
    else:
        projection.apply_durable(_live(SECOND, 4))
        assert projection.note_approval(request)
    projection.apply_history_boundary(3, version=1)
    assert projection.pending_approvals() == (request,)
    projection.apply_recent((_live(SECOND, 7),))
    assert projection.pending_approvals() == (request,)
    projection.apply_durable(_live('turn:next', 8))
    assert not projection.pending_approvals()


@pytest.mark.parametrize('big', [False, True])
def test_unconfirmed_display_cannot_starve_next_turn(big):
    from pet.harness_client.projection import approval_from_notification

    projection = SessionProjection(_identity())
    _first_turn(projection)
    projection.apply_history_boundary(3)
    for i in range(90):
        turn = f'turn:unconfirmed-{i % 10}'
        projection.apply_display(event_from_notification(dict(
            display(1, i + 1, 'x' * (120000 if big else 1), mode='snapshot'), identity=_wire(turn))))
    request = approval_from_notification(_approval_frame(SECOND)['params'])
    projection.apply_display(event_from_notification(dict(display(1, 1, 'fresh', mode='snapshot'),
                                                          identity=_wire(SECOND))))
    projection.note_approval(request)
    projection.apply_recent((_live(SECOND, 7),))
    assert projection.pending_approvals() == (request,)
    assert projection.display_text() == 'fresh'
    projection.apply_durable(durable_from_envelope(_terminal(SECOND, 8, 'completed', [])))
    assert projection.terminal_turn_id == SECOND


def test_approval_overflow_requests_explicit_resync():
    from pet.harness_client.projection import approval_from_notification

    projection = SessionProjection(_identity())
    _first_turn(projection)
    projection.apply_history_boundary(3)
    request = approval_from_notification(_approval_frame(SECOND, summary='x' * 300000)['params'])
    projection.note_approval(request)
    assert projection.resync_required
    assert 'resync_required' in projection.issue_codes()


@pytest.mark.parametrize('case', ['reset', 'notice', 'boundary', 'old', 'missing', 'empty', 'duplicate',
                                  'wrong_digest', 'bad_reference', 'receipt_first', 'durable_first'])
def test_submit_receipt_claim_is_scoped_and_does_not_advance_cursor(case, monkeypatch):
    from pet.harness_client.identity import Submission, payload_digest

    projection = SessionProjection(_identity())
    _first_turn(projection)
    projection.apply_history_boundary(3)
    submission = Submission(_identity(), 'submission:test', {'text': 'sample'})
    turn = FIRST if case == 'old' else SECOND
    if case == 'old':
        projection.apply_durable(_live('turn:already-current', 4))
    old_turn = projection.current_turn
    before = projection.high_watermark
    receipt = dict(status='accepted', turnId=turn, acceptedSequence=987, receiptId='receipt:test',
                   acceptedAt='2026-11-13T10:00:00Z', payloadDigest=payload_digest(submission.payload))
    result = dict(kind='submit', receipt=receipt, duplicateOf=None)
    if case == 'missing':
        del result['duplicateOf']
    if case in ('empty', 'duplicate'):
        result['duplicateOf'] = '' if case == 'empty' else 'receipt:test'
    if case == 'wrong_digest':
        receipt['payloadDigest'] = 'sha256:' + 'a'*64
    if case == 'bad_reference':
        receipt['resultRef'] = 'turn:someone-else'

    class Seam:
        instance_id, instance_epoch = 'instance:i1', 7
        submit = HarnessClient.submit

        def _require_profile(self, identity):
            assert identity == _identity()

        def projection(self, identity):
            assert identity == _identity()
            return projection

        def _request(self, method, params, timeout, *, on_result, before_write):
            assert method == 'session.submit'
            before_write()
            if case == 'reset':
                projection.reset()
            if case == 'notice':
                projection.apply_server_notice(dict(kind='test', resync='full_required'))
            if case == 'boundary':
                projection.apply_history_boundary(3, version=1)
            if case == 'durable_first':
                projection.apply_durable(_live(SECOND, 4))
            on_result(result)
            return result

    Seam().submit(submission)
    if case in ('receipt_first', 'durable_first'):
        assert projection.current_turn == SECOND
        assert projection.high_watermark == (4 if case == 'durable_first' else 3)
        generation = projection.turn_generation
        if case == 'receipt_first':
            projection.apply_durable(_live(SECOND, 4))
        assert projection.turn_generation == generation
        projection.apply_durable(durable_from_envelope(_terminal(SECOND, 5, 'completed', [])))
        assert projection.terminal_turn_id == SECOND
    else:
        assert projection.current_turn == ('' if case == 'reset' else old_turn)
        assert projection.high_watermark == (0 if case == 'reset' else before)


@pytest.mark.parametrize('removed', [False, True])
def test_anchor_retry_through_two_rejected_pages(tmp_path, monkeypatch, removed):
    from dataclasses import replace

    with isolated(tmp_path):
        config, key = _fixture(tmp_path)
        panel = AssistantPanel(config)
        anchor = next(row['eventId'] for row in events(32) if row['category'] == 'model_message')
        original = harness_sessions.open_transcript
        reads = []
        revealed = []
        reveal = panel._reveal_message

        def read(*args, **kwargs):
            reads.append(kwargs.get('message_id'))
            page = original(*args, **kwargs)
            if len(reads) <= 2:
                if removed and len(reads) == 2:
                    assert _clear(page.client, page.identity)['invalidated']
                return replace(page, history_revision=(-1, -1))
            return page

        def reveal_anchor(message_id):
            revealed.append(message_id)
            reveal(message_id)

        monkeypatch.setattr(harness_sessions, 'open_transcript', read)
        monkeypatch.setattr(panel, '_reveal_message', reveal_anchor)
        try:
            panel.show()
            assert panel._harness_lane.open_session(key, message_id=anchor)
            if removed:
                assert _pump(lambda: '这条消息已不在当前会话历史中' in panel.state_label.text(), budget=10)
                assert not panel._bubbles
            else:
                assert _pump(lambda: revealed == [anchor], budget=10)
                assert any(b.property('harnessMessageId') == anchor for b in panel._bubbles)
            assert reads == [anchor, anchor, anchor]
        finally:
            _release(panel)


@pytest.mark.parametrize('retire', ['close', 'destroy', 'navigate'])
def test_late_subscribe_eof_and_notice_share_one_worker(tmp_path, monkeypatch, retire):
    from PySide6.QtCore import QCoreApplication, QEvent
    from shiboken6 import isValid

    from pet.harness_client.errors import HarnessTransportClosed

    with isolated(tmp_path):
        config, key = _fixture(tmp_path)
        panel = AssistantPanel(config)
        lane = panel._harness_lane
        original = harness_sessions.open_transcript
        entered, release = Event(), Event()
        starts, workers, readers, applied = [], [], [], []
        accept = lane.accept_history_page

        def record(page, **kwargs):
            applied.append(page)
            return accept(page, **kwargs)

        def read(*args, **kwargs):
            from threading import current_thread

            starts.append(args[1])
            if len(starts) == 1:
                page = original(*args, **kwargs)
                readers.append(page.client)
                page.client._fail(HarnessTransportClosed('late subscription'))
                return page
            workers.append(current_thread())
            entered.set()
            assert release.wait(15)
            return None

        monkeypatch.setattr(lane, 'accept_history_page', record)
        monkeypatch.setattr(harness_sessions, 'open_transcript', read)
        try:
            panel.show()
            assert panel.select_session(key) and entered.wait(10)
            pager = lane._history_pager
            reader = readers[0]
            identity = pager.identity
            pager._changed.emit(reader, dict(mode='recall', identity=identity.to_wire(
                instance_id=reader.instance_id, instance_epoch=reader.instance_epoch)))
            QCoreApplication.sendPostedEvents(pager, QEvent.Type.MetaCall)
            if retire == 'destroy':
                # Destructor must be safe even without HarnessLane.close().
                pager.deleteLater()
                QCoreApplication.sendPostedEvents(pager, QEvent.Type.DeferredDelete)
                assert not isValid(pager)
            elif retire == 'navigate':
                lane.clear_history_pager()
            else:
                lane.close()
            release.set()
            for worker in workers:
                worker.join(15)
                assert not worker.is_alive()
            app.processEvents()
            assert starts == [key, key]
            assert not applied
        finally:
            release.set()
            for worker in workers:
                worker.join(15)
            _release(panel)


def test_delegated_route_answers_real_child_rpc(tmp_path, monkeypatch):
    from pet.harness_client.identity import SessionIdentity, Submission
    from tests.test_harness_client_stdio import _open
    from tests.test_harness_client_support import make_identity

    with isolated(tmp_path):
        root = tmp_path / 'root'
        target = root / 'workspace' / 'approval.txt'
        target.parent.mkdir(parents=True)
        script = write_script(tmp_path, [
            dict(toolCalls=[dict(name='fs.write', arguments=dict(path=target.as_posix(), content='approved'))],
                 finishReason='tool_use'),
            dict(text='done', finishReason='stop'),
        ])
        child = make_identity('session:approval-child')
        parent = SessionIdentity(child.profile_id, child.backend_id, 'session:approval-parent', 'branch:parent')
        parent_turn = 'turn:approval-parent'
        with _open(root, tmp_path, script=str(script), approval='ask') as client:
            client.attach(child)
            projection = client.projection(parent)
            projection.apply_history_boundary(0)
            wire = parent.to_wire(instance_id=client.instance_id, instance_epoch=client.instance_epoch,
                                  turn_id=parent_turn)
            row = _user_intent(parent_turn, 1)
            projection.apply_durable(durable_from_envelope(dict(row, identity=wire)))
            dispatch = client._dispatch
            observed = []
            client.subscribe(lambda item: observed.append(item) if isinstance(item, ApprovalRequest) else None)

            def add_delegation(frame):
                if frame.get('method') == 'approval.request':
                    params = dict(frame['params'], delegation=dict(parentIdentity=wire, taskId='task:test'))
                    frame = dict(frame, params=params)
                dispatch(frame)

            monkeypatch.setattr(client, '_dispatch', add_delegation)
            client.submit(Submission(child, 'submission:approval-child', {'text': 'write approval note'}))
            assert _pump(lambda: observed, budget=10)
            request, = observed
            assert request.identity.session() == child and request.route_identity.session() == parent
            assert projection.pending_approvals() == (request,)
            assert client.respond_approval(request, 'allow', identity=parent).resolved
            assert not projection.pending_approvals()
            client.wait_for_terminal(child, timeout=15)
            assert target.read_text(encoding='utf-8') == 'approved'


@pytest.mark.parametrize('terminal', [False, True])
def test_gap_claims_only_its_own_approval_bucket(terminal):
    from pet.harness_client.projection import approval_from_notification

    projection = SessionProjection(_identity())
    _first_turn(projection)
    projection.apply_history_boundary(3)
    a, b = 'turn:gap-a', 'turn:gap-b'
    request = approval_from_notification(_approval_frame(b)['params'])
    assert not projection.note_approval(request)
    assert not projection.pending_approvals()
    assert projection.apply_durable(_live(b, 6))
    projection.apply_durable(_live(a, 4))
    assert not projection.pending_approvals()
    assert projection.apply_durable(durable_from_envelope(_terminal(a, 5, 'completed', []))) == [request]
    assert projection.previous_turns[-1]['terminalState'] == 'completed'
    assert projection.pending_approvals() == (request,)
    if terminal:
        projection.apply_durable(durable_from_envelope(_terminal(b, 7, 'completed', [])))
        assert projection.terminal_turn_id == b
    else:
        projection.resolve_approval(request.request_id)
    assert not projection.pending_approvals()


@pytest.mark.parametrize('missing', ['historyVersion', 'throughSequence', 'identity', 'subscriptionId'])
def test_malformed_boundary_reopens_static_page(tmp_path, monkeypatch, missing):
    with isolated(tmp_path):
        config, key = _fixture(tmp_path)
        a, b = AssistantPanel(config), AssistantPanel(config)
        try:
            assert a.select_session(key) and b.select_session(key)
            ap, bp = a._harness_lane._history_pager, b._harness_lane._history_pager
            reader = bp.client
            assert a._bubbles and b._bubbles
            dispatch = reader._dispatch
            arrived = Event()

            def damage(frame):
                params = frame.get('params') or {}
                if params.get('kind') == 'history_invalidated':
                    params = dict(params)
                    del params[missing]
                    arrived.set()
                    dispatch(dict(frame, params=params))
                else:
                    dispatch(frame)

            monkeypatch.setattr(reader, '_dispatch', damage)
            ack = _clear(ap.client, ap.identity)
            assert arrived.wait(10)
            assert _pump(lambda: not b._bubbles and bp.client is not reader and bp.client is not None
                         and bp.client.projection(bp.identity).history_revision ==
                         (ack['historyVersion'], ack['visibleThroughSequence']), budget=15)
        finally:
            _release(b)
            _release(a)


def test_malformed_fact_refresh_leaves_static_bubbles(tmp_path, monkeypatch):
    with isolated(tmp_path):
        config, key = _fixture(tmp_path)
        panel = AssistantPanel(config)
        try:
            assert panel.select_session(key)
            lane = panel._harness_lane
            pager = lane._history_pager
            client, identity = pager.client, pager.identity
            bubbles = tuple(panel._bubbles)
            assert bubbles
            refreshed = []
            monkeypatch.setattr(lane, '_refresh_memory_page', lambda **kwargs: refreshed.append(kwargs))
            client._dispatch(dict(method='server.notice', params=dict(
                kind='history_invalidated', mode='purge', version=1, throughSequence=0,
                identity=identity.to_wire(instance_id=client.instance_id, instance_epoch=client.instance_epoch),
                subscriptionId=client._subscriptions[identity.key], factRevision='bad',
            )))
            assert _pump(lambda: refreshed == [{'facts_changed': True}], budget=5)
            assert tuple(panel._bubbles) == bubbles and pager.client is client and client.failure is None
        finally:
            _release(panel)
