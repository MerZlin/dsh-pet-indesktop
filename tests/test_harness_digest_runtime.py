import pytest

from pet.assistant import harness_context, harness_digest
from pet.harness_client import HarnessClient, Submission
from tests.test_harness_client_support import child_env, harness_binary, isolated, make_identity, write_script


def test_live_digest_reads_current_events_and_invalidates_clear(tmp_path):
    if harness_binary() is None:
        pytest.skip('requires a built pet-harness')
    root = tmp_path / 'store'
    identity = make_identity('session:c4-digest')
    script = write_script(tmp_path, [{'text': 'ack', 'finishReason': 'stop'}])
    with isolated(tmp_path):
        client = HarnessClient.open_stdio(str(root), env=child_env(tmp_path), script=str(script),
                                          approval='allow', extra_args=['--workspace-id', 'workspace:c4'])
        try:
            client.attach(identity)
            raw = '  留住 𐐀\r\n原话。 '
            ctx = harness_context.build({'chat_memory_enabled': False}, user_text=raw,
                                        original_user_text=raw)
            payload = harness_context.payload_for(ctx, extra={'sourceKind': 'ui'})
            client.submit(Submission(identity, 'submission:c4-digest', payload))
            client.wait_for_terminal(identity, timeout=40)
            params = {'identity': identity.to_wire(
                instance_id=client.instance_id, instance_epoch=client.instance_epoch)}
            result = client.call('history.memorySources', params)
            source, = result['sources']
            assert source['eventId']
            assert client.read_blob_bytes(source['userTextRef']['digest']) == raw.encode('utf-8')
            assert harness_digest.read_original(client, identity, source['eventId']) == raw
            block = harness_digest.render(client, identity)
            assert block and '"periods":[["day",' in block
            assert '["week",' not in block and '["month",' not in block
            assert block.count('原话') == 1
            assert harness_digest.render(client, identity, budget=16) == ''
            assert harness_digest.read_original(client, make_identity('session:other'), source['eventId']) is None
            assert client.call('history.invalidate', {**params, 'mode': 'clear'})['invalidated']
            assert client.call('history.memorySources', params)['sources'] == []
            assert harness_digest.read_original(client, identity, source['eventId']) is None
            assert client.read_blob_bytes(source['userTextRef']['digest']) == raw.encode('utf-8')
            assert client.call('history.invalidate', {**params, 'mode': 'delete'})['invalidated']
            assert not client.list_all_sessions()
        finally:
            client.close()


@pytest.mark.parametrize('operation', ['forget', 'purge'])
def test_forget_rebuild_and_workspace_visibility(tmp_path, operation):
    if harness_binary() is None:
        pytest.skip('requires a built pet-harness')
    root = tmp_path / 'store'
    identity = make_identity('session:c4-forget')
    script = write_script(tmp_path, [{'text': 'ack', 'finishReason': 'stop'}])
    raw = '历史候选：我偏爱白茶。'
    with isolated(tmp_path):
        def open_at(workspace, assistant='assistant:first'):
            return HarnessClient.open_stdio(str(root), env=child_env(tmp_path), script=str(script),
                                             approval='allow', extra_args=[
                                                 '--workspace-id', workspace, '--assistant-id', assistant])

        with open_at('workspace:first') as client:
            client.attach(identity)
            context = harness_context.build({'chat_memory_enabled': False}, user_text=raw,
                                            original_user_text=raw)
            payload = harness_context.payload_for(context, extra={'sourceKind': 'ui'})
            client.submit(Submission(identity, 'submission:c4-forget', payload))
            client.wait_for_terminal(identity, timeout=40)
            block = harness_digest.render(client, identity)
            assert raw in block
        with open_at('workspace:other') as client:
            assert not harness_digest.render(client, identity)
        with open_at('workspace:first', 'assistant:other') as client:
            assert not harness_digest.render(client, identity)
        with open_at('workspace:first') as client:
            assert harness_digest.render(client, identity) == block
            entry = client.call('memory.mutate', {
                'operation': 'add', 'mutationId': 'mutation:c4-add',
                'draft': {'scope': 'workspace', 'scopeId': 'workspace:first', 'kind': 'fact',
                          'origin': 'explicit_user', 'text': '我偏爱白茶。'},
            })['entry']
            assert client.call('memory.mutate', {
                'operation': operation, 'mutationId': 'mutation:c4-remove', 'entryId': entry['id'],
            })['outcome'] == 'applied'
            assert not harness_digest.render(client, identity)
        with open_at('workspace:first') as client:
            assert not harness_digest.render(client, identity)


