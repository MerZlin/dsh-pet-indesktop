from threading import Event

import pytest

from tests import test_assistant_harness_sessions as sessions
from pet.chat.question_card import QuestionCard
from pet.harness_client import QuestionRequest

pytestmark = sessions.pytestmark


@pytest.fixture
def panel(tmp_path):
    with sessions.isolated(tmp_path):
        workspace = tmp_path / 'workspace'
        workspace.mkdir()
        config = sessions._config(tmp_path / 'config', workspace=workspace,
                                  script=sessions._write_question_script(tmp_path),
                                  assistant_harness_approval='ask')
        widget = sessions.asst_panel.AssistantPanel(config, service=sessions._FakeService())
        try:
            yield widget
        finally:
            sessions._release(widget)


def test_question_before_gui_watch(panel, monkeypatch):
    lane = sessions.lane_mod.lane_for(panel)
    client = lane.assistant().client()
    published = Event()
    publish = client._publish
    submit = client.submit

    def observe(item):
        publish(item)
        if isinstance(item, QuestionRequest):
            published.set()

    def wait_after_ack(*args, **kwargs):
        receipt = submit(*args, **kwargs)
        assert published.wait(30)
        return receipt

    monkeypatch.setattr(client, '_publish', observe)
    monkeypatch.setattr(client, 'submit', wait_after_ack)
    lane, request = sessions._send_to_question(panel)
    assert published.is_set()
    assert sessions._pump(lambda: lane.pending_question() is not None, 3)
    card = lane.pending_question()
    assert panel.decision_dock.holder('harness-question').findChildren(QuestionCard) == [card]
    assert card.question_id == request.question_id
    card._skip.click()
    assert sessions._pump(lambda: lane.turn is None, 15)


def test_late_question_after_terminal(panel):
    from dataclasses import replace

    lane, request = sessions._send_to_question(panel)
    client = lane.turn.client
    assert client.respond_question(request, 'Continue').resolved
    assert sessions._pump(lambda: lane.turn is None, 15)
    late = replace(request, raw={**request.raw, 'questionId': 'question:late'})
    client._publish(late)
    sessions.app.processEvents()
    assert lane.pending_question() is None


def test_reconnect_reinstalls_watch_before_attach(panel, monkeypatch):
    from pet.harness_client.client import question_from_notification

    lane, request = sessions._send_to_question(panel)
    turn = lane.turn
    turn.close()
    turn.join(5)
    sessions.app.processEvents()
    lane.on_fault(ConnectionError('consumer disconnected'))
    lane.unwatch_questions()
    lane._drop_question_cards()
    client = turn.client
    attach = client.attach

    def replay(*args, **kwargs):
        result = attach(*args, **kwargs)
        old = question_from_notification({**request.raw, 'questionId': 'question:old',
                                          'identity': {**request.identity, 'turnId': 'turn:old'}})
        assert old is not None
        client._publish(old)
        client._publish(request)
        return result

    monkeypatch.setattr(client, 'attach', replay)
    assert lane.reconnect()
    assert sessions._pump(lambda: lane.pending_question() is not None, 3)
    assert list(lane._question_cards) == [request.question_id]
    lane.pending_question()._skip.click()
    assert sessions._pump(lambda: lane.turn is None, 15)


def test_new_connection_rejects_previous_turn(panel):
    lane, first = sessions._send_to_question(panel)
    original = lane.turn.client
    assert sessions._pump(lambda: lane.pending_question() is not None, 3)
    lane.pending_question()._skip.click()
    assert sessions._pump(lambda: lane.turn is None, 15)
    original.close()
    requests = []
    unsubscribe = lane.assistant().client().subscribe(
        lambda item: requests.append(item) if isinstance(item, QuestionRequest) else None)
    try:
        lane._drop_question_cards()
        lane.turn = lane.assistant().submit_turn('second', session_id=first.route_identity.session_id)
        lane.watch_questions(lane.turn.client)
        lane.turn.submit()
        assert sessions._pump(lambda: bool(requests), 10), panel.state_text()
        second = requests[0]
    finally:
        unsubscribe()
    assert lane.turn.client is not original
    assert first.route_identity.key == second.route_identity.key
    assert first.route_identity.turn_id != second.route_identity.turn_id
    lane.turn.client._publish(first)
    assert sessions._pump(lambda: lane.pending_question() is not None, 3)
    sessions.app.processEvents()
    assert list(lane._question_cards) == [second.question_id]
    lane.pending_question()._skip.click()
    assert lane.turn.wait(15).terminal_state
