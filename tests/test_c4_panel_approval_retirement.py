from threading import Event

import pytest

from pet.assistant.panel import AssistantPanel
from pet.harness_client import HarnessClient, Submission
from pet.harness_client.errors import HarnessRpcError
from pet.harness_client.projection import ApprovalRequest, DisplayUpdate, DurableEvent
from pet.harness_client.transport import NamedPipeTransport
from tests.test_assistant_harness_sessions import _config, _pump, _release
from tests.test_harness_client_support import harness_binary, isolated, write_script
import sys


@pytest.mark.skipif(sys.platform != "win32", reason="非 Windows 命名管道传输语义（POSIX 为 stdio）")
def test_clear_after_real_approval_preserves_terminal_and_rejects_retired_frames(tmp_path):
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    target = workspace / 'test.txt'
    script = write_script(tmp_path, [{'toolCalls': [{'name': 'fs.write', 'arguments': {
        'path': target.as_posix(), 'content': 'local test'}}], 'finishReason': 'tool_use'},
        {'text': 'finished after approval', 'finishReason': 'stop'}])
    with isolated(tmp_path):
        config = _config(tmp_path / 'config', workspace=workspace, script=script,
                         assistant_harness_engine='pipe', assistant_harness_approval='ask')
        a, b = AssistantPanel(config), AssistantPanel(config)
        try:
            lane = a._harness_lane
            assistant = lane.assistant()
            first = assistant.client()
            identity = assistant.identity('session:c4-real-approval')
            first.attach(identity)
            with HarnessClient(NamedPipeTransport(first.profile_id, store_root=assistant.root, connect_timeout=15),
                               profile_id=first.profile_id) as writer:
                first.submit(Submission(identity, 'submission:c4-real-approval', {'text': 'file test'}))
                approval = None
                while not isinstance(approval, ApprovalRequest):
                    approval = first.next_event(timeout=20)
                wire = identity.to_wire(instance_id=writer.instance_id, instance_epoch=writer.instance_epoch)
                with pytest.raises(HarnessRpcError):
                    writer.call('history.invalidate', {'identity': wire, 'mode': 'clear'})
                first.respond_approval(approval, 'allow')
                display = terminal = None
                while terminal is None:
                    item = first.next_event(timeout=20)
                    if isinstance(item, DisplayUpdate) and 'finished' in item.text:
                        display = item
                    if isinstance(item, DurableEvent) and item.category == 'turn_terminal':
                        terminal = item
                assert display is not None and target.read_text() == 'local test'
                assert a.select_session(identity.session_id) and b.select_session(identity.session_id)
                client = b._harness_lane._history_pager.client
                applied = Event()
                unsubscribe = client.subscribe(lambda n: applied.set()
                    if getattr(n, 'kind', '') == 'history_invalidated' else None)
                projection = client.projection(identity)
                assert writer.call('history.invalidate', {'identity': wire, 'mode': 'clear'})['invalidated']
                assert applied.wait(10)
                unsubscribe()
                projection.apply_display(display)
                projection.apply_durable(terminal)
                assert not projection.note_approval(approval)
                assert _pump(lambda: not a._bubbles and not b._bubbles, budget=8)
                assert not projection.display_text() and not projection.pending_approvals()
                assert projection.terminal_turn_id == terminal.identity.turn_id
                assert len(first.usage(identity, turn_id=terminal.identity.turn_id).requests) == 2
        finally:
            _release(b)
            _release(a)
