import pytest

from pet.assistant import harness_context, harness_digest
from pet.harness_client import HarnessClient, Submission
from tests.test_harness_client_support import child_env, drain_until, harness_binary, isolated, make_identity
from tests.test_harness_digest_wire_history import ordinary_messages
from tests.test_harness_digest_wire_history import provider as wire_provider  # noqa: F401


@pytest.mark.parametrize('mode', ['forget', 'purge'])
def test_model_history_does_not_replay_a_previous_requests_c4_copy(tmp_path, request, mode):
    if harness_binary() is None:
        pytest.skip('requires a built pet-harness')
    base, requests = request.getfixturevalue('wire_provider')
    marker = 'ONLY_THE_ORIGINAL_A_REMAINS'
    original_b = marker + ' B 原话包含用户写的 [c4-excerpts-v1]，不要删。'
    identity = make_identity('session:c4-forgotten-copy')
    config = {'chat_memory_enabled': True}
    args = ['--workspace-id', 'workspace:c4', '--provider', 'openai', '--base-url', base,
            '--model', 'fixture', '--auth-mode', 'none',
            '--context-window', '131072', '--max-output-tokens', '4096']
    with isolated(tmp_path):
        state = {'client': None, 'high': 0}

        class Adapter:
            def client(self):
                return state['client']

            def identity(self, _):
                return identity

        def send(number, text, include_digest=False):
            """One turn, built by the product's own assembly.

            `include_digest` is the product's seam for "this request also sees the C4 copy":
            `with_history_memory` renders the current digest and re-derives the final text
            *and* its `applicationSource` from the same assembly, so the excerpt in
            `history` is a declared application range. Appending the render to
            `context.history` after `build` would leave it undeclared, and an undeclared
            excerpt is exactly what the product refuses to send.
            """
            client = state['client']
            context = harness_context.build({}, user_text=text, original_user_text=text)
            if include_digest:
                context = harness_context.with_history_memory(
                    context, config, Adapter(), identity.session_id)
            payload = harness_context.payload_for(context)
            client.submit(Submission(identity, f'submission:copy-{number}', payload))
            events = drain_until(client, lambda row: getattr(row, 'category', '') == 'turn_terminal'
                                 and row.envelope['sequence'] > state['high'])
            state['high'] = events[-1].envelope['sequence']
            return payload

        # First open: the seed's own words become a real source, and its proof is cached
        # before retention can remove the event.
        with HarnessClient.open_stdio(
                str(tmp_path / 'store'), env=child_env(tmp_path), approval='allow',
                extra_args=args) as client:
            state['client'] = client
            client.attach(identity)
            send(1, marker + ' seed request words ' + 'long original ' * 12)
            excerpt = harness_digest.render(client, identity)
            assert marker in excerpt

        # Second open: the small window commits the retention floor and removes the seed
        # event, while its proof remains cached. No turn is made here.
        with HarnessClient.open_stdio(
                str(tmp_path / 'store'), env=child_env(tmp_path), approval='allow',
                extra_args=args + ['--retention-events', '2']) as client:
            assert client.attach_recent(identity, limit_events=4) > 0

        # Third open: the normal window keeps B observable. The setup turn absorbs the
        # product's retention-gap compaction, so B's frame below is a target POST.
        with HarnessClient.open_stdio(
                str(tmp_path / 'store'), env=child_env(tmp_path), approval='allow',
                extra_args=args) as client:
            state['client'] = client
            state['high'] = 0
            assert client.attach_recent(identity, limit_events=4) > 0
            send('setup', 'retention setup request')
            excerpt = harness_digest.render(client, identity)
            assert marker in excerpt
            assert '"sourceState":"past-retention"' in excerpt
            payload_b = send(3, original_b, include_digest=True)
            # The copy B carried is a declared application of that request, not text the fixture
            # slipped in beside the assembly.
            source = payload_b['context']['structured']['applicationSource']
            assert source['applications'], source
            b_frame = requests[-1]
            assert any('【近期纪要：日／周／月】' in str(message) and marker in str(message)
                       for message in b_frame['messages'])
            added = client.call('memory.mutate', {'operation': 'add', 'mutationId': 'mutation:c4-copy-add', 'draft': {
                'scope': 'session', 'scopeId': identity.session_id, 'kind': 'fact', 'origin': 'explicit_user',
                'text': 'c4 test fact'}})['entry']
            assert client.call('memory.mutate', {'operation': mode, 'mutationId': 'mutation:c4-copy-delete',
                                                 'entryId': added['id']})['outcome'] == 'applied'
            reviewed = harness_digest.render(client, identity)
            assert marker not in reviewed
            # C asks once, with no copy of its own: what the model still sees of B's turn is B's
            # durable record, replayed by the kernel — the place the copy gets removed. The
            # marker is also in B's own user text, so exactly one user-written copy remains.
            send(4, 'C fresh request')
            messages = requests[-1]['messages']
            copied = [message['content'] for message in messages if '【近期纪要：日／周／月】' in str(message)]
            assert not copied
            ordinary = ordinary_messages(messages)
            assert sum(str(message).count(marker) for message in ordinary) == 1
            assert any(message['role'] == 'user' and marker in str(message) for message in ordinary)
            assert any(message['role'] == 'user' and original_b in str(message) for message in ordinary)
