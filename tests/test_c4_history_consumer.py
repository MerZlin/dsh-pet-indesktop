from threading import Event
from uuid import uuid4

import pytest

from pet.harness_client import HarnessClient, HarnessSupervisor, Submission
from pet.harness_client.errors import HarnessRpcError
from pet.harness_client.projection import ProtocolNotice, SessionProjection, durable_from_envelope
from pet.harness_client.transport import NamedPipeTransport
from tests.test_harness_client_support import harness_binary, isolated, make_identity, write_script
from tests.test_harness_turn_scope import FIRST, SECOND, _first_turn, _identity, _terminal, _user_intent
import sys


def test_history_boundary_filters_history_without_rewriting_terminal():
    projection = SessionProjection(_identity())
    _first_turn(projection)
    projection.note_receipt('accepted', {'accepted': True})
    projection.apply_history_boundary(3)
    assert not projection.recent_events(20)
    assert projection.terminal_turn_id == FIRST and projection.terminal_sequence == 3
    assert projection.receipts == {'accepted': {'accepted': True}}
    projection.apply_durable(durable_from_envelope(_user_intent(SECOND, 4)))
    projection.apply_history_boundary(6)
    projection.apply_durable(durable_from_envelope(_terminal(SECOND, 6, 'completed', [])))
    assert projection.terminal_turn_id == SECOND and projection.terminal_sequence == 6
    assert not projection.recent_events(20)


def test_history_malformed_frame_reaches_protocol_diagnostics():
    client = HarnessClient(None)
    received = []
    client.subscribe(received.append)
    client._dispatch({'method': 'server.notice', 'params': {'kind': 'history_invalidated'}})
    assert len(received) == 1 and isinstance(received[0], ProtocolNotice)


def test_repeated_attach_retires_old_subscription(tmp_path):
    profile = 'profile:c4-repeat-' + uuid4().hex[:8]
    identity = make_identity('session:c4-repeat', profile=profile)
    with isolated(tmp_path), HarnessClient.open_stdio(str(tmp_path / 'store'), profile_id=profile,
            binary=str(harness_binary()), script=str(write_script(tmp_path, []))) as client:
        first = client.attach(identity)
        second = client.attach(identity)
        if first.subscription_id != second.subscription_id:
            with pytest.raises(HarnessRpcError, match='not_attached'):
                client.detach(first.subscription_id)
        assert client.detach(second.subscription_id)['detached']


@pytest.mark.skipif(sys.platform != "win32", reason="非 Windows 命名管道传输语义（POSIX 为 stdio）")
def test_notice_arriving_before_attach_caller_wakes_is_not_lost(tmp_path, monkeypatch):
    profile = 'profile:c4-handoff-' + uuid4().hex[:8]
    identity = make_identity('session:c4-handoff', profile=profile)
    with isolated(tmp_path):
        supervisor = HarnessSupervisor(tmp_path / 'state', binary=harness_binary(), connect_timeout=20,
                                       request_timeout=25, keep_alive=False)
        try:
            writer = supervisor.acquire(profile, root=tmp_path / 'store', transport='pipe',
                                        extra_args=['--script', str(write_script(tmp_path, [
                                            {'text': 'old answer', 'finishReason': 'stop'}]))]).client
            writer.attach(identity)
            writer.submit(Submission(identity, 'submission:c4-handoff', {'text': 'old intent'}))
            writer.wait_for_terminal(identity, timeout=40)
            with HarnessClient(NamedPipeTransport(profile, store_root=tmp_path / 'store', connect_timeout=15), profile_id=profile) as reader:
                original = reader._request
                dispatched = Event()
                dispatch = reader._dispatch
                observed = []
                reader.subscribe(observed.append)

                def track(frame):
                    dispatch(frame)
                    if (frame.get('params') or {}).get('kind') == 'history_invalidated':
                        dispatched.set()

                def interleave(method, *args, **kwargs):
                    result = original(method, *args, **kwargs)
                    if method == 'session.attach':
                        wire = identity.to_wire(instance_id=writer.instance_id, instance_epoch=writer.instance_epoch)
                        assert writer.call('history.invalidate', {'identity': wire, 'mode': 'clear'})['invalidated']
                        assert dispatched.wait(10)
                    return result

                monkeypatch.setattr(reader, '_dispatch', track)
                monkeypatch.setattr(reader, '_request', interleave)
                reader.attach(identity)
                assert any(getattr(notice, 'kind', '') == 'history_invalidated' for notice in observed)
                assert not reader.projection(identity).recent_events(20)
        finally:
            supervisor.close()


