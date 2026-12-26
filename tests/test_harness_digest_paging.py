from pet.harness_client import Submission
from tests.test_harness_digest_delivery import _open, _send, _wait, live  # noqa: F401
from tests.test_harness_client_support import drain_until


def test_memory_source_pages_use_sequence_and_authoritative_invalidation(live):  # noqa: F811
    config, _ = live
    with _open(config) as (panel, lane):
        _send(panel, 'first earlier week source')
        _wait(lane, 1)
        _send(panel, 'second newer source')
        client, identity, events = _wait(lane, 2)
        wire = identity.to_wire(instance_id=client.instance_id, instance_epoch=client.instance_epoch)
        first = client.call('history.memorySources', {'identity': wire, 'maxSources': 1})
        assert len(first['sources']) == 1
        assert first['sources'][0]['sequence'] == events[-1].envelope['sequence']
        cursor = first['nextBeforeSequence']
        previous = client.call('history.memorySources', {'identity': wire, 'maxSources': 1,
                                                      'beforeSequence': cursor})
        assert [item['eventId'] for item in previous['sources']] == [events[0].envelope['eventId']]
        assert previous['authority'] == first['authority']
        assert client.call('history.invalidate', {'identity': wire, 'mode': 'clear'})['invalidated']
        cleared = client.call('history.memorySources', {'identity': wire, 'maxSources': 1})
        assert cleared['sources'] == [] and cleared['authority'] != first['authority']
        high = client.list_all_sessions()[0].last_published_sequence
        client.submit(Submission(identity, 'submission:c4-legacy-after-clear', {'text': 'not eligible'}))
        drain_until(client, lambda event: getattr(event, 'category', '') == 'turn_terminal'
                    and event.envelope['sequence'] > high)
        assert client.call('history.memorySources', {'identity': wire, 'maxSources': 1})['sources'] == []
