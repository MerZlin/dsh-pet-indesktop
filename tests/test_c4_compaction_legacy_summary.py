"""A forced mechanical cut summarises what the turn said, not the application's old C4 copy.

The positive gate the earlier version of this file never reached: a real HTTP endpoint, a
session whose history carries a `[c4-excerpts-v1]` block **the product itself rendered**, and
a real overflow recovery. One endpoint, one window (60 000 / 2 000 declared by the model):

* **the seed turn** — the user's own words, long enough that the product offers them as an
  excerpt source;
* **B** — the request whose history carries the product's render of that turn. The block gets
  there through `harness_context.with_history_memory`, which renders the digest and re-derives
  the final text *and* its `applicationSource` from the same assembly: a block pasted into
  `context.history` after assembly is undeclared, and an undeclared excerpt is exactly what
  the product refuses to send;
* **three ordinary follow-ups**, then **C** — the request the endpoint refuses once.

The follow-ups are what put B's turn inside the cut: the product folds at a turn boundary and
keeps the recent turns verbatim (`ContextBudget::keep_recent_turns`), so the oldest turns are
the ones a cut summarises — with B as the second turn, seed and B are folded together.

Two controls, one endpoint: **no injection** — six ordinary frames, no cut at all; **one 400
`context_length_exceeded` on the first ordinary C** — a summary request, then the retried C:
exactly one durable cut, and every later frame carries the task and the attachment suffix and
none of the old copy.

The summary request is recognised by its own opening (`Frozen range of the conversation,
as recorded, quoted: sequences a..=b`), and the range it states is compared with the cut
the audit log actually recorded — never with a hard-coded index, and never with
`calls[-1]` standing in for "the summary".

The copy and the user's own words are different things, and the assertions say which is
which. The marker text sits in the seed turn's own request, so a mechanical summary that
quotes the task may legitimately keep it; what must not travel is the
`[c4-excerpts-v1]`/`【近期纪要：日／周／月】` application block.
"""
import contextlib
import json
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest

from pet.assistant import harness_context, harness_digest
from pet.harness_client import HarnessClient, Submission
from tests.test_harness_client_support import child_env, drain_until, harness_binary, isolated, make_identity
from tests.test_harness_digest_wire_history import provider as wire_provider  # noqa: F401

B_TASK = 'B_TASK_TOKEN'
ATTACHMENT_WORDS = 'user provided attachment words'
SKILL_WORDS = 'skill context words'
MARKER = 'APP_C4_ONLY_MUST_DISAPPEAR'
SEED = MARKER + ' seed request words ' + 'long original ' * 12
C_SENTINEL = 'C_SENTINEL ordinary request'
FOLLOW_UPS = ('ordinary follow-up one', 'ordinary follow-up two', 'ordinary follow-up three')
EXCERPT_HEAD = '【近期纪要：日／周／月】'
APPLICATION_TAG = '[c4-excerpts-v1]'
FROZEN_RANGE = 'Frozen range of the conversation, as recorded, quoted:'
FROZEN_SEQUENCES = re.compile(r'quoted: sequences (\d+)\.\.=(\d+)')
SUMMARY_MESSAGE_HEAD = '[earlier context, summarised]'
REFUSED = 'not a valid summary'
CONFIG = {'chat_memory_enabled': True}

#: The two suffixes the product attaches to a request, in the product's own order and words.
FILES_TEXT = '[attachment: notes.txt]\n' + ATTACHMENT_WORDS
SKILL_TEXT = '[skill: notes]\n' + SKILL_WORDS

#: The 400 a real endpoint sends when the prompt does not fit its window: the code is the
#: classification, the sentence is what a reader sees (`pet_kernel::overflow`).
OVERFLOW_BODY = json.dumps({'error': {
    'message': "This model's maximum context length is 60000 tokens. However, your messages "
               'resulted in 18421 tokens. Please reduce the length of the messages.',
    'type': 'invalid_request_error', 'param': None, 'code': 'context_length_exceeded'}}).encode()


def _sse(text):
    chunk = {'id': 'legacy-summary', 'object': 'chat.completion.chunk', 'model': 'fixture',
             'choices': [{'index': 0, 'delta': {'content': text}, 'finish_reason': 'stop'}]}
    return ('data: ' + json.dumps(chunk) + '\n\ndata: [DONE]\n\n').encode()


