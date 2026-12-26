import json
from dataclasses import replace
from types import SimpleNamespace

import pytest

from pet.assistant.harness_session import Submission
from pet.assistant.harness_sessions import TranscriptPage
from pet.harness_client import HarnessClient
from pet.harness_client.errors import HarnessRpcError
from pet.harness_client.projection import EventIdentity
from tests.test_assistant_fail_closed_dispatch import _harness_panel, _plan_lane, _release


@pytest.fixture
def case(tmp_path):
    panel, _, _ = _harness_panel(tmp_path)
    lane, assistant = _plan_lane(panel, tmp_path)
    assistant.refuse_next = False
    original = assistant.submit_turn
    writes = []
    client = HarnessClient(SimpleNamespace(write=writes.append), request_timeout=0)
    client.hello = SimpleNamespace(instance_id='instance:test', instance_epoch=1)

    def first(text, **kwargs):
        turn = original(text, **kwargs)
        assistant.submit_turn = original
        turn.submission = Submission(assistant.identity(kwargs['session_id']), 'submission:test', {'text': text})
        turn.submit = lambda: client.submit(turn.submission)
        return turn

    assistant.submit_turn = first
    try:
        yield lane, assistant, client, writes
    finally:
        _release(panel)


@pytest.mark.parametrize('fault', ['closed', 'rejected'])
def test_definite_failure_can_send_again(case, fault):
    lane, assistant, client, writes = case
    if fault == 'closed':
        client._closed.set()
    else:
        def reject(frame):
            raise HarnessRpcError(-32000, 'denied', 'refused')
        client.transport.write = reject
    assert not lane.send_text('first')
    assert len(assistant.turns) == 1 and not writes
    assert lane.send_text('next')


def test_lost_ack_only_matching_durable_intent_unlocks(case):
    lane, assistant, client, writes = case
    assert not lane.send_text('first')
    assert len(writes) == 1
    submission = assistant.turns[0].submission
    scope = submission.identity
    event = SimpleNamespace(category='user_intent', payload={'submissionId': 'other'},
                            identity=EventIdentity(scope.profile_id, scope.backend_id, scope.session_id,
                                                   scope.branch_id, client.instance_id, 1, 'turn:test'))
    page = TranscriptPage((event,), (), None, 1, assistant.client(), scope)
    lane.accept_history_page(page)
    assert not lane.send_text('blocked')
    event.payload['submissionId'] = json.loads(writes[0])['params']['submission']['submissionId']
    original = event.identity
    event.identity = replace(original, branch_id='branch:other')
    lane.accept_history_page(page)
    assert not lane.send_text('still blocked')
    event.identity = original
    lane.accept_history_page(page)
    assert lane.send_text('next')
    assert len(writes) == 1 and len(assistant.turns) == 2


def test_unrelated_session_can_send(case):
    lane, assistant, client, writes = case
    assert not lane.send_text('first') and len(writes) == 1
    lane.session_id = 'another'
    assert lane.send_text('next')


def test_budget_timeout_is_uncertain(case):
    lane, assistant, client, writes = case
    assert not lane._dispatch(SimpleNamespace(structured={'userText': 'continue'}), 'continue',
                              budget_top_up={'requests': 1}, context_origin=lane._context_token())
    assert len(writes) == 1
    assert getattr(lane.panel, '_harness_submit_uncertain', False)
