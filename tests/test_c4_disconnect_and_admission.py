from pathlib import Path
from threading import Event
from time import perf_counter

import pytest

from pet.assistant import harness_sessions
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
