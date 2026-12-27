from threading import Event

from pet.harness_client import HarnessClient, Submission
from tests.test_harness_client_support import harness_binary, isolated, make_identity, write_script


def test_wire_coordinates_restore_without_a_notice_and_bind_ack(tmp_path):
    identity = make_identity('session:c4-coordinate')
    root = str(tmp_path / 'store')
    script = str(write_script(tmp_path, [{'text': 'old answer', 'finishReason': 'stop'}]))
    with isolated(tmp_path):
        with HarnessClient.open_stdio(root, binary=str(harness_binary()), script=script) as writer:
            writer.attach(identity)
            writer.submit(Submission(identity, 'submission:c4-coordinate', {'text': 'old intent'}))
            writer.wait_for_terminal(identity, timeout=30)
            observed = Event()
            writer.subscribe(lambda notice: observed.set() if getattr(notice, 'kind', '') == 'history_invalidated' else None)
            wire = identity.to_wire(instance_id=writer.instance_id, instance_epoch=writer.instance_epoch)
            ack = writer.call('history.invalidate', {'identity': wire, 'mode': 'clear'})
            assert ack['invalidated'] is True
            assert 'visibleThroughSequence' in ack and 'historyVersion' in ack, 'engine did not provide an authority coordinate in ACK'
            assert observed.wait(10)
            assert writer.projection(identity).history_floor == ack['visibleThroughSequence']
        with HarnessClient.open_stdio(root, binary=str(harness_binary()), script=script) as missed_notice:
            missed_notice.attach(identity)
            assert missed_notice.projection(identity).history_floor == ack['visibleThroughSequence']
            assert not missed_notice.projection(identity).recent_events(100)
            before = ack['historyVersion']
        with HarnessClient.open_stdio(root, binary=str(harness_binary()), script=script) as unbound:
            wire = identity.to_wire(instance_id=unbound.instance_id, instance_epoch=unbound.instance_epoch)
            ack = unbound.call('history.invalidate', {'identity': wire, 'mode': 'delete'})
            assert ack['historyVersion'] > before
            assert unbound.projection(identity).history_revision == (ack['historyVersion'], ack['visibleThroughSequence'])


def test_snapshot_rejects_partial_coordinate_instead_of_guessing():
    import pytest

    from pet.harness_client.client import _history_coordinate
    from pet.harness_client.errors import HarnessProtocolError

    for malformed in ({'historyVersion': 1}, {'visibleThroughSequence': 4},
                      {'historyVersion': True, 'visibleThroughSequence': 4}):
        with pytest.raises(HarnessProtocolError, match='authority coordinate'):
            _history_coordinate(malformed)


def test_newer_mutation_at_same_sequence_is_not_a_duplicate():
    from pet.harness_client.projection import SessionProjection

    projection = SessionProjection(make_identity('session:c4-coordinate'))
    assert projection.apply_history_boundary(5, version=10)
    assert projection.apply_history_boundary(5, version=11)
    assert not projection.apply_history_boundary(9, version=10)
    assert not projection.apply_history_boundary(5, version=11)
    assert projection.history_revision == (11, 5)


def test_fact_notice_deduplicates_by_committed_revision_without_moving_transcript(tmp_path):
    identity = make_identity('session:c4-fact-coordinate')
    with isolated(tmp_path), HarnessClient.open_stdio(str(tmp_path / 'store'), binary=str(harness_binary()),
            script=str(write_script(tmp_path, [])), extra_args=['--workspace-id', 'workspace:c4']) as client:
        attached = client.attach(identity)
        params = {'version': 1, 'mode': 'forget', 'identity': identity.to_wire(
                  instance_id=client.instance_id, instance_epoch=client.instance_epoch),
                  'subscriptionId': attached.subscription_id, 'throughSequence': 0,
                  'factScope': {'kind': 'session', 'id': identity.session_id}}
        projection = client.projection(identity)
        old = projection.history_revision
        assert client._apply_history_boundary(dict(params, factRevision=2))
        assert not client._apply_history_boundary(dict(params, factRevision=2))
        assert not client._apply_history_boundary(dict(params, factRevision=1))
        assert client._apply_history_boundary(dict(params, factRevision=3))
        assert projection.history_revision == old


def test_unversioned_fact_notice_requests_only_fact_reread(tmp_path):
    identity = make_identity('session:c4-malformed-fact')
    with isolated(tmp_path), HarnessClient.open_stdio(str(tmp_path / 'store'), binary=str(harness_binary()),
            script=str(write_script(tmp_path, []))) as client:
        attached = client.attach(identity)
        observed = []
        client.subscribe(observed.append)
        wire = identity.to_wire(instance_id=client.instance_id, instance_epoch=client.instance_epoch)
        params = dict(kind='history_invalidated', version=1, mode='forget', throughSequence=0,
                      identity=wire, subscriptionId=attached.subscription_id)
        revision = client.projection(identity).history_revision
        client._dispatch(dict(method='server.notice', params=dict(params, subscriptionId='subscription:foreign')))
        client._dispatch(dict(method='server.notice', params=dict(params, identity=dict(wire, instanceEpoch=-1))))
        assert not observed
        client._dispatch(dict(method='server.notice', params=params))
        assert [item.kind for item in observed if hasattr(item, 'params')] == ['fact_authority_unknown']
        assert client.projection(identity).history_revision == revision
        assert client.failure is None