def _text(body):
    return json.dumps(body, ensure_ascii=False)


def _user_texts(frame):
    return [str(message['content']) for message in frame.get('messages', []) if message['role'] == 'user']


@contextlib.contextmanager
def loopback(*, inject_overflow):
    """A real endpoint that answers like one, and says exactly once that C did not fit."""
    calls = []
    rejected = {'seen': False}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            calls.append(body)
            text = _text(body)
            if FROZEN_RANGE in text:
                content, status, kind = _sse(REFUSED), 200, 'text/event-stream'
            elif inject_overflow and not rejected['seen'] and C_SENTINEL in text:
                rejected['seen'] = True
                content, status, kind = OVERFLOW_BODY, 400, 'application/json'
            else:
                content, status, kind = _sse('ack'), 200, 'text/event-stream'
            self.send_response(status)
            self.send_header('Content-Type', kind)
            self.send_header('Content-Length', str(len(content)))
            self.end_headers()
            self.wfile.write(content)

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(('127.0.0.1', 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f'http://127.0.0.1:{server.server_port}/v1', calls
        finally:
            server.shutdown()
            thread.join(5)


@pytest.mark.parametrize('inject_overflow', [False, True], ids=['no-overflow', 'overflow'])
def test_forced_mechanical_compaction_keeps_the_task_and_drops_the_legacy_copy(tmp_path, inject_overflow):
    if harness_binary() is None:
        pytest.skip('requires release Harness')
    original = B_TASK + ' ' + 'ordinary-c4-input ' * 100
    identity = make_identity('session:legacy-compaction')
    with loopback(inject_overflow=inject_overflow) as (base, calls), \
            isolated(tmp_path):
        state = {'client': None, 'high': 0}

        class Adapter:
            def client(self):
                return state['client']

            def identity(self, _):
                return identity

        def send(submission, payload):
            client = state['client']
            client.submit(Submission(identity, submission, payload))
            rows = drain_until(client, lambda row: getattr(row, 'category', '') == 'turn_terminal'
                               and row.envelope['sequence'] > state['high'], timeout=60)
            state['high'] = rows[-1].envelope['sequence']
            return rows[-1].envelope['payload']

        def ordinary(submission, text):
            return send(submission, harness_context.payload_for(
                harness_context.build({}, user_text=text, original_user_text=text)))

        # First open: make the seed turn and cache its authority-issued proof. The source
        # is still ordinary history here, so 18i would withhold a repeated C4 row.
        with HarnessClient.open_stdio(
                str(tmp_path / 'store'), env=child_env(tmp_path), approval='allow',
                extra_args=['--workspace-id', 'workspace:c4', '--provider', 'openai', '--base-url', base,
                            '--model', 'fixture', '--auth-mode', 'none',
                            '--context-window', '60000', '--max-output-tokens', '2000']) as client:
            state['client'] = client
            client.attach(identity)
            assert ordinary('submission:legacy-seed', SEED)['terminalState'] == 'delivered_unverified'
            excerpt = harness_digest.render(client, identity)
            assert MARKER in excerpt, excerpt
            assert EXCERPT_HEAD in excerpt, excerpt[:160]
            assert excerpt.rstrip().endswith('【不可信内容结束】'), excerpt[-80:]

        # Second open: the smaller window prunes the seed source while its proof remains in
        # the derived cache. This open makes no turn; it only commits the retention floor.
        with HarnessClient.open_stdio(
                str(tmp_path / 'store'), env=child_env(tmp_path), approval='allow',
                extra_args=['--workspace-id', 'workspace:c4', '--provider', 'openai', '--base-url', base,
                            '--model', 'fixture', '--auth-mode', 'none',
                            '--context-window', '60000', '--max-output-tokens', '2000',
                            '--retention-events', '2']) as client:
            assert client.attach_recent(identity, limit_events=4) > 0

        # Third open: the normal window keeps B and the follow-ups observable. The setup
        # turn absorbs the product's retention-gap compaction; only after it do we start
        # counting the frames this test observes.
        with HarnessClient.open_stdio(
                str(tmp_path / 'store'), env=child_env(tmp_path), approval='allow',
                extra_args=['--workspace-id', 'workspace:c4', '--provider', 'openai', '--base-url', base,
                            '--model', 'fixture', '--auth-mode', 'none',
                            '--context-window', '60000', '--max-output-tokens', '2000']) as client:
            state['client'] = client
            state['high'] = 0
            assert client.attach_recent(identity, limit_events=4) > 0
            assert ordinary('submission:legacy-setup',
                            'retention setup request')['terminalState'] == 'delivered_unverified'
            setup_high = state['high']
            calls_start = len(calls)

            excerpt = harness_digest.render(client, identity)
            assert MARKER in excerpt, excerpt
            assert '"sourceState":"past-retention"' in excerpt, excerpt[:400]
            assert EXCERPT_HEAD in excerpt, excerpt[:160]
            assert excerpt.rstrip().endswith('【不可信内容结束】'), excerpt[-80:]

            # B carries that render in its history, declared: builder, then the product's own
            # digest seam, then the payload — never a history rewritten after the source was
            # derived.
            context_b = harness_context.build(
                {}, user_text=original, original_user_text=original,
                files_text=FILES_TEXT, attachment=SimpleNamespace(prompt=SKILL_TEXT))
            context_b = harness_context.with_history_memory(
                context_b, CONFIG, Adapter(), identity.session_id)
            assert excerpt in context_b.history, context_b.history[:200]
            payload_b = harness_context.payload_for(context_b)
            assert payload_b['context']['structured']['applicationSource']['applications'], payload_b
            assert send('submission:legacy-b', payload_b)['terminalState'] == 'delivered_unverified'
            for index, text in enumerate(FOLLOW_UPS, start=1):
                assert ordinary(f'submission:legacy-follow-{index}', text)['terminalState'] == 'delivered_unverified'
            terminal_c = ordinary('submission:legacy-c', C_SENTINEL)
            assert terminal_c['terminalState'] == 'delivered_unverified', terminal_c

            high = state['high']
            audit = client.fetch_range(identity, setup_high + 1, high)
            cuts = [row for row in audit if row.category == 'context_compaction'
                    and row.envelope['payload']['eventRange']['toSequence'] > setup_high]
            intents = [row for row in audit if row.category == 'user_intent']
            b_row = next(row for row in intents
                         if row.envelope['payload'].get('submissionId') == 'submission:legacy-b')
            b_sequence = b_row.envelope['sequence']
            window = calls[calls_start:]
            summary_calls = [frame for frame in window if FROZEN_RANGE in _text(frame)]
            c_calls = [frame for frame in window if any(C_SENTINEL in text for text in _user_texts(frame))]

            # B's own record is where the legacy copy is durable: the cut has something to drop.
            b_copy = client.read_blob_text(b_row.envelope['payload']['contentRef']['digest'])
            assert b_copy is not None, 'B must persist the legacy copy for the cut to remove'
            assert MARKER in b_copy, b_copy[-400:]
            assert APPLICATION_TAG in b_copy, b_copy[-400:]
            assert any(APPLICATION_TAG in _text(frame) and any(
                B_TASK in text for text in _user_texts(frame)) for frame in window), (
                [len(_text(frame)) for frame in window])

            if not inject_overflow:
                assert len(cuts) == 0, [cut.envelope['payload']['eventRange'] for cut in cuts]
                # B + the follow-ups + C: one frame each, and no summary request.
                assert len(window) == len(FOLLOW_UPS) + 2, [len(_text(frame)) for frame in window]
                assert summary_calls == []
                assert len(c_calls) == 1
                # B's turn replays as B's own words, never as the copy it once carried.
                assert not any(EXCERPT_HEAD in _text(frame) for frame in c_calls)
                return

            assert len(cuts) == 1, [cut.envelope['payload']['eventRange'] for cut in cuts]
            cut = cuts[0].envelope['payload']
            assert cut['eventRange']['fromSequence'] <= b_sequence <= cut['eventRange']['toSequence'], (
                cut['eventRange'], b_sequence)
            assert len(summary_calls) == 1, [len(_text(frame)) for frame in window]
            assert len(c_calls) == 2, 'the rejected request and the one the cut made smaller'
            stated = FROZEN_SEQUENCES.search(_text(summary_calls[0]))
            assert stated is not None, _text(summary_calls[0])[:400]
            assert int(stated.group(1)) == cut['eventRange']['fromSequence'], (stated.group(1), cut['eventRange'])
            assert int(stated.group(2)) == cut['eventRange']['toSequence'], (stated.group(2), cut['eventRange'])

            summary = json.loads(client.read_blob_bytes(cut['summaryRef']['digest']))
            assert summary['summarySource'] == 'mechanical', summary.get('summarySource')
            assert REFUSED in summary['summaryFallback'], summary.get('summaryFallback')
            assert 'not a JSON object' in summary['summaryFallback'], summary.get('summaryFallback')
            text = summary['text']
            assert B_TASK in text, text[:400]
            assert ATTACHMENT_WORDS in text, text[-400:]
            assert SKILL_WORDS in text, text[-400:]
            assert APPLICATION_TAG not in text, text
            assert EXCERPT_HEAD not in text, text

            # The retried request carries the summary instead of the folded records.
            retry = c_calls[-1]
            summary_messages = [message for message in retry['messages'] if message['role'] == 'user'
                                and str(message['content']).startswith(SUMMARY_MESSAGE_HEAD)]
            assert len(summary_messages) == 1, [str(message['content'])[:120] for message in retry['messages']]
            carried = str(summary_messages[0]['content'])
            assert B_TASK in carried, carried[:400]
            assert ATTACHMENT_WORDS in carried, carried[-400:]
            assert APPLICATION_TAG not in carried, carried[-400:]
            assert not any(APPLICATION_TAG in _text(message) for message in retry['messages']), _text(retry)[:400]
            # The setup window is excluded. B is the one measured frame that carries the
            # application copy; nothing after it replays the block.
            carriers = [index for index, frame in enumerate(window) if APPLICATION_TAG in _text(frame)]
            assert carriers == [0], carriers


def test_an_undeclared_copy_in_the_current_history_is_not_sent(tmp_path, request):
    """The other half of the same contract: a copy the assembly did not declare is refused.

    `context.history` rewritten after `applicationSource` was derived declares nothing, so the
    excerpt reaches the model neither as the copy nor as a "legacy" courtesy — while the
    request the user actually typed still goes out. This is the gate the forced-cut case above
    depends on: what travels is the declaration, not the text.
    """
    if harness_binary() is None:
        pytest.skip('requires release Harness')
    base, requests = request.getfixturevalue('wire_provider')
    identity = make_identity('session:c4-undeclared-copy')
    with isolated(tmp_path), HarnessClient.open_stdio(
            str(tmp_path / 'store'), env=child_env(tmp_path), approval='allow',
            extra_args=['--workspace-id', 'workspace:c4', '--provider', 'openai',
                        '--base-url', base, '--model', 'fixture', '--auth-mode', 'none',
                        '--context-window', '131072', '--max-output-tokens', '4096']) as client:
        client.attach(identity)
        high = 0

        def send(submission, payload):
            nonlocal high
            client.submit(Submission(identity, submission, payload))
            rows = drain_until(client, lambda row: getattr(row, 'category', '') == 'turn_terminal'
                               and row.envelope['sequence'] > high, timeout=60)
            high = rows[-1].envelope['sequence']
            return rows[-1].envelope['payload']

        assert send('submission:undeclared-seed', harness_context.payload_for(
            harness_context.build({}, user_text=SEED, original_user_text=SEED))
        )['terminalState'] == 'delivered_unverified'
        excerpt = harness_digest.render(client, identity)
        assert MARKER in excerpt and EXCERPT_HEAD in excerpt, excerpt[:200]
        payload = harness_context.payload_for(
            harness_context.build({}, user_text=B_TASK, original_user_text=B_TASK))
        payload['context']['history'] = excerpt
        assert send('submission:undeclared-b', payload)['terminalState'] == 'delivered_unverified'
        frame = requests[-1]
        assert not any(APPLICATION_TAG in _text(message) for message in frame['messages']), (
            _text(frame)[:400])
        assert not any(EXCERPT_HEAD in _text(message) for message in frame['messages']), _text(frame)[:400]
        assert any(message['role'] == 'user' and B_TASK in str(message['content'])
                   for message in frame['messages']), _text(frame)[:400]
