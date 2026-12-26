import pytest

from pet.harness_client import HarnessClient, Submission
from tests.test_harness_client_support import child_env, drain_until, harness_binary, isolated, make_identity, write_script


@pytest.mark.parametrize('mode', ['clear', 'delete'])
def test_invalidation_commit_coordinate_is_recoverable_from_attach_and_fetch(tmp_path, mode):
    if harness_binary() is None:
        pytest.skip('requires an isolated Harness executable')
    identity = make_identity('session:c4-authority-wire')
    scripted = write_script(tmp_path, [{'text': 'ack', 'finishReason': 'stop'}] * 2)
    with isolated(tmp_path), HarnessClient.open_stdio(
            str(tmp_path / 'store'), env=child_env(tmp_path), script=str(scripted), approval='allow') as client:
        client.attach(identity)
        client.submit(Submission(identity, 'submission:before-boundary', {'text': 'old body'}))
        client.wait_for_terminal(identity, timeout=20)
        wire = identity.to_wire(instance_id=client.instance_id, instance_epoch=client.instance_epoch)
        old = client.list_all_sessions()[0].last_published_sequence
        ack = client.call('history.invalidate', {'identity': wire, 'mode': mode})
        assert ack.get('visibleThroughSequence') == old
        version = ack.get('historyVersion')
        assert type(version) is int and version > 0
        events = drain_until(client, lambda item: getattr(item, 'kind', '') == 'history_invalidated')
        notice = events[-1].params
        assert notice['throughSequence'] == old and notice['historyVersion'] == version
        if mode == 'clear':
            client.submit(Submission(identity, 'submission:after-boundary', {'text': 'fresh body'}))
            drain_until(client, lambda row: getattr(row, 'category', '') == 'turn_terminal'
                        and row.envelope['sequence'] > old)
        fetched = client.call('event.fetch', {'identity': wire, 'fromSequence': 1, 'limitEvents': 100})
        attach = {
            'identity': wire, 'cursor': {'mode': 'resume', 'instanceId': client.instance_id,
                                         'instanceEpoch': client.instance_epoch, 'sequence': 0},
            'subscription': {'wantDisplay': False, 'streams': []},
        }
        attached = client.call('session.attach', attach)
        for _ in range(3):
            replaced = client.call('session.attach', attach)
            assert replaced['subscriptionId'] != attached['subscriptionId']
            attached = replaced
        for result in (fetched, attached):
            assert result.get('visibleThroughSequence') == old
            assert result.get('historyVersion') == version
            assert (result['highWatermark'] > old) is (mode == 'clear')


def test_fact_notice_contains_committed_revision_and_scope(tmp_path):
    if harness_binary() is None:
        pytest.skip('requires an isolated Harness executable')
    identity = make_identity('session:c4-fact-wire')
    scripted = write_script(tmp_path, [])
    with isolated(tmp_path), HarnessClient.open_stdio(
            str(tmp_path / 'store'), env=child_env(tmp_path), script=str(scripted), approval='allow',
            extra_args=['--workspace-id', 'workspace:c4']) as client:
        client.attach(identity)
        wire = identity.to_wire(instance_id=client.instance_id, instance_epoch=client.instance_epoch)
        previous = 0
        for mode in ('forget', 'purge'):
            entry = client.call('memory.mutate', {'operation': 'add', 'mutationId': f'mutation:add-{mode}',
                                'draft': {'scope': 'workspace', 'scopeId': 'workspace:c4', 'kind': 'fact',
                                          'origin': 'explicit_user', 'text': f'unshared fact {mode}'}})['entry']
            result = client.call('memory.mutate', {'operation': mode, 'mutationId': f'mutation:apply-{mode}',
                                                     'entryId': entry['id']})
            assert result['outcome'] == 'applied'
            delivered = drain_until(client, lambda event: getattr(event, 'kind', '') == 'history_invalidated')
            notice = delivered[-1].params
            assert notice.get('factScope') == {'kind': 'workspace', 'id': 'workspace:c4'}
            authority = client.call('history.memorySources', {'identity': wire, 'maxSources': 1})['authority']
            assert authority['forgetRevision'] > previous
            assert notice.get('factRevision') == authority['forgetRevision']
            assert 'unshared fact' not in str(notice)
            previous = notice['factRevision']
