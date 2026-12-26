import json

import pytest


def _read_branch_hint(path):
    from pet.assistant.message_recall import _read_branches

    class Config:
        pass

    import pet.assistant.message_recall as recall
    recall._branches_path = lambda _config: __import__('pathlib').Path(path)
    return recall._read_branches(Config()).get('session:c4-authority', {}).get('branchId')

from pet.assistant import harness_session, message_recall
from pet.harness_client import HarnessClient, Submission
from pet.harness_client.errors import HarnessRpcError
from tests.test_harness_client_support import child_env, drain_until, harness_binary, isolated, make_identity, write_script


def test_committed_recall_refuses_ordinary_reads_and_submits_on_the_old_head(tmp_path, monkeypatch):
    if harness_binary() is None:
        pytest.skip('requires a built pet-harness')
    identity = make_identity('session:c4-authority')
    script = write_script(tmp_path, [{'text': 'ack', 'finishReason': 'stop'}] * 3)
    with isolated(tmp_path), HarnessClient.open_stdio(
            str(tmp_path / 'store'), env=child_env(tmp_path), script=str(script), approval='allow',
            extra_args=['--workspace-id', 'workspace:c4']) as client:
        client.attach(identity)
        high = 0
        for index, text in enumerate(('preserved prefix', 'RETIRED_HEAD_BODY')):
            client.submit(Submission(identity, f'submission:authority-{index}', {'text': text}))
            events = drain_until(client, lambda item: getattr(item, 'category', '') == 'turn_terminal'
                                 and item.envelope['sequence'] > high)
            high = events[-1].envelope['sequence']
        anchor = [row for row in client.fetch_range(identity, 1, high) if row.category == 'user_intent'][-1]
        recall = client.recall(identity, anchor_event_id=anchor.envelope['eventId'], turn_id=anchor.identity.turn_id)
        assert recall.status == 'forked'
        assert not client.fetch_range(identity, 1, high)
        assert message_recall.resolve_harness_branch(client, identity) == recall.branch_id

        class ProductIdentity:
            profile_id = identity.profile_id
            backend_id = identity.backend_id
            _client = client
            _history_identity = harness_session.HarnessAssistant._history_identity

        branch_cache = tmp_path / 'recall-branches.json'
        monkeypatch.setattr(message_recall, '_branches_path', lambda config: branch_cache)
        monkeypatch.setitem(message_recall._MEMORY_BRANCHES, identity.session_id, identity.branch_id)
        assistant = ProductIdentity()
        assert harness_session.HarnessAssistant.identity(assistant, identity.session_id).branch_id == recall.branch_id
        branch_cache.write_text('{broken', encoding='utf-8')
        assert harness_session.HarnessAssistant.identity(assistant, identity.session_id).branch_id == recall.branch_id
        from concurrent.futures import ProcessPoolExecutor

        root = tmp_path / 'process-branch-table.json'
        root.write_text(json.dumps({identity.session_id: {'branchId': recall.branch_id}}), encoding='utf-8')
        with ProcessPoolExecutor(max_workers=2) as processes:
            answers = list(processes.map(_read_branch_hint, [str(root)] * 2))
        assert answers == [recall.branch_id, recall.branch_id]
        successor = make_identity(identity.session_id, branch=recall.branch_id)
        client.attach(successor)
        client.submit(Submission(successor, 'submission:active-head', {'text': 'continue on new head'}))
        client.wait_for_terminal(successor, timeout=20)
        with pytest.raises(HarnessRpcError):
            client.submit(Submission(identity, 'submission:stale-head', {'text': 'not accepted'}))
