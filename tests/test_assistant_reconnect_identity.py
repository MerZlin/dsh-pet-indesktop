"""Real scripted Harness + Qt reconnect scope."""
import pytest

from tests import test_assistant_harness_sessions as ui
from pet.harness_client.client import HarnessClient


@pytest.fixture
def disconnected_turn(tmp_path, monkeypatch):
    calls = []
    request = HarnessClient._request

    def record(self, method, params, *args, **kwargs):
        calls.append((method, params))
        return request(self, method, params, *args, **kwargs)

    monkeypatch.setattr(HarnessClient, '_request', record)
    with ui.isolated(tmp_path):
        workspace = tmp_path / 'workspace'
        workspace.mkdir(exist_ok=True)
        config = ui._config(tmp_path / 'config', workspace=workspace,
                            script=ui._write_question_script(tmp_path), assistant_harness_approval='ask')
        panel = ui.asst_panel.AssistantPanel(config, service=ui._FakeService())
        panel.show()
        try:
            lane, question = ui._send_to_question(panel)
            turn = lane.turn
            turn.close()
            turn.join(5)
            ui.app.processEvents()
            lane.on_fault(ConnectionError('consumer disconnected'))
            assert lane.can_reconnect() and not panel._busy
            yield lane, turn, question, calls, config, tmp_path
        finally:
            ui._release(panel)


def test_reconnect_after_other_turn(disconnected_turn):
    lane, turn, question, calls, config, root = disconnected_turn
    assert turn.client.respond_question(question, 'Continue').resolved
    assert ui._pump(lambda: turn.view().terminal_state, 15)
    turn.client.close()
    ui.write_script(root, [{'text': 'T2-result', 'finishReason': 'stop'}])
    other = ui.session_mod.HarnessAssistant(config)
    try:
        second = other.submit_turn('second', session_id=turn.identity.session_id)
        second.submit()
        assert second.identity == turn.identity and second.harness_turn_id != turn.harness_turn_id
        result = second.wait(15)
        assert result.terminal_state and result.turn_id == second.harness_turn_id
    finally:
        other.close()
    calls.clear()
    assert not lane.reconnect()
    assert any('attach' in method for method, _ in calls)
    assert lane.can_reconnect() and not lane.panel._busy
    assert getattr(lane.last_view, 'turn_id', '') != second.harness_turn_id
    assert lane.turn.identity == turn.identity and lane.turn.harness_turn_id == turn.harness_turn_id
    assert not any('submit' in method for method, _ in calls)


def test_reconnect_running_cancel(disconnected_turn):
    lane, turn, _, calls, *_ = disconnected_turn
    calls.clear()
    assert lane.reconnect()
    ui.app.processEvents()
    assert lane.panel._busy and lane.panel.stop_button.isVisible()
    assert lane.turn.identity == turn.identity and lane.turn.harness_turn_id == turn.harness_turn_id
    lane.panel.stop_button.click()
    assert ui._pump(lambda: any(m == 'turn.cancel' for m, _ in calls), 10)
    assert [p['identity']['turnId'] for m, p in calls if m == 'turn.cancel'] == [turn.harness_turn_id]
    assert not any('submit' in method for method, _ in calls)
