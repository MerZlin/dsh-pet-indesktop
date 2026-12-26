import os
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event
from uuid import uuid4

import pytest

from pet.harness_client import HarnessClient, HarnessSupervisor, Submission
from pet.harness_client.errors import HarnessRpcError
from pet.harness_client.transport import NamedPipeTransport
from tests.test_harness_client_support import drain_until, harness_binary, isolated, make_identity, write_script


@pytest.mark.parametrize('clear_first', [True, False], ids=['clear-then-fork', 'fork-then-clear'])
def test_empty_recall_child_keeps_its_first_submission_after_a_late_notice(tmp_path, clear_first, monkeypatch):
    binary = harness_binary()
    if os.name != 'nt' or not binary:
        pytest.skip('requires genuine Windows named pipe and built Harness')
    profile = 'profile:c4-empty-recall-' + uuid4().hex
    parent = make_identity('session:empty-recall', profile=profile)
    with isolated(tmp_path):
        supervisor = HarnessSupervisor(tmp_path / 'state', binary=binary, keep_alive=False)
        script = write_script(tmp_path, [{'text': 'ack', 'finishReason': 'stop'}] * 4)
        try:
            writer = supervisor.acquire(profile, root=tmp_path / 'store', script=str(script), transport='pipe').client
            writer.attach(parent)

            def wire(identity):
                return identity.to_wire(instance_id=writer.instance_id, instance_epoch=writer.instance_epoch)

            def clear(identity):
                ack = writer.call('history.invalidate', {'identity': wire(identity), 'mode': 'clear'})
                assert ack['invalidated'] is True
                assert 'alreadyEmpty' not in ack
                return ack

            def fetch(identity):
                return writer.call('event.fetch', {'identity': wire(identity), 'fromSequence': 1})

            def submit(identity, label):
                writer.submit(Submission(identity, f'submission:{label}', {'text': label}))
                rows = drain_until(writer, lambda row: getattr(row, 'category', '') == 'turn_terminal'
                                   and row.identity.branch_id == identity.branch_id)
                return rows[-1].envelope['sequence']

            high = submit(parent, 'old')
            prior = clear(parent) if clear_first else None
            high = submit(parent, 'anchor')
            anchor = [row for row in writer.fetch_range(parent, 1, high) if row.category == 'user_intent'][-1]
            result = writer.recall(parent, anchor_event_id=anchor.envelope['eventId'], turn_id=anchor.identity.turn_id)
            assert result.status == 'forked'
            child = make_identity(parent.session_id, branch=result.branch_id, profile=profile)
            with HarnessClient(NamedPipeTransport(profile, store_root=tmp_path / 'store', connect_timeout=15), profile_id=profile) as reader:
                held = []
                received = Event()
                dispatch = reader._dispatch

                def hold_clear(frame):
                    params = frame.get('params') or {}
                    if params.get('kind') == 'history_invalidated' and params.get('mode') == 'clear':
                        held.append(frame)
                        received.set()
                        return
                    dispatch(frame)

                monkeypatch.setattr(reader, '_dispatch', hold_clear)
                reader.attach(child)
                ack = prior if clear_first else clear(child)
                assert ack is not None
                if not clear_first:
                    assert received.wait(10)
                    assert ack['visibleThroughSequence'] == 0
                empty = fetch(child)
                assert empty['events'] == [] and empty['visibleThroughSequence'] == 0
                assert empty['historyVersion'] == ack['historyVersion']
                writer.attach(child)
                submit(child, 'fresh')
                suffix = reader.wait_for_terminal(child, timeout=20)
                assert suffix.terminal_state == 'delivered_unverified'
                if not clear_first:
                    assert len(held) == 1
                    dispatch(held[0])
                projected = reader.projection(child)
                assert projected.history_revision == (ack['historyVersion'], 0)
                event_ids = [row.envelope['eventId'] for row in projected.recent_events(100)
                             if row.category == 'user_intent']
                assert len(event_ids) == 1
                fetched = fetch(child)
                assert len(fetched['events']) > 0 and fetched['visibleThroughSequence'] == 0
                assert fetched['historyVersion'] == ack['historyVersion']
                assert [row.envelope['eventId'] for row in writer.fetch_range(child, 1, fetched['highWatermark'])
                        if row.category == 'user_intent'] == event_ids
                assert fetch(parent)['events'] == []
        finally:
            supervisor.close()


