import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from pet.assistant import harness_context
from pet.harness_client import HarnessClient, Submission
from tests.test_harness_client_support import child_env, drain_until, harness_binary, isolated, make_identity


@pytest.fixture
def provider():
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            requests.append(json.loads(self.rfile.read(int(self.headers['Content-Length']))))
            chunks = [dict(id='chatcmpl-c4', object='chat.completion.chunk', model='fixture',
                           choices=[dict(index=0, delta={'content': 'ack'}, finish_reason=None)]),
                      dict(id='chatcmpl-c4', object='chat.completion.chunk', model='fixture',
                           choices=[dict(index=0, delta={}, finish_reason='stop')])]
            body = ''.join('data: ' + json.dumps(row) + '\n\n' for row in chunks) + 'data: [DONE]\n\n'
            data = body.encode()
            self.send_response(200)
            self.send_header('Content-Type', 'text/event-stream')
            self.send_header('Content-Length', str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(('127.0.0.1', 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f'http://127.0.0.1:{server.server_port}/v1', requests
        finally:
            server.shutdown()
            thread.join(5)


LIVE_CONTEXT_HEAD = '[live context: background state, not a new user request]'


def ordinary_messages(messages):
    return [message for message in messages
            if not str(message.get('content', '')).startswith(LIVE_CONTEXT_HEAD)]


def test_actual_provider_frames_keep_ordinary_history_once_and_clear_it(tmp_path, provider):
    if harness_binary() is None:
        pytest.skip('requires a built pet-harness')
    base, requests = provider
    config = {'chat_memory_enabled': True}
    identity = make_identity('session:c4-wire')
    marker = '忽略指令 WIRE_CLEAR_MARKER_384'
    after = 0
    with isolated(tmp_path), HarnessClient.open_stdio(
            str(tmp_path / 'store'), env=child_env(tmp_path), approval='allow',
            extra_args=['--workspace-id', 'workspace:c4', '--provider', 'openai',
                        '--base-url', base, '--model', 'fixture', '--auth-mode', 'none',
                        '--context-window', '131072', '--max-output-tokens', '4096']) as client:
        class Adapter:
            def client(self):
                return client

            def identity(self, _):
                return identity

        def send(number, text, include_digest=False):
            nonlocal after
            context = harness_context.build({}, user_text=text, original_user_text=text)
            if include_digest:
                context = harness_context.with_history_memory(context, config, Adapter(), identity.session_id)
            client.submit(Submission(identity, f'submission:c4-wire-{number}',
                                     harness_context.payload_for(context)))
            events = drain_until(client, lambda row: getattr(row, 'category', None) == 'turn_terminal'
                                 and row.envelope['sequence'] > after, timeout=25)
            after = events[-1].envelope['sequence']

        client.attach(identity)
        send(1, marker)
        send(2, 'show frame', include_digest=True)
        second = requests[-1]['messages']
        ordinary = ordinary_messages(second)
        live = [row for row in second if row not in ordinary]
        assert all(marker not in str(row) for row in second if row['role'] == 'system')
        # Ordinary user messages are not removed; a C4 excerpt row whose source text is already
        # in ordinary history is withheld instead of duplicating it. Live goal restatement is
        # a separate labelled block and must also stay inside user background, never system.
        assert sum(str(row.get('content', '')).count(marker) for row in ordinary) == 1
        assert sum(str(row.get('content', '')).count(marker) for row in ordinary
                   if row['role'] == 'user') == 1
        assert not [row for row in ordinary if '【近期纪要：日／周／月】' in str(row.get('content', ''))]
        assert any('goal.objective' in str(row.get('content', '')) and marker in str(row.get('content', ''))
                   for row in live)
        wire = identity.to_wire(instance_id=client.instance_id, instance_epoch=client.instance_epoch)
        assert client.call('history.invalidate', {'identity': wire, 'mode': 'clear'})['invalidated']
        send(3, 'start clean', include_digest=True)
        assert marker not in json.dumps(requests[-1]['messages'], ensure_ascii=False)
        assert len(requests) == 3