@pytest.mark.skipif(sys.platform != "win32", reason="非 Windows 命名管道传输语义（POSIX 为 stdio）")
def test_local_queue_overflow_requires_fresh_connection(tmp_path):
    from pet.harness_client.errors import HarnessBackpressure
    from tests.test_harness_client_support import drain_until

    profile = 'profile:c4-overflow-' + uuid4().hex[:8]
    identity = make_identity('session:c4-overflow', profile=profile)
    with isolated(tmp_path):
        supervisor = HarnessSupervisor(tmp_path / 'state', binary=harness_binary(), connect_timeout=20,
                                       request_timeout=25, keep_alive=False)
        try:
            writer = supervisor.acquire(profile, root=tmp_path / 'store', transport='pipe',
                                        extra_args=['--script', str(write_script(tmp_path, [
                                            {'text': 'settled reply', 'finishReason': 'stop'}]))]).client
            root = tmp_path / 'store'
            attach = lambda: HarnessClient(NamedPipeTransport(profile, store_root=root, connect_timeout=15), profile_id=profile)
            with HarnessClient(NamedPipeTransport(profile, store_root=root, connect_timeout=15), profile_id=profile,
                               queue_size=1) as reader:
                reader.attach(identity)
                writer.attach(identity)
                writer.submit(Submission(identity, 'submission:c4-overflow', {'text': 'recoverable intent'}))
                drain_until(writer, lambda item: getattr(item, 'category', '') == 'turn_terminal')
                with pytest.raises(HarnessBackpressure):
                    for _ in range(10):
                        reader.next_event(timeout=10)
                with pytest.raises(HarnessBackpressure):
                    reader.call('ping', {})
            with attach() as recovered:
                assert recovered.attach_recent(identity, limit_events=20) > 0
                assert recovered.projection(identity).terminal
        finally:
            supervisor.close()


def test_late_boundary_keeps_new_display_and_approval_but_blocks_old_frames():
    from pet.harness_client.projection import ApprovalRequest, EventIdentity, event_from_notification
    from tests.test_harness_projection import display
    from tests.test_harness_turn_scope import _wire

    projection = SessionProjection(_identity())
    _first_turn(projection)
    projection.apply_durable(durable_from_envelope(_user_intent(SECOND, 4)))

    def approval(turn):
        return ApprovalRequest(EventIdentity.from_wire(_wire(turn)), 'request:' + turn, 1, '', '', 'approve')

    def snapshot(turn, text):
        return event_from_notification(dict(display(1, 1, text, mode='snapshot'), identity=_wire(turn)))

    projection.apply_display(snapshot(SECOND, 'fresh streaming text'))
    assert projection.note_approval(approval(SECOND))
    projection.apply_history_boundary(3)
    assert projection.display_text() == 'fresh streaming text'
    assert projection.pending_approvals() == (approval(SECOND),)
    projection.apply_display(snapshot(FIRST, 'late retired text'))
    assert not projection.note_approval(approval(FIRST))
    assert projection.display_text() == 'fresh streaming text'
    projection.apply_durable(durable_from_envelope(_terminal(SECOND, 5, 'completed', [])))
    assert projection.terminal_turn_id == SECOND
