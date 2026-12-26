import time

import pytest

from pet.assistant import harness_digest, harness_lane, harness_session, panel as panel_mod
from pet.config import Config
from pet.harness_client.history import content_ref_digest
from tests.test_assistant_harness_wiring import app
from tests.test_assistant_panel import _FakeService, _pump_deferred
from tests.test_harness_client_support import harness_binary, isolated, write_script


@pytest.mark.parametrize('raw', ['  空白\n换行\t ', '【本轮请求】\n正文', ' 𐐀🚀 café '])
def test_panel_sends_original_composer_snapshot(tmp_path, raw, monkeypatch):
    if harness_binary() is None:
        pytest.skip('requires a built pet-harness')
    with isolated(tmp_path):
        workspace = tmp_path / 'workspace'
        workspace.mkdir()
        config = Config(base=tmp_path / 'config-root')
        config.set('assistant_harness_engine', harness_session.ENGINE_STDIO)
        config.set('assistant_harness_script', str(write_script(
            tmp_path, [{'text': 'ack', 'finishReason': 'stop'}] * 2)))
        config.set('assistant_harness_approval', 'allow')
        config.set('assistant_harness_root', str(tmp_path / 'store'))
        config.set('chat_agent_write_root', str(workspace))
        assert config.save()
        panel = panel_mod.AssistantPanel(config, service=_FakeService())
        try:
            lane = harness_lane.lane_for(panel)
            panel.set_input_text(raw)
            assert panel.input_text() == raw
            panel.send_message()
            deadline = time.monotonic() + 40
            while lane.last_view is None or not lane.last_view.is_terminal:
                assert time.monotonic() < deadline, panel.state_text()
                app.processEvents()
            client = lane._assistant.client()
            identity = lane._assistant.identity(panel._current_session_id())
            events = client.projection(identity).events
            intent = next(event for event in events if event.category == 'user_intent')
            assert 'userTextRef' in intent.payload
            digest = content_ref_digest({'contentRef': intent.payload['userTextRef']})
            assert client.read_blob_bytes(digest) == raw.encode('utf-8')
            assert len(client.usage(identity).requests) == 1
            assert harness_digest.read_original(client, identity, intent.envelope['eventId']) == raw
            before = {event.envelope['eventId'] for event in events}
            seen = []
            from pet.assistant import harness_context

            payload_for = harness_context.payload_for

            def record_outgoing(context, **kwargs):
                payload = payload_for(context, **kwargs)
                seen.append(payload)
                return payload

            monkeypatch.setattr(harness_context, 'payload_for', record_outgoing)
            panel.set_input_text('follow-up')
            panel.send_message()
            deadline = time.monotonic() + 40
            while lane.last_view is None or not lane.last_view.is_terminal or panel._busy:
                assert time.monotonic() < deadline, panel.state_text()
                app.processEvents()
            later = [event for event in client.projection(identity).events
                     if event.envelope['eventId'] not in before]
            second = next(event for event in later if event.category == 'user_intent')
            assert len(client.usage(identity, turn_id=second.identity.turn_id).requests) == 1
            outgoing, = seen
            assert '【近期纪要：日／周／月】' in outgoing['context']['history']
            assert intent.envelope['eventId'] in outgoing['context']['history']
            assert '【近期纪要：日／周／月】' in outgoing['text']
            assert lane.last_view.body == 'ack'
            assert '跨回合纪要' in panel.clear_current_conversation()
            assert not harness_digest.render(client, identity)
        finally:
            harness_lane.close_lane(panel)
            panel.deleteLater()
            _pump_deferred()
