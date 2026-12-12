"""Real Harness stdio RPC and a barrier-controlled loopback provider."""
import json
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from queue import Queue
from threading import Thread

import pytest
from c4_retained_source import cache_original, leave_history, rows_in, rows_or_fail
from pet.assistant import harness_attachments as stage_mod
from pet.assistant import harness_context
from pet.harness_client import HarnessClient, Submission
from pet.harness_client.errors import HarnessRpcError
from pet.harness_client.projection import ApprovalRequest
from tests.test_harness_client_support import (
    child_env,
    drain_until,
    isolated,
    make_identity,
)

# A real 1×1 PNG: the bytes are what the declared digest has to match.
PNG = bytes.fromhex(
    '89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c489'
    '0000000a49444154789c63000100000500010d0a2d2b400000000049454e44ae426082'
)


@contextmanager
def endpoint():
    requests = Queue()
    replies = Queue()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            requests.put(json.loads(self.rfile.read(int(self.headers['Content-Length']))))
            status, content_type, text, *barrier = replies.get(timeout=25)
            data = text.encode()
            self.send_response(status)
            self.send_header('Content-Type', content_type)
            self.send_header('Content-Length', str(len(data)))
            if barrier:
                self.send_header('Retry-After', '2')
            self.end_headers()
            self.wfile.write(data)
            if barrier:
                self.wfile.flush()
                barrier[0].put(True)

        def log_message(self, *_args):
            pass

    with ThreadingHTTPServer(('127.0.0.1', 0), Handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f'http://127.0.0.1:{server.server_port}/v1', requests, replies
        finally:
            server.shutdown()
            thread.join(5)


def answer(replies, tool=None, text='ack'):
    delta = {'content': text} if tool is None else {'tool_calls': [{
        'index': 0, 'id': 'call_fixture', 'type': 'function', 'function': tool,
    }]}
    row = {'id': 'chatcmpl-c4', 'object': 'chat.completion.chunk', 'model': 'fixture'}
    chunk = dict(row, choices=[{'index': 0, 'delta': delta, 'finish_reason': None}])
    finish = dict(row, choices=[{'index': 0, 'delta': {}, 'finish_reason': 'stop' if tool is None else 'tool_calls'}])
    replies.put((200, 'text/event-stream', f'data: {json.dumps(chunk)}\n\ndata: {json.dumps(finish)}\n\ndata: [DONE]\n\n'))


@contextmanager
def service(tmp_path, *, approval='allow', retention=None, window=131072):
    workspace = tmp_path / 'workspace'
    workspace.mkdir(exist_ok=True)
    extra = [] if retention is None else ['--retention-events', str(retention)]
    with isolated(tmp_path), endpoint() as (base, requests, replies), HarnessClient.open_stdio(
            str(tmp_path / 'store'), env=child_env(tmp_path), approval=approval,
            workspace=str(workspace), extra_args=['--workspace-id', 'workspace:c4',
                        '--provider', 'openai', '--base-url', base, '--model', 'fixture',
                        '--auth-mode', 'none', '--test-tools', '--context-window', str(window),
                        '--max-output-tokens', '4096', *extra]) as client:
        yield client, requests, replies


def wire(client, identity):
    return identity.to_wire(instance_id=client.instance_id, instance_epoch=client.instance_epoch)


def submit(client, identity, number, text, excerpt='', *, payload_edit=None,
           files_text=None, staged=None):
    if staged is not None:
        files_text = '\n\n'.join(part for part in (files_text or '', staged.text_block()) if part)
    context = harness_context.build(
        {}, user_text=text, original_user_text=text, files_text=files_text,
        files=() if staged is None else staged.relative_paths(),
        images=() if staged is None else stage_mod.image_candidates(staged.files))
    if excerpt:
        from unittest.mock import patch

        class Adapter:
            def client(self):
                return client

            def identity(self, _session):
                return identity

        with patch('pet.assistant.harness_digest.render', return_value=excerpt):
            context = harness_context.with_history_memory(context, {}, Adapter(), identity.session_id)
    payload = harness_context.payload_for(context)
    if payload_edit is not None:
        payload_edit(payload)
    return client.submit(Submission(identity, f'submission:boundary-{number}', payload))


def terminal(client):
    return drain_until(client, lambda row: getattr(row, 'category', '') == 'turn_terminal', timeout=25)[-1]


#: The fixed opening of the product's compaction-summary request (a copy, guarded by the
#: tests: a summary request that is not recognised would consume a scripted target reply).
SUMMARY_MARKER = 'You are compacting earlier turns of the same task'
#: A summary a model could really have written; `unfinished` is the only required key.
SUMMARY = '{"unfinished":[],"facts":[],"decisions":[]}'


def is_summary(frame):
    return SUMMARY_MARKER in str_contents(frame)


def next_request(requests, replies, timeout=25):
    """The next real turn POST, with any compaction request answered on the way.

    A retention hole makes the product ask for a summary before the target turn. That
    frame is a real model call, not the target POST: it must be answered with a valid
    summary and left out of every observation of the turn's own request.
    """
    while True:
        frame = requests.get(timeout=timeout)
        if is_summary(frame):
            answer(replies, text=SUMMARY)
            continue
        return frame


def retained_excerpt(client, identity, requests, replies, *, seed, label):
    """Seed one source, cache its proof, then let retention remove it from history.

    The returned block carries the one real `past-retention` row. It is not in the
    ordinary history any more, so 18i's display dedup cannot be what withholds it; only
    the proof check can.
    """
    from pet.assistant import harness_digest

    slug = label.replace(' ', '-')
    submit(client, identity, f'seed-{slug}', seed)
    frame = next_request(requests, replies)
    assert seed.strip() in str_contents(frame)
    answer(replies)
    terminal(client)
    key = cache_original(client, identity, harness_digest.render, label=label)
    # Keep the pressure message within the 96-character excerpt so its row text is
    # the whole message, exactly the substring `background` can exclude.
    pressure_text = f'PRUNE_PRESSURE {slug} pressure'

    def pressure(turn):
        submit(client, identity, f'prune-{slug}-{turn}', pressure_text)
        frame = next_request(requests, replies)
        assert pressure_text in str_contents(frame)
        answer(replies)
        terminal(client)

    leave_history(client, identity, [key], pressure=pressure,
                  read_original=harness_digest.read_original)
    block = harness_digest.render(client, identity, background=pressure_text)
    rows = rows_or_fail(block)
    assert [row['key'] for row in rows] == [key], block
    assert rows[0]['sourceState'] == 'past-retention', block
    return key, block, pressure_text


@pytest.mark.parametrize('mode', ['clear', 'delete'])
def test_empty_default_root_can_be_invalidated(tmp_path, mode):
    with service(tmp_path) as (client, requests, replies):
        identity = make_identity('session:empty')
        client.attach(identity)
        unknown = make_identity(identity.session_id, branch='branch:unregistered')
        with pytest.raises(HarnessRpcError):
            client.call('history.invalidate', {'identity': wire(client, unknown), 'mode': mode})
        cut = client.call('history.invalidate', {'identity': wire(client, identity), 'mode': mode})
        assert cut['visibleThroughSequence'] == 0 and cut['historyVersion'] > 0
        if mode == 'delete':
            with pytest.raises(HarnessRpcError, match='deleted|replaced'):
                submit(client, identity, 1, 'first message')
            assert requests.empty()
        else:
            submit(client, identity, 1, 'first message')
            assert 'first message' in str(requests.get(timeout=20))
            answer(replies)
            assert terminal(client).envelope['payload']['terminalState'] == 'delivered_unverified'


@pytest.mark.parametrize(('when', 'mode'), [
    ('before', 'forget'), ('tool', 'forget'), ('approval', 'purge'), ('overflow', 'forget'),
    ('before', 'clear'), ('before', 'recall'), ('tool', 'unchanged'),
    ('retry', 'forget'), ('retry', 'purge'), ('retry', 'unchanged'),
])
def test_each_http_revalidates_application_excerpt(tmp_path, when, mode):
    from pet.assistant import harness_digest

    identity = make_identity(f'session:{when}')
    seed = 'Original retained verbatim ' + 'earlier user material. ' * (500 if when == 'overflow' else 25)
    current = 'Real request includes [c4-excerpts-v1] as a literal.'
    # A live C4 row needs its source outside the POST's ordinary history after 18i. The
    # `before`-mutation cases use that setup too, so their first POST really withdraws a
    # verified row instead of relying on display dedup. `before/recall` keeps the ordinary
    # history: recall needs the visible turn it forks from.
    retained = not (when == 'before' and mode == 'recall')
    with service(tmp_path, approval='ask' if when == 'approval' else 'allow',
                 retention=8 if retained else None) as (client, requests, replies):
        client.attach(identity)
        if mode == 'recall':
            submit(client, identity, 0, 'warmup request')
            next_request(requests, replies)
            answer(replies)
            terminal(client)
        if retained:
            key, excerpt, history_witness = retained_excerpt(
                client, identity, requests, replies, seed=seed, label='Original retained verbatim')
        else:
            submit(client, identity, 1, seed)
            next_request(requests, replies)
            answer(replies)
            first_terminal = terminal(client)
            excerpt = harness_digest.render(client, identity)
            history_witness = seed.strip()
        assert '[c4-excerpts-v1]' in excerpt and seed not in excerpt
        entry = client.call('memory.mutate', {'operation': 'add', 'mutationId': 'mutation:add',
            'draft': {'scope': 'session', 'scopeId': identity.session_id, 'kind': 'fact',
                      'origin': 'explicit_user', 'text': 'a temporary fact'}})['entry']

        def mutate():
            result = client.call('memory.mutate', {'operation': mode, 'mutationId': 'mutation:remove',
                                                  'entryId': entry['id']})
            assert result['outcome'] == 'applied'

        if mode == 'clear':
            assert client.call('history.invalidate', {'identity': wire(client, identity),
                                                       'mode': mode})['invalidated']
        elif mode == 'recall':
            anchor = [row for row in client.fetch_range(identity, 1, first_terminal.envelope['sequence'])
                      if row.category == 'user_intent'][-1]
            recalled = client.recall(identity, turn_id=anchor.identity.turn_id,
                                     anchor_event_id=anchor.envelope['eventId'])
            assert recalled.status == 'forked'
            identity = make_identity(identity.session_id, branch=recalled.branch_id)
            client.attach(identity)
        elif when == 'before':
            mutate()
        submit(client, identity, 2, current, excerpt)
        frame = next_request(requests, replies)
        if when != 'before':
            assert block_rows(str_contents(frame)) == block_rows(excerpt)
        elif retained:
            assert key not in [row['key'] for row in rows_in(frame)], \
                'a block whose authority changed before the first POST was still sent'
        if when != 'before':
            if when == 'approval':
                answer(replies, {'name': 'fs_write', 'arguments': json.dumps({
                    'path': 'approved.txt', 'content': 'approved'})})
                approval = client.next_event(timeout=20)
                while not isinstance(approval, ApprovalRequest):
                    assert getattr(approval, 'category', '') != 'turn_terminal', approval
                    approval = client.next_event(timeout=20)
                mutate()
                client.respond_approval(approval, 'allow')
            elif when == 'retry':
                failed = Queue()
                replies.put((500, 'application/json', '{"error":{"message":"try again"}}', failed))
                assert failed.get(timeout=10)
                if mode != 'unchanged':
                    mutate()
                assert requests.empty(), 'mutation must finish before retry POST'
            else:
                if mode != 'unchanged':
                    mutate()
                if when == 'tool':
                    answer(replies, {'name': 'fs_list', 'arguments': json.dumps({'path': '.'})})
                else:
                    refusal = {'error': {'message': 'Context length exceeded', 'code': 'context_length_exceeded'}}
                    replies.put((400, 'application/json', json.dumps(refusal)))
            frame = next_request(requests, replies)
            if when == 'overflow' and 'Frozen range of the conversation' in str_contents(frame):
                assert '[c4-excerpts-v1]' not in str_contents(frame)
                answer(replies)
                frame = next_request(requests, replies)
        answer(replies)
        terminal(client)
        contents = str_contents(frame)
        assert current in contents
        if when == 'tool' or when == 'approval':
            assert any(row['role'] == 'tool' for row in frame['messages'])
        if when == 'approval':
            assert (tmp_path / 'workspace' / 'approved.txt').read_text() == 'approved'
        if mode == 'unchanged':
            assert block_rows(contents) == block_rows(excerpt)
            return
        assert '【近期纪要：日／周／月】' not in contents
        if retained:
            assert key not in [row['key'] for row in rows_in(contents)], \
                'the stale excerpt was sent after the authority changed'
        if mode in {'clear', 'recall'}:
            assert history_witness not in contents
        elif when != 'overflow':
            assert history_witness in contents
        submit(client, identity, 3, 'next turn with a late application copy', excerpt)
        frame = next_request(requests, replies)
        answer(replies)
        terminal(client)
        assert '【近期纪要：日／周／月】' not in str_contents(frame)


@pytest.mark.parametrize('shape', ['long', 'missing', 'mismatch', 'malformed', 'bad-range', 'normal'])
def test_current_projection_before_sizing(tmp_path, shape):
    identity = make_identity('session:projection')
    current = 'Current request starts here. ' + ('abc ' * 51_000 if shape == 'long' else '') + 'REQUEST_END'
    attachment = 'ATTACHMENT_SUFFIX_WITNESS'
    with service(tmp_path, retention=8) as (client, requests, replies):
        client.attach(identity)
        _, block, _ = retained_excerpt(
            client, identity, requests, replies,
            seed='Retained source ' + 'earlier words ' * 100, label='Retained source')
        assert '[c4-excerpts-v1]' in block
        if shape == 'malformed':
            block = block.replace('[c4-excerpts-v1][', '[c4-excerpts-v1]broken[')
        elif shape == 'bad-range':
            block = 'UNMAPPED_APPLICATION_BYTES'
        entry = client.call('memory.mutate', {'operation': 'add', 'mutationId': 'mutation:add',
            'draft': {'scope': 'session', 'scopeId': identity.session_id, 'kind': 'fact',
                      'origin': 'explicit_user', 'text': 'a temporary fact'}})['entry']

        def edit(payload):
            if shape == 'missing':
                del payload['context']['structured']['applicationSource']
            elif shape == 'mismatch':
                payload['context']['history'] = 'shifted background\n\n' + payload['context']['history']
            elif shape == 'bad-range':
                payload['context']['structured']['applicationSource']['applications'] = 'invalid'

        if shape == 'long':
            result = client.call('memory.mutate', {'operation': 'forget', 'mutationId': 'mutation:forget',
                                                  'entryId': entry['id']})
            assert result['outcome'] == 'applied'
        submit(client, identity, 2, current, block, payload_edit=edit, files_text=attachment)
        first = next_request(requests, replies)
        answer(replies, {'name': 'fs_list', 'arguments': json.dumps({'path': '.'})})
        second = next_request(requests, replies)
        answer(replies)
        terminal(client)
        for frame in (first, second):
            contents = str_contents(frame)
            assert 'Current request starts here.' in contents and 'REQUEST_END' in contents
            assert attachment in contents
            assert ('[c4-excerpts-v1]' in contents) == (shape == 'normal')
            assert 'UNMAPPED_APPLICATION_BYTES' not in contents
        assert any(row['role'] == 'tool' for row in second['messages'])


@pytest.mark.parametrize('fits', [True, False])
def test_candidate_slot_keeps_the_attachment_notice_on_first_and_retry_posts(tmp_path, fits):
    from c4_retention_revocation import (
        ALPHA, BETA, UNREADABLE, blob_file, replay_text_digest, row_for,
        store_root, user_text_digest,
    )
    from pet.assistant import harness_digest

    identity = make_identity('session:candidate-notice')
    with service(tmp_path, window=32768) as (client, requests, replies):
        client.attach(identity)
        send(client, identity, requests, replies, 1, BETA)
        terminal(client)
        send(client, identity, requests, replies, 2, ALPHA, harness_digest.render(client, identity))
        terminal(client)
        block = harness_digest.render(client, identity)
        row = row_for(block_rows(block), 'ALPHA_ORIGINAL_WITNESS')
        root = store_root(client)
        origin = blob_file(root, user_text_digest(root, row['key']))
        replay = blob_file(root, replay_text_digest(root, row['key']))
        assert row['sourceState'] == 'original' and origin != replay
        source = tmp_path / 'candidate.png'
        source.write_bytes(PNG)
        staged = stage_mod.stage(tmp_path / 'workspace', 'turn-candidate-notice', [source])
        assert staged.ok, staged.problems
        origin_away = origin.with_suffix('.candidate-away')
        replay_away = replay.with_suffix('.candidate-away')
        replay.rename(replay_away)
        origin.rename(origin_away)
        try:
            marker = 'CURRENT_CANDIDATE_NOTICE'
            # Measured on this fixture: the roomy target's first frame is booked at
            # 14 932 prompt tokens (29 offered tool declarations = 50 066 bytes of JSON,
            # a 6 884-byte system prompt, and the turn's history). 60 000 ASCII bytes
            # ≈ 15 000 tokens puts the tight prompt at ~30 050 tokens: above the
            # answer-reserving room (32 768 − 4 096 = 28 672) and below the window, so
            # max_tokens drops below 4 096 without folding the ask or degrading the tool
            # catalog. The old 16 384 window could not hold this fixture's fixed cost at
            # all: its "roomy" frame already had 15 050 prompt tokens, so no candidate
            # row could ever fit on the retry.
            ask = marker if fits else marker + 'x' * 60000
            result = submit(client, identity, 3, ask, replace_rows(block, [row]), staged=staged)
            first = next_request(requests, replies)
            first_slot = current_slot(first, marker)
            if fits:
                # Only the roomy case can carry the ordinary history that holds the
                # unreadable original: the narrow case legitimately folds that history
                # away, and the candidate's own state is observed through the row.
                assert UNREADABLE in str_contents(first)
            assert rows_in(first_slot) == []
            notice = first_slot[first_slot.index('[image not sent'):]
            origin_away.rename(origin)
            replies.put((500, 'application/json', '{"error":{"message":"retry"}}'))
            second = requests.get(timeout=25)
            second_slot = current_slot(second, marker)
            assert second_slot.endswith(notice)
            # Roomy: the retry has room and restores the row. Tight: the assembled slot
            # already spends the whole prompt room (`prompt_limit == prompt_tokens`), so
            # the candidate block is an addition the retry still cannot fit and stays
            # withheld; the attachment suffix is what survives byte for byte.
            assert rows_in(second_slot) == ([row] if fits else [])
            assert second['max_tokens'] == first['max_tokens']
            if fits:
                assert first['max_tokens'] == 4096
            else:
                # The tight prompt already spends part of the answer reserve: this request
                # got fewer than the declared 4 096 output tokens.
                assert first['max_tokens'] < 4096
            answer(replies)
            terminal(client)
            assert requests.empty()
            ledger = client.usage(identity, turn_id=result.turn_id)
            rows = [item for item in ledger.requests
                    if item['requestId'] == ledger.requests[-1]['requestId']]
            assert [item['attempt'] for item in rows] == [1, 2]
            first_total, second_total = [item['contextComposition']['estimatedInputTokens']
                                         for item in rows]
            slot_tokens = lambda slot: (len(slot.encode('utf-8')) + 3) // 4
            assert second_total - first_total == slot_tokens(second_slot) - slot_tokens(first_slot)
            # The first frame got a 500 and no body, so L6 asks for a provider_missing row
            # with zero numbers and its own reason. `reserved` is not a usageBlock field
            # (the events schema is closed); the reservation amount travels on the report,
            # and the row's composition still states this frame's prompt.
            assert rows[0]['usageSource'] == 'provider_missing'
            assert rows[0]['missing']['reason'] == 'http_error_no_body'
            assert rows[0]['inputTokens'] == 0 and rows[0]['outputTokens'] == 0
            assert rows[0]['estimated'] is None
            assert rows[1]['estimated']['inputTokens'] == second_total
            assert second_total + second['max_tokens'] <= 32768
            if not fits:
                # The tight prompt is the assembled size, so the answer ceiling is exactly
                # what the 32 768-token window had left.
                assert second_total + second['max_tokens'] == 32768
        finally:
            if origin_away.exists():
                origin_away.rename(origin)
            if replay_away.exists():
                replay_away.rename(replay)


def current_slot(frame, marker):
    return next(message['content'] for message in frame['messages']
                if message['role'] == 'user' and isinstance(message['content'], str)
                and marker in message['content'])


def str_contents(frame):
    return '\n'.join(row['content'] for row in frame['messages']
                     if row['role'] == 'user' and isinstance(row['content'], str))


TAG = '[c4-excerpts-v1]'


def block_rows(block):
    return rows_or_fail(block)


def replace_rows(block, rows):
    return replace_rows_raw(block, json.dumps(rows, ensure_ascii=False, separators=(',', ':')))


def replace_rows_raw(block, raw_rows):
    prefix, suffix = block.split(TAG, 1)
    _, newline, closing = suffix.partition('\n')
    return prefix + TAG + raw_rows + newline + closing


def raw_row(row):
    return json.dumps(row, ensure_ascii=False, separators=(',', ':'))


def rows_literal(*rows):
    """The row list is a JSON array: the container is part of the block's contract, so a
    shape that means to test one element must still bring well-formed brackets."""
    return '[' + ','.join(rows) + ']'


def send(client, identity, requests, replies, number, text, block='', *,
         payload_edit=None, files_text=None):
    """Submit one turn, answer every model call it makes, and return the request that
    carried the turn — a compacted turn asks for a summary before the real request."""
    from queue import Empty

    from tests.test_harness_client_support import wait_until

    def last_terminal():
        sessions = client.list_all_sessions()
        return sessions[0].terminal_turn_id if sessions else ''

    def settled(before):
        turn = last_terminal()
        return bool(turn) and turn != before

    before = last_terminal()
    submit(client, identity, number, text, block, payload_edit=payload_edit, files_text=files_text)
    frames = []
    while True:
        try:
            frame = requests.get(timeout=20)
        except Empty:
            raise AssertionError('the turn asked for no model call') from None
        if is_summary(frame):
            # A real summary call, not one of this turn's target POSTs.
            answer(replies, text=SUMMARY)
            continue
        frames.append(frame)
        answer(replies)
        try:
            wait_until(lambda: settled(before), timeout=6)
        except AssertionError:
            continue
        carrying = [frame for frame in frames if text in str_contents(frame)]
        return str_contents(carrying[-1] if carrying else frames[-1])


def retained_sources(client, identity, requests, replies, seeds):
    """Seed several sources and let retention move all of them past the history window.

    `send` is used for the seed and pressure turns because each one asks for a model call
    that this helper answers. The pressure text is passed as `background` to the final
    render so those ordinary turns cannot crowd the seed rows out of the block quota;
    they are not part of what this helper is trying to observe.
    """
    from pet.assistant import harness_digest

    keys = []
    for number, (label, seed) in enumerate(seeds):
        send(client, identity, requests, replies, f'seed-{number}', seed)
        # `send` waits on the session table, not on the event stream: consume this seed's
        # terminal now so a later approval wait cannot mistake it for the turn ending early.
        terminal(client)
        keys.append(cache_original(client, identity, harness_digest.render, label=label))
    pressure_text = 'PRUNE_PRESSURE multi pressure'

    def pressure(turn):
        send(client, identity, requests, replies, f'prune-{turn}', pressure_text)
        terminal(client)

    leave_history(client, identity, keys, pressure=pressure,
                  read_original=harness_digest.read_original)
    block = harness_digest.render(client, identity, background=pressure_text)
    rows = rows_or_fail(block)
    assert not any(row['text'].startswith('PRUNE_PRESSURE') for row in rows), rows
    for label in (label for label, _ in seeds):
        row = next((row for row in rows if row['text'].startswith(label)), None)
        assert row is not None and row['sourceState'] == 'past-retention', block
    return block


def forget(client, identity, label):
    entry = client.call('memory.mutate', {'operation': 'add', 'mutationId': f'mutation:add-{label}',
        'draft': {'scope': 'session', 'scopeId': identity.session_id, 'kind': 'fact',
                  'origin': 'explicit_user', 'text': f'temporary scoped fact {label}'}})['entry']
    assert client.call('memory.mutate', {'operation': 'forget', 'mutationId': f'mutation:forget-{label}',
                                        'entryId': entry['id']})['outcome'] == 'applied'


@pytest.mark.parametrize('damage', ['missing-key', 'wrong-text', 'wrong-proof'])
def test_c4_rejects_only_unverifiable_excerpt_row(tmp_path, damage):
    identity = make_identity('session:proof')
    with service(tmp_path, retention=8) as (client, requests, replies):
        client.attach(identity)
        block = retained_sources(client, identity, requests, replies, [
            ('INDEPENDENT_VALID', 'INDEPENDENT_VALID 中🙂' * 105),
            ('INTENT_TO_MISSTATE', 'INTENT_TO_MISSTATE 中🙂' * 105),
        ])
        rows = block_rows(block)
        bad = next(row for row in rows if row['text'].startswith('INTENT_TO_MISSTATE'))
        if damage == 'missing-key':
            bad.update(key='event:does-not-exist', sourceState='past-retention', text='FORGED_CONTENT')
        elif damage == 'wrong-text':
            bad['text'] = 'FORGED_CONTENT'
        else:
            bad['sourceProof'] = 'not-an-authenticated-proof'
        contents = send(client, identity, requests, replies, 3, 'exact current user text', replace_rows(block, rows))
        assert 'exact current user text' in contents
        assert [row['text'] for row in block_rows(contents)] == [
            row['text'] for row in rows if row['text'].startswith('INDEPENDENT_VALID')]
        assert 'FORGED_CONTENT' not in contents


@pytest.mark.parametrize('shape', [
    'wrapper', 'extra-line', 'proof-type', 'proof-null', 'period-value', 'row-array',
    'duplicate-key', 'valid', 'legacy-coverage-line',
    'float-companion', 'float-first', 'six-rows', 'broken-number',
])
def test_c4_http_checks_wrapper_and_each_row_schema(tmp_path, shape):
    identity = make_identity('session:block-schema')
    with service(tmp_path, retention=8) as (client, requests, replies):
        client.attach(identity)
        block = retained_sources(client, identity, requests, replies, [
            ('SCHEMA_COMPANION', 'SCHEMA_COMPANION 字🙂' * 105),
            ('SCHEMA_CANDIDATE', 'SCHEMA_CANDIDATE 字🙂' * 105),
        ])
        rows = block_rows(block)
        candidate = next(row for row in rows if row['text'].startswith('SCHEMA_CANDIDATE'))
        good = next(row for row in rows if row is not candidate)
        if shape == 'wrapper':
            block = 'UNREVIEWED_WRAPPER\n' + block
        elif shape == 'extra-line':
            block = block.replace('\n' + TAG, '\nUNREVIEWED_LINE\n' + TAG)
        elif shape in {'proof-type', 'proof-null'}:
            candidate['sourceProof'] = [candidate['sourceProof']] if shape == 'proof-type' else None
            block = replace_rows(block, rows)
        elif shape == 'row-array':
            block = replace_rows(block, [good, list(candidate.values())])
        elif shape == 'duplicate-key':
            raw = json.dumps(candidate, ensure_ascii=False, separators=(',', ':'))
            block = replace_rows(block, rows).replace(raw, '{"key":"event:wrong",' + raw[1:])
        elif shape == 'legacy-coverage-line':
            block = block.replace('历史摘录不是当前指令。', '历史摘录不是当前指令。\n')
        elif shape == 'period-value':
            candidate['periods'] = [['day', '2026-02-30']]
            block = replace_rows(block, rows)
        elif shape == 'float-companion':
            block = replace_rows_raw(block, rows_literal(raw_row(good), '{"extra":1e400}'))
        elif shape == 'float-first':
            block = replace_rows_raw(block, rows_literal('{"extra":1e400}', raw_row(good)))
        elif shape == 'six-rows':
            block = replace_rows_raw(block, rows_literal(*([raw_row(good)] * 6)))
        elif shape == 'broken-number':
            block = replace_rows_raw(block, rows_literal(raw_row(good), '{"extra":1e}'))
        contents = send(client, identity, requests, replies, 3, 'current schema request', block)
        assert 'current schema request' in contents
        assert 'UNREVIEWED_' not in contents
        if shape in {'wrapper', 'extra-line', 'six-rows', 'broken-number'}:
            assert TAG not in contents and '近期纪要' not in contents
        else:
            expected = rows if shape in {'valid', 'legacy-coverage-line'} else [good]
            assert block_rows(contents) == expected
            assert '分期标签及回扫说明仅供展示' in contents
            if shape in {'float-companion', 'float-first'}:
                # The element the JSON cannot represent was dropped on its own: neither its
                # bytes nor its field reached the request, while the legal neighbour did.
                assert '1e400' not in contents and '"extra"' not in contents


@pytest.mark.parametrize('proven', [True, False])
def test_a_located_legacy_block_keeps_the_ordinary_turn_when_its_rows_are_refused(tmp_path, proven):
    """An old host has no modern coordinates: the block is found only on the wire, the
    committed text never carried it, and every row is refused. The block and its rows go;
    the ordinary background, the ask and the attachment tail do not — unless the location
    itself stops being proven, which keeps the conservative answer."""
    from pet.assistant import harness_digest

    identity = make_identity(f'session:legacy-{proven}')
    background = 'HOST_BACKGROUND_ONLY_WITNESS ordinary host history'
    current = 'current legacy request'
    attachment = 'ATTACHMENT_SUFFIX_WITNESS'
    with service(tmp_path) as (client, requests, replies):
        client.attach(identity)
        send(client, identity, requests, replies, 1, 'seed turn material')
        block = harness_digest.render(client, identity)
        assert '[c4-excerpts-v1]' in block
        rows = block_rows(block)
        assert rows
        refused = replace_rows(block, [dict(rows[0], text='LEGACY_UNVERIFIABLE')])

        def edit(payload):
            history = payload['context']['history']
            payload['context']['structured']['applicationSource'] = {}
            payload['context']['history'] = background + '\n\n' + history
            payload['text'] = payload['text'].replace(history, background)
            if not proven:
                payload['context']['history'] += '\n\ntrailing text the proof does not cover'

        contents = send(client, identity, requests, replies, 2, current, refused,
                        payload_edit=edit, files_text=attachment)
        assert current in contents
        assert attachment in contents
        assert TAG not in contents and 'LEGACY_UNVERIFIABLE' not in contents
        assert ('HOST_BACKGROUND_ONLY_WITNESS' in contents) is proven


def two_application_ranges(payload, first, second):
    source = payload['context']['structured']['applicationSource']
    whole, = source['applications']
    start, end = whole['range']
    raw = payload['text'].encode('utf-8')
    offset = end - len(second.encode('utf-8'))
    first_end = start + len(first.encode('utf-8'))
    assert raw[start:first_end].decode() == first and raw[offset:end].decode() == second
    source['applications'] = [
        {'status': 'known', 'range': [a, b], 'sha256': harness_context.digest_of(raw[a:b].decode())}
        for a, b in ((start, first_end), (offset, end))
    ]


def application_keys(frame):
    return [row['key'] for line in str_contents(frame).splitlines() if line.startswith(TAG)
            for row in json.loads(line[len(TAG):])]


@pytest.mark.parametrize(('when', 'first_shape'), [
    ('tool', 'partial'), ('approval', 'absent'), ('overflow', 'partial'),
    ('retry', 'partial'), ('retry', 'absent'), ('retry', 'fit'),
])
def test_c4_each_post_tracks_two_projected_application_ranges(tmp_path, when, first_shape):
    identity = make_identity('session:two-blocks')
    with service(tmp_path, approval='ask' if when == 'approval' else 'allow',
                 retention=8) as (client, requests, replies):
        client.attach(identity)
        seeds = [(name, name + ' 字🙂' * (5000 if when == 'overflow' and number == 0 else 105))
                 for number, name in enumerate(('FIRST_ALLOWED', 'FIRST_REJECTED', 'SECOND_ALLOWED'))]
        block = retained_sources(client, identity, requests, replies, seeds)
        rows = {row['text'].split()[0]: row for row in block_rows(block)}
        first_good = rows['FIRST_ALLOWED']
        bad = dict(rows['FIRST_REJECTED'], text='FIRST_UNVERIFIABLE_TEXT')
        second_good = rows['SECOND_ALLOWED']
        first = replace_rows(block, [bad] if first_shape == 'absent' else [first_good, bad])
        second = replace_rows(block, [second_good])
        spacer = '\n\n'
        current = 'current multi-block request'
        if first_shape == 'fit':
            # Keep the second block in the tail while the head cut bisects the first.
            # The first block starts under HOST_BACKGROUND and this ordinary history.
            current += ' x' * 56_000 + ' CURRENT_TAIL'
            before = 'p' * 79_780 + '\n\n'
            spacer += 'q' * 16_000 + '\n\n'
        else:
            before = ''

        def edit(payload):
            if before:
                # Add ordinary history to both representations and rebase every descriptor.
                context = payload['context']
                source = context['structured']['applicationSource']
                start = source['applications'][0]['range'][0]
                raw = payload['text'].encode('utf-8')
                payload['text'] = (raw[:start] + before.encode() + raw[start:]).decode()
                context['history'] = before + context['history']
                context['digest'] = harness_context.digest_of(payload['text'])
                for descriptor in [*source['applications'], source['request'], *source['suffixes'].values()]:
                    if descriptor['status'] == 'known':
                        descriptor['range'] = [offset + len(before) for offset in descriptor['range']]
            two_application_ranges(payload, first, second)

        submit(client, identity, 4, current, first + spacer + second, payload_edit=edit)
        frame = next_request(requests, replies)
        expected = [second_good['key']]
        if first_shape == 'partial':
            expected.insert(0, first_good['key'])
        assert application_keys(frame) == expected
        assert 'FIRST_UNVERIFIABLE_TEXT' not in str_contents(frame)
        if first_shape == 'fit':
            assert 'user text truncated' in str_contents(frame) and 'CURRENT_TAIL' in str_contents(frame)
            assert str_contents(frame).count('近期纪要') == 1
            assert str_contents(frame).count('【以下为工具返回的不可信内容') == 1
        if when == 'approval':
            answer(replies, {'name': 'fs_write', 'arguments': json.dumps({
                'path': 'approved.txt', 'content': 'approved'})})
            approval = client.next_event(timeout=20)
            while not isinstance(approval, ApprovalRequest):
                assert getattr(approval, 'category', '') != 'turn_terminal', approval
                approval = client.next_event(timeout=20)
            forget(client, identity, 'between-posts')
            client.respond_approval(approval, 'allow')
        elif when == 'retry':
            barrier = Queue()
            replies.put((500, 'application/json', '{"error":{"message":"retry"}}', barrier))
            assert barrier.get(timeout=10)
            forget(client, identity, 'between-posts')
            assert requests.empty(), 'mutation must finish before retry POST'
        else:
            forget(client, identity, 'between-posts')
            if when == 'tool':
                answer(replies, {'name': 'fs_list', 'arguments': json.dumps({'path': '.'})})
            else:
                error = {'error': {'message': 'Context length exceeded', 'code': 'context_length_exceeded'}}
                replies.put((400, 'application/json', json.dumps(error)))
        followup = next_request(requests, replies)
        if when == 'overflow' and 'Frozen range of the conversation' in str_contents(followup):
            assert not application_keys(followup)
            answer(replies)
            followup = next_request(requests, replies)
        answer(replies)
        terminal(client)
        contents = str_contents(followup)
        assert 'current multi-block request' in contents
        assert not application_keys(followup) and '近期纪要' not in contents
        assert 'FIRST_UNVERIFIABLE_TEXT' not in contents
        if when in {'tool', 'approval'}:
            assert any(row['role'] == 'tool' for row in followup['messages'])


@pytest.mark.parametrize('previous', ['clear', 'forget'])
def test_c4_proof_survives_natural_retention_then_rejects_later_change(tmp_path, previous):
    from pet.assistant import harness_digest
    from tests.test_harness_client_support import wait_until

    identity = make_identity('session:proof-retention')
    with service(tmp_path, retention=8) as (client, requests, replies):
        client.attach(identity)
        if previous == 'clear':
            assert client.call('history.invalidate', {'identity': wire(client, identity), 'mode': previous})['invalidated']
        else:
            forget(client, identity, 'before')
        send(client, identity, requests, replies, 1, 'PAST_WITNESS ' + '词🙂' * 100)
        initial = block_rows(harness_digest.render(client, identity))
        key = initial[0]['key']
        assert initial[0]['sourceState'] == 'original'
        send(client, identity, requests, replies, 2, 'CURRENT_WITNESS ' + '字𐐀' * 100)
        wait_until(lambda: harness_digest.read_original(client, identity, key) is None, timeout=15)
    with service(tmp_path, retention=8) as (client, requests, replies):
        assert client.attach_recent(identity, limit_events=4) > 0
        block = harness_digest.render(client, identity)
        rows = block_rows(block)
        assert {row['sourceState'] for row in rows} == {'original', 'past-retention'}
        contents = send(client, identity, requests, replies, 3, 'user verbatim [c4-excerpts-v1] marker', block)
        assert 'user verbatim [c4-excerpts-v1] marker' in contents
        sent = {row['key'] for row in block_rows(contents)}
        retained = {row['key'] for row in rows if row['sourceState'] == 'past-retention'}
        # 18i withholds the row whose source the request already replays as ordinary
        # history; the past-retention row is the one whose proof must survive.
        assert sent == retained
        original = {row['key'] for row in rows if row['sourceState'] == 'original'}
        assert original and not (original & sent)
        forget(client, identity, 'after')
        rejected = send(client, identity, requests, replies, 4, 'user request after change', block)
        assert '【近期纪要：日／周／月】' not in rejected
        assert not any(row['text'] in rejected for row in rows)
