import os
from uuid import uuid4

import pytest

from pet.harness_client import HarnessClient, HarnessSupervisor, Submission
from pet.harness_client.errors import HarnessRpcError
from pet.harness_client.projection import ApprovalRequest
from pet.harness_client.transport import NamedPipeTransport
from tests.test_harness_client_support import drain_until, harness_binary, isolated, make_identity, write_script


@pytest.mark.parametrize('mode', ['clear', 'delete'])
@pytest.mark.parametrize('recall_first', [False, True])
def test_invalidation_and_recall_obey_the_committed_rpc_order(tmp_path, mode, recall_first):
    binary = harness_binary()
    if os.name != 'nt' or binary is None:
        pytest.skip('requires Windows named pipe and isolated Harness')
    profile = 'profile:c4-order-' + uuid4().hex
    identity = make_identity('session:order', profile=profile)
    script = write_script(tmp_path, [
        {'text': 'ack', 'finishReason': 'stop'}, {'text': 'ack', 'finishReason': 'stop'},
        {'toolCalls': [{'name': 'fs.write', 'arguments': {'path': 'fresh.txt', 'content': 'fresh'}}],
         'finishReason': 'tool_use'}, {'text': 'fresh answer', 'finishReason': 'stop'},
    ])
    with isolated(tmp_path):
        host = HarnessSupervisor(tmp_path / 'state', binary=binary, keep_alive=False)
        try:
            workspace = tmp_path / 'workspace'
            workspace.mkdir()
            first = host.acquire(profile, root=tmp_path / 'store', script=str(script), workspace=workspace,
                                 approval='ask', transport='pipe').client
            first.attach(identity)
            high = 0
            for index in range(2):
                first.submit(Submission(identity, f'submission:order-{index}', {'text': f'prior {index}'}))
                rows = drain_until(first, lambda row: getattr(row, 'category', '') == 'turn_terminal'
                                   and row.envelope['sequence'] > high)
                high = rows[-1].envelope['sequence']
            anchor = [row for row in first.fetch_range(identity, 1, high) if row.category == 'user_intent'][-1]
            terminal = first.projection(identity).terminal_payload
            other = HarnessClient(NamedPipeTransport(profile, store_root=tmp_path / 'store', connect_timeout=10), profile_id=profile)
            other.start()
            try:
                def recall():
                    return first.recall(identity, turn_id=anchor.identity.turn_id,
                                        anchor_event_id=anchor.envelope['eventId'])

                def initial_notice():
                    return drain_until(first, lambda row: getattr(row, 'kind', '') == 'history_invalidated')[-1]

                def invalidate(target):
                    wire = target.to_wire(instance_id=other.instance_id, instance_epoch=other.instance_epoch)
                    return other.call('history.invalidate', {'identity': wire, 'mode': mode})

                if recall_first:
                    result = recall()
                    assert result.status == 'forked'
                    initial_notice()
                    successor = make_identity(identity.session_id, branch=result.branch_id, profile=profile)
                    first.attach(successor)
                    receipt = first.submit(Submission(successor, 'submission:fresh', {'text': 'fresh suffix'}))
                    approval = drain_until(first, lambda row: isinstance(row, ApprovalRequest))[-1]
                    successor_projection = first.projection(successor)
                    before_repeat = successor_projection.pending_approvals()
                    assert approval in before_repeat
                    saved_receipt = successor_projection.receipts['submission:fresh']
                    assert recall().branch_id == result.branch_id
                    first.call('ping', {'nonce': 'after repeat recall'})
                    assert successor_projection.pending_approvals() == before_repeat
                    first.respond_approval(approval, 'allow')
                    first.wait_for_terminal(successor, timeout=20)
                    settled = successor_projection.snapshot()
                    assert 'fresh answer' in successor_projection.display_text()
                    assert recall().branch_id == result.branch_id
                    first.call('ping', {'nonce': 'after settled repeat recall'})
                    assert successor_projection.snapshot() == settled
                    assert 'fresh answer' in successor_projection.display_text()
                    with pytest.raises(HarnessRpcError):
                        other.submit(Submission(identity, 'submission:stale', {'text': 'must not run'}))
                    assert receipt is not None
                    assert successor_projection.receipts['submission:fresh'] == saved_receipt
                    assert not first.projection(identity).recent_events(40)
                    assert any(row.category == 'user_intent' for row in successor_projection.recent_events(40))
                    assert invalidate(successor)['invalidated']
                    assert not other.fetch_range(successor, 1, high)
                else:
                    first.submit(Submission(identity, 'submission:wins-before-recall', {'text': 'new active claim'}))
                    approval = drain_until(first, lambda row: isinstance(row, ApprovalRequest))[-1]
                    refused = other.recall(identity, turn_id=anchor.identity.turn_id,
                                           anchor_event_id=anchor.envelope['eventId'])
                    assert refused.status == 'not_quiescent' and refused.branch_id == ''
                    assert refused.refusal['reason'] == 'new_claim'
                    assert approval in first.projection(identity).pending_approvals()
                    with pytest.raises(HarnessRpcError):
                        invalidate(identity)
                    first.respond_approval(approval, 'allow')
                    drain_until(first, lambda row: getattr(row, 'category', '') == 'turn_terminal'
                                and row.envelope['sequence'] > high)
                    terminal = first.projection(identity).terminal_payload
                    assert invalidate(identity)['invalidated']
                with pytest.raises(HarnessRpcError):
                    recall()
                assert not other.fetch_range(identity, 1, high)
                assert first.projection(identity).terminal_payload == terminal
            finally:
                other.close()
        finally:
            host.close()
