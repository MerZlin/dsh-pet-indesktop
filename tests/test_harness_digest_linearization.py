import pytest

from pet.assistant import harness_context, harness_digest
from pet.harness_client import HarnessClient, Submission
from tests.test_harness_client_support import child_env, drain_until, harness_binary, isolated, make_identity, write_script


@pytest.mark.parametrize('invalidate_before_review', [True, False])
def test_last_authoritative_review_is_the_inflight_boundary(tmp_path, monkeypatch, invalidate_before_review):
    if harness_binary() is None:
        pytest.skip('requires a built pet-harness')
    marker = '跨复核边界不复活🙂'
    identity = make_identity('session:c4-review')
    script = write_script(tmp_path, [{'text': 'ack', 'finishReason': 'stop'}] * 3)
    with isolated(tmp_path):
        with HarnessClient.open_stdio(str(tmp_path / 'store'), env=child_env(tmp_path), script=str(script),
                                      approval='allow', extra_args=['--workspace-id', 'workspace:c4']) as client:
            client.attach(identity)
            context = harness_context.build({'chat_memory_enabled': False}, user_text=marker,
                                            original_user_text=marker)
            client.submit(Submission(identity, 'submission:c4-review', harness_context.payload_for(context)))
            client.wait_for_terminal(identity, timeout=40)
            rpc = client.call
            reads = 0
            def invalidate():
                result = rpc('history.invalidate', {'identity': identity.to_wire(
                    instance_id=client.instance_id, instance_epoch=client.instance_epoch), 'mode': 'clear'})
                assert result['invalidated']
                drain_until(client, lambda item: getattr(item, 'kind', '') == 'history_invalidated')
            def barrier(method, *args, **kwargs):
                nonlocal reads
                if method != 'history.memorySources':
                    return rpc(method, *args, **kwargs)
                reads += 1
                if reads == 2 and invalidate_before_review:
                    invalidate()
                response = rpc(method, *args, **kwargs)
                if reads == 2 and not invalidate_before_review:
                    invalidate()
                return response
            monkeypatch.setattr(client, 'call', barrier)
            class Assistant:
                def client(self):
                    return client
                def identity(self, _session):
                    return identity

            follow_up = harness_context.build({'chat_memory_enabled': False}, user_text='followup')
            high = client.list_all_sessions()[0].last_published_sequence
            for index in range(2):
                assembled = harness_context.with_history_memory(
                    follow_up, {'chat_memory_enabled': True}, Assistant(), identity.session_id)
                payload = harness_context.payload_for(assembled)
                assert (marker in payload['text']) is (index == 0 and not invalidate_before_review)
                client.submit(Submission(identity, f'submission:review-follow-{index}', payload))
                events = drain_until(client, lambda item: getattr(item, 'category', '') == 'turn_terminal'
                                     and item.envelope['sequence'] > high)
                high = events[-1].envelope['sequence']
                assert len(client.usage(identity, turn_id=events[-1].identity.turn_id).requests) == 1
            assert reads == 3