@pytest.mark.parametrize('mode', ['forget', 'purge', 'recall'])
def test_second_client_notices_fact_or_recall_without_erasing_unrelated_session(tmp_path, mode):
    binary = harness_binary()
    if os.name != 'nt' or not binary:
        pytest.skip('requires genuine Windows named pipe and built Harness')
    profile = 'profile:c4-scope-' + uuid4().hex[:8]
    identity = make_identity('session:scoped', profile=profile)
    unrelated = make_identity('session:unrelated', profile=profile)
    with isolated(tmp_path):
        supervisor = HarnessSupervisor(tmp_path / 'state', binary=binary, connect_timeout=20,
                                       request_timeout=25, keep_alive=False)
        script = write_script(tmp_path, [{'text': 'ack', 'finishReason': 'stop'}] * 4)
        try:
            writer = supervisor.acquire(profile, root=tmp_path/'store', script=str(script), transport='pipe').client
            writer.attach(identity)
            for index in range(2):
                writer.submit(Submission(identity, f'submission:prior-{index}', {'text': f'old {index}'}))
                events = drain_until(writer, lambda row: getattr(row, 'category', '') == 'turn_terminal'
                                     and row.envelope['sequence'] > (0 if index == 0 else high))
                high = events[-1].envelope['sequence']
            anchor = [row for row in writer.fetch_range(identity, 1, high)
                      if row.category == 'user_intent'][-1]
            reader = HarnessClient(NamedPipeTransport(profile, store_root=tmp_path / 'store', connect_timeout=15), profile_id=profile)
            reader.start()
            try:
                reader.attach_recent(identity, limit_events=30)
                reader.attach_recent(unrelated, limit_events=30)
                projected = reader.projection(identity)
                notices = []
                notified = Event()
                def notice(item):
                    if getattr(item, 'kind', '') == 'history_invalidated':
                        notices.append(item.params)
                        notified.set()
                unsubscribe = reader.subscribe(notice)
                try:
                    if mode == 'recall':
                        result = writer.recall(identity, anchor_event_id=anchor.envelope['eventId'],
                                               turn_id=anchor.identity.turn_id)
                        assert result.status == 'forked'
                        branch = make_identity(identity.session_id, profile=profile, branch=result.branch_id)
                        wire = branch.to_wire(instance_id=writer.instance_id, instance_epoch=writer.instance_epoch)
                    else:
                        entry = writer.call('memory.mutate', {
                            'operation':'add','mutationId':'mutation:c4-add','draft':{
                                'scope':'session','scopeId':identity.session_id,'kind':'fact',
                                'origin':'explicit_user','text':'会议偏好事实'}})['entry']
                        assert writer.call('memory.mutate', {'operation':mode, 'mutationId':'mutation:c4-rm',
                                                            'entryId':entry['id']})['outcome'] == 'applied'
                    assert notified.wait(5)
                    assert [item['identity']['sessionId'] for item in notices] == [identity.session_id]
                    if mode == 'recall':
                        assert not any(row.category == 'user_intent' for row in projected.recent_events(30))
                        assert writer.call('history.invalidate', {'identity':wire, 'mode':'clear'})['invalidated']
                        assert not writer.fetch_range(identity, 1, high)
                        with pytest.raises(HarnessRpcError):
                            writer.recall(identity, anchor_event_id=anchor.envelope['eventId'],
                                          turn_id=anchor.identity.turn_id)
                        race = Barrier(2)

                        def delete(client, target):
                            race.wait(timeout=10)
                            scoped = target.to_wire(instance_id=client.instance_id,
                                                    instance_epoch=client.instance_epoch)
                            return client.call('history.invalidate', {'identity': scoped, 'mode': 'delete'})

                        with ThreadPoolExecutor(max_workers=2) as pool:
                            old_delete = pool.submit(delete, writer, identity)
                            new_delete = pool.submit(delete, reader, branch)
                            assert old_delete.result(timeout=30)['invalidated']
                            assert new_delete.result(timeout=30)['invalidated']
                        for target in (identity, branch):
                            with pytest.raises(HarnessRpcError):
                                reader.submit(Submission(target, 'submission:after-delete', {'text': 'never'}))
                    else:
                        assert any(row.category == 'user_intent' for row in projected.recent_events(30))
                finally:
                    unsubscribe()
            finally:
                reader.close()
        finally:
            supervisor.close()