def test_recall_successor_excludes_rewritten_history(tmp_path):
    from tests.test_harness_client_support import drain_until

    if harness_binary() is None:
        pytest.skip('requires a built pet-harness')
    root = tmp_path / 'store'
    identity = make_identity('session:c4-rewrite')
    script = write_script(tmp_path, [{'text': 'ack', 'finishReason': 'stop'}] * 3)
    with isolated(tmp_path):
        with HarnessClient.open_stdio(str(root), env=child_env(tmp_path), script=str(script),
                                      approval='allow', extra_args=['--workspace-id', 'workspace:c4']) as client:
            client.attach(identity)

            def send(target, number, text, after=0):
                ctx = harness_context.build({'chat_memory_enabled': False}, user_text=text,
                                            original_user_text=text)
                client.submit(Submission(target, f'submission:c4-rewrite-{number}',
                                         harness_context.payload_for(ctx)))
                events = drain_until(client, lambda item: getattr(item, 'category', '') == 'turn_terminal'
                                     and item.envelope['sequence'] > after)
                return next(item for item in events if getattr(item, 'category', '') == 'user_intent'
                            and item.envelope['sequence'] > after), events[-1].envelope['sequence']

            _, high = send(identity, 1, '保留这条')
            removed, _ = send(identity, 2, '废弃这条', high)
            assert '废弃这条' in harness_digest.render(client, identity)
            receipt = client.recall(identity, anchor_event_id=removed.envelope['eventId'],
                                    turn_id=removed.identity.turn_id)
            assert receipt.status == 'forked'
            assert not harness_digest.render(client, identity)
            successor = make_identity(identity.session_id, branch=receipt.branch_id)
            client.attach(successor)
            send(successor, 3, '替代这条')
            block = harness_digest.render(client, successor)
            assert '保留这条' in block
            assert '替代这条' in block
            assert '废弃这条' not in block


def test_real_retention_watermark_cuts_original_source(tmp_path):
    from tests.test_harness_client_support import drain_until, wait_until

    if harness_binary() is None:
        pytest.skip('requires a built pet-harness')
    root = tmp_path / 'store'
    identity = make_identity('session:c4-retention')
    script = write_script(tmp_path, [{'text': 'ack', 'finishReason': 'stop'}] * 2)
    with isolated(tmp_path):
        with HarnessClient.open_stdio(str(root), env=child_env(tmp_path), script=str(script),
                                      approval='allow', extra_args=['--workspace-id', 'workspace:c4',
                                                                    '--retention-events', '8']) as client:
            client.attach(identity)
            after = 0
            for index, text in enumerate(('即将裁掉', '最近保留')):
                ctx = harness_context.build({'chat_memory_enabled': False}, user_text=text,
                                            original_user_text=text)
                client.submit(Submission(identity, f'submission:c4-retention-{index}',
                                         harness_context.payload_for(ctx)))
                events = drain_until(client, lambda item: getattr(item, 'category', '') == 'turn_terminal'
                                     and item.envelope['sequence'] > after)
                after = events[-1].envelope['sequence']
                if index == 0:
                    first = next(item for item in events if getattr(item, 'category', '') == 'user_intent')
                    assert harness_digest.read_original(client, identity, first.envelope['eventId']) == text
            wait_until(lambda: harness_digest.read_original(client, identity, first.envelope['eventId']) is None,
                       timeout=10)
            assert '最近保留' in harness_digest.render(client, identity)
