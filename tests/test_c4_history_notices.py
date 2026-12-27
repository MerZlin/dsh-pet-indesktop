import os
from threading import Event
from uuid import uuid4

import pytest

from pet.assistant import harness_context
from pet.harness_client import HarnessClient, HarnessSupervisor, Submission
from pet.harness_client.errors import HarnessRpcError
from pet.harness_client.transport import NamedPipeTransport
from tests.test_harness_client_support import drain_until, harness_binary, isolated, make_identity
from tests.test_harness_digest_wire_history import provider as wire_provider  # noqa: F401


@pytest.mark.parametrize('mode', ['clear', 'delete'])
def test_second_subscribed_client_applies_authoritative_history_boundary(tmp_path, mode, request):
    binary = harness_binary()
    if os.name != 'nt' or not binary:
        pytest.skip('requires the genuine Windows named pipe and built Harness')
    profile = 'profile:c4-notice-' + uuid4().hex[:8]
    identity = make_identity('session:c4-notice', profile=profile)
    with isolated(tmp_path):
        supervisor = HarnessSupervisor(tmp_path / 'state', binary=binary, connect_timeout=20,
                                       request_timeout=25, keep_alive=False)
        base, requests = request.getfixturevalue('wire_provider')
        marker = 'CLEARED_NOTICE_MARKER'
        args = ['--workspace-id', 'workspace:c4', '--provider', 'openai', '--base-url', base,
                '--model', 'fixture', '--auth-mode', 'none', '--context-window', '131072',
                '--max-output-tokens', '4096']
        try:
            first = supervisor.acquire(profile, root=tmp_path / 'store', transport='pipe', extra_args=args)
            writer = first.client
            writer.attach(identity)
            original = harness_context.build({}, user_text=marker, original_user_text=marker)
            writer.submit(Submission(identity, 'submission:c4-notice', harness_context.payload_for(original)))
            writer.wait_for_terminal(identity, timeout=30)
            high = writer.list_all_sessions()[0].last_published_sequence
            assert len(requests) == 1 and marker in str(requests[0]['messages'])
            reader = HarnessClient(NamedPipeTransport(profile, store_root=tmp_path / 'store', connect_timeout=15), profile_id=profile)
            reader.start()
            try:
                reader.attach_recent(identity, limit_events=20)
                projected = reader.projection(identity)
                assert any(row.category == 'user_intent' for row in projected.recent_events(20))
                notified = Event()
                notices = []

                def notice(item):
                    if getattr(item, 'kind', '') == 'history_invalidated':
                        notices.append(item.params)
                        notified.set()
                remove = reader.subscribe(notice)

                class Adapter:
                    def client(self):
                        return reader

                    def identity(self, _):
                        return identity

                config = {'chat_memory_enabled': True}
                next_turn = harness_context.build({}, user_text='fresh second-client request')
                prior = harness_context.with_history_memory(next_turn, config, Adapter(), identity.session_id)
                assert marker in harness_context.payload_for(prior)['context']['history']
                try:
                    wire = identity.to_wire(instance_id=writer.instance_id, instance_epoch=writer.instance_epoch)
                    assert writer.call('history.invalidate', {'identity':wire,'mode':mode})['invalidated']
                    assert notified.wait(5), 'second independent real control connection did not get the boundary'
                    assert marker not in str(notices)
                    assert not projected.recent_events(20)
                    assert not reader.fetch_range(identity, 1, 20)
                    assert len(requests) == 1
                    follow_up = harness_context.with_history_memory(next_turn, config, Adapter(), identity.session_id)
                    submission = Submission(identity, 'submission:after-notice', harness_context.payload_for(follow_up))
                    if mode == 'clear':
                        reader.submit(submission)
                        drain_until(reader, lambda row: getattr(row, 'category', '') == 'turn_terminal'
                                    and row.envelope['sequence'] > high)
                        assert len(requests) == 2 and marker not in str(requests[-1]['messages'])
                        assert not reader._apply_history_boundary(notices[0])
                        assert any(row.category == 'user_intent' for row in projected.recent_events(20))
                    else:
                        with pytest.raises(HarnessRpcError):
                            reader.submit(submission)
                        assert len(requests) == 1
                finally:
                    remove()
            finally:
                reader.close()
            reconnected = HarnessClient(NamedPipeTransport(profile, store_root=tmp_path / 'store', connect_timeout=15), profile_id=profile)
            reconnected.start()
            try:
                reconnected.attach_recent(identity, limit_events=20)
                events = reconnected.projection(identity).recent_events(20)
                assert marker not in str(events)
                assert any(row.category == 'user_intent' for row in events) is (mode == 'clear')
            finally:
                reconnected.close()
        finally:
            supervisor.close()
