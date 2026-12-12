"""真实 Harness：来源原件被 H 自己读出不符时，否决只针对那一行，并跨自然留存保留。

本文件不把 P 的本地失败当成证据。每一条持久否决都必须来自 H 对**仍在册**、
**已验证** `userTextRef` 的有界读取，且必须能跨 prune、跨进程重开继续生效；
健康的同伴、合法的 past-retention、clear 后的新事件都必须照常发送。

**块里的行必须真的不在普通历史里（2026-12-06，batch 18l）。**
`drop_rows_already_in_history` 是权威之上的展示规则：原文已经随普通历史重放时，再发一遍
摘录只是让模型读两遍同样的字节。旧用例用"发过一条超过 96 字的原话，下一轮再把它的摘录塞进
块"来观察 A/B，而那一轮请求里原文本来就在历史中（UI 轮次重放成
`背景 + [current request] + 原话`），于是 18i 的去重把整块丢掉、`keys_in(frame) == []`。
那不是产品缺陷：把这类行改判成"应该发出"等于让模型重复读到同一段原文。所以这里改用两种
**真实**前提：

* 健康同伴用产品自己的留存清理**自然过留存**（原文真的离开窗口，只剩权威当年签的凭证）；
* 需要读字节的坏行留在册——它本来就该 Deny 或 Unavailable，与去重无关。

"临时 I/O 可恢复"必须在出站帧上可观察，而注册中的行在恢复后会被去重正确挡下（它的原话
就在历史里）。因此那几条用例把**历史那一份副本**也挪走：H 重放一条用户消息读的是
`contentRef`，复核 C4 行读的是 `userTextRef`；对带过派生块的那一轮，两者是两个 blob
（前者是真实 wire 文本：背景 + 块 + 本轮请求，后者只是原话）。`contentRef` 缺失时请求里只
剩"读不回来"的提示，摘录成为这段原文的唯一副本——这正是 C4 存在的理由；帧里能直接看到那句
提示，恢复后的重试也就能在块里重新看到该行。

提交边界的两件事由 `crates/pet-store/tests/c4_source_revocation.rs` 的 failpoint 与重开测试
钉住（进程内的 writer 事务在提交前对外不可见；已提交的否决在重开后仍在）。本文件只走真实
stdio RPC 与真实 loopback POST。
"""
import json
import sqlite3
from contextlib import closing, contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from queue import Empty, Queue
from threading import Thread

from pet.assistant import harness_context, harness_digest
from pet.harness_client import HarnessClient, Submission
from tests.test_harness_client_support import (
    child_env,
    drain_until,
    isolated,
    make_identity,
    wait_until,
)

TAG = '[c4-excerpts-v1]'
KIND = 'c4_source_original_mismatch_v1'
WORKSPACE = 'workspace:c4'
UNREADABLE = 'could not be read back'

# 超过 96 字的正文会被权威截成「前 96 字 + …」：块里发的是一个**摘录**，不是整条消息，
# 所以它既不会在整段历史里逐字命中，也正因为如此才需要按"这条消息的摘录是否正是这一行"判重。
ALPHA = 'ALPHA_ORIGINAL_WITNESS ' + '甲' * 90
BETA = 'BETA_ORIGINAL_WITNESS ' + '乙' * 90


# ---------------------------------------------------------------------------
# 真实 loopback provider（只在本机回环上，无外部端点）
# ---------------------------------------------------------------------------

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


def answer(replies):
    delta = {'content': 'ack'}
    row = {'id': 'chatcmpl-c4', 'object': 'chat.completion.chunk', 'model': 'fixture'}
    chunk = dict(row, choices=[{'index': 0, 'delta': delta, 'finish_reason': None}])
    finish = dict(row, choices=[{'index': 0, 'delta': {}, 'finish_reason': 'stop'}])
    replies.put((200, 'text/event-stream',
                 f'data: {json.dumps(chunk)}\n\ndata: {json.dumps(finish)}\n\ndata: [DONE]\n\n'))


@contextmanager
def service(tmp_path, *, retention=None):
    workspace = tmp_path / 'workspace'
    workspace.mkdir(exist_ok=True)
    extra = [] if retention is None else ['--retention-events', str(retention)]
    with isolated(tmp_path), endpoint() as (base, requests, replies), HarnessClient.open_stdio(
            str(store_path(tmp_path)), env=child_env(tmp_path), approval='allow',
            workspace=str(workspace), extra_args=['--workspace-id', WORKSPACE,
                        '--provider', 'openai', '--base-url', base, '--model', 'fixture',
                        '--auth-mode', 'none', '--test-tools', '--context-window', '131072',
                        '--max-output-tokens', '4096', *extra]) as client:
        yield client, requests, replies


def store_path(tmp_path):
    return Path(tmp_path) / 'store'


def wire(client, identity):
    return identity.to_wire(instance_id=client.instance_id, instance_epoch=client.instance_epoch)


def submit(client, identity, number, text, excerpt=''):
    context = harness_context.build({}, user_text=text, original_user_text=text)
    if excerpt:
        from unittest.mock import patch

        class Adapter:
            def client(self):
                return client

            def identity(self, _session):
                return identity

        with patch('pet.assistant.harness_digest.render', return_value=excerpt):
            context = harness_context.with_history_memory(context, {}, Adapter(), identity.session_id)
    return client.submit(Submission(identity, f'submission:retention-{number}',
                                    harness_context.payload_for(context)))


def terminal(client):
    return drain_until(client, lambda row: getattr(row, 'category', '') == 'turn_terminal',
                       timeout=25)[-1]


def terminal_of(client, turn):
    """这一个回合的终态；按 turnId 匹配，不会被此前排队/重放的终态顶替。"""
    def matches(row):
        if getattr(row, 'category', '') != 'turn_terminal':
            return False
        found = str(row.envelope['payload'].get('turnId') or '')
        # 受理回执没有 turnId 的形态下只能按顺序取；本文件在这种形态下没有重放事件。
        return not turn or found == turn

    return drain_until(client, matches, timeout=25)[-1]


def send(client, identity, requests, replies, number, text, block=''):
    """提交一回合、应答模型帧，返回承载本轮正文的真实请求。"""
    def last_terminal():
        sessions = client.list_all_sessions()
        return sessions[0].terminal_turn_id if sessions else ''

    def settled(before):
        turn = last_terminal()
        return bool(turn) and turn != before

    before = last_terminal()
    result = submit(client, identity, number, text, block)
    turn = result.turn_id
    frames = []
    while True:
        try:
            frame = requests.get(timeout=20)
        except Empty:
            raise AssertionError('the turn asked for no model call') from None
        frames.append(frame)
        answer(replies)
        try:
            wait_until(lambda: settled(before), timeout=6)
        except AssertionError:
            continue
        terminal_of(client, turn)
        carrying = [frame for frame in frames if text in str_contents(frame)]
        chosen = carrying[-1] if carrying else frames[-1]
        return str_contents(chosen), chosen


def next_carrying(requests, replies, text, timeout=25):
    """等承载本轮正文的那一帧。

    重开时留存窗口在前面留下一个洞，装配会先要求一次纪要请求（`compaction`）；那一帧
    没有本轮活槽，也不是这里要观察的 POST，按普通回合的应答把它答掉。
    """
    while True:
        frame = requests.get(timeout=timeout)
        if text in str_contents(frame):
            return frame
        answer(replies)


# ---------------------------------------------------------------------------
# 帧与行
# ---------------------------------------------------------------------------

def str_contents(frame):
    return '\n'.join(row['content'] for row in frame['messages']
                     if row['role'] == 'user' and isinstance(row['content'], str))


def block_rows(block):
    return json.loads(block.split(TAG, 1)[1].split('\n', 1)[0])


def rows_of(block):
    return block_rows(block) if block and TAG in block else []


def replace_rows(block, rows):
    prefix, suffix = block.split(TAG, 1)
    _, newline, tail = suffix.partition('\n')
    return prefix + TAG + json.dumps(rows, ensure_ascii=False, separators=(',', ':')) + newline + tail


def rows_in(frame):
    text = str_contents(frame)
    if TAG not in text:
        return []
    return json.loads(text.split(TAG, 1)[1].split('\n', 1)[0])


def keys_in(frame):
    return [row['key'] for row in rows_in(frame)]


def with_state(row, state):
    """块里的行要按"这一轮它是什么状态"重写：过留存的行只能以 past-retention 出现。"""
    return dict(row, sourceState=state)


# ---------------------------------------------------------------------------
# 真实 store 的只读观察
# ---------------------------------------------------------------------------

def store_root(client):
    return Path(client.hello.instance_facts.store_root)


def read_db(root):
    return sqlite3.connect((Path(root) / 'harness.sqlite3').as_uri() + '?mode=ro',
                           uri=True, timeout=0.2)


def revocation_rows(root):
    with closing(read_db(root)) as db:
        return [row[0] for row in db.execute(
            "SELECT json_extract(detail,'$.sourceRowId') FROM recovery_audit "
            "WHERE kind=? ORDER BY audit_id", (KIND,))]


def event_row(root, event):
    with closing(read_db(root)) as db:
        row = db.execute('SELECT row_id FROM events WHERE event_id=?', (event,)).fetchone()
    return None if row is None else row[0]


def event_sequence(root, event):
    with closing(read_db(root)) as db:
        row = db.execute('SELECT sequence FROM events WHERE event_id=?', (event,)).fetchone()
    assert row is not None, event
    return row[0]


def retention_floor(root, session):
    with closing(read_db(root)) as db:
        row = db.execute(
            'SELECT COALESCE(MAX(floor_sequence),0) FROM retention_floors WHERE session_id=?',
            (session,)).fetchone()
    return 0 if row is None else row[0]


def payload_ref(root, event, field):
    with closing(read_db(root)) as db:
        row = db.execute(
            f"SELECT json_extract(envelope,'$.payload.{field}.digest') FROM events "
            "WHERE event_id=?", (event,)).fetchone()
    assert row is not None and isinstance(row[0], str), (event, field)
    return row[0]


def user_text_digest(root, event):
    """复核读的那一份原文。"""
    return payload_ref(root, event, 'userTextRef')


def replay_text_digest(root, event):
    """普通历史重放读的那一份正文；与 `userTextRef` 是两个 blob。"""
    return payload_ref(root, event, 'contentRef')


def blob_file(root, digest):
    hexdigest = digest.split(':', 1)[1]
    return Path(root) / 'blobs' / 'sha256' / hexdigest[:2] / hexdigest


def corrupt(root, digest):
    path = blob_file(root, digest)
    raw = path.read_bytes()
    path.write_bytes(bytes([raw[0] ^ 0x01]) + raw[1:])


def restore(root, digest, text):
    blob_file(root, digest).write_bytes(text.encode())


def row_for(rows, prefix):
    found = [row for row in rows if row['text'].startswith(prefix)]
    assert len(found) == 1, (prefix, rows)
    return found[0]


def keep_from(root, identity, sequence):
    """`--retention-events` 的计数口径：从 `sequence` 起（含）还该留下几条已发布事件。"""
    with closing(read_db(root)) as db:
        count = db.execute(
            'SELECT COUNT(*) FROM events WHERE session_id=? AND branch_id=? AND sequence>=? '
            'AND published_at IS NOT NULL',
            (identity.session_id, identity.branch_id, sequence)).fetchone()[0]
    assert count >= 1, (sequence, count)
    return count


def prune_naturally(tmp_path, identity, *, keep_from_sequence=None, keep_newest=1):
    """让产品自己的开库清理真的执行一次，然后关掉窗口。

    floor 是持久事实：下一次不带窗口开库不会再把已过留存的行读回历史，也不会继续清理。
    `keep_from_sequence` 表示"这一条及其之后留下"；否则只留最新 `keep_newest` 条。
    """
    root = store_path(tmp_path)
    count = (keep_from(root, identity, keep_from_sequence)
             if keep_from_sequence is not None else keep_newest)
    assert count >= 1, count
    with service(tmp_path, retention=count):
        pass


def open_window(client, identity):
    """重开后的会话：只订阅活事件；历史由服务端自己的窗口决定。"""
    assert client.attach_recent(identity, limit_events=8) > 0


def break_original(root, client, identity, row):
    """把一行仍在册的原文改成坏字节，并等权威把它记成一条持久否决。"""
    corrupt(root, user_text_digest(root, row['key']))
    damaged = harness_digest.render(client, identity)
    assert row['key'] not in [entry['key'] for entry in rows_of(damaged)], \
        'P must drop a row it cannot read locally'
    wanted = event_row(root, row['key'])
    wait_until(lambda: revocation_rows(root) == [wanted], timeout=15)
    return wanted


# ---------------------------------------------------------------------------
# 反例
# ---------------------------------------------------------------------------

def test_a_broken_registered_original_is_refused_once_and_never_sent(tmp_path):
    identity = make_identity('session:revoke-once')
    with service(tmp_path) as (client, requests, replies):
        client.attach(identity)
        send(client, identity, requests, replies, 1, BETA)
        send(client, identity, requests, replies, 2, ALPHA)
        intact = harness_digest.render(client, identity)
        rows = block_rows(intact)
        alpha = row_for(rows, 'ALPHA_ORIGINAL_WITNESS')
        beta = row_for(rows, 'BETA_ORIGINAL_WITNESS')
        root = store_root(client)
        digest = user_text_digest(root, alpha['key'])
        alpha_row = break_original(root, client, identity, alpha)
        alpha_sequence = event_sequence(root, alpha['key'])

    # 同伴自然过留存：原文真的离开普通历史，只剩当年签下的凭证；坏的 A 仍在册。
    prune_naturally(tmp_path, identity, keep_from_sequence=alpha_sequence)
    with service(tmp_path) as (client, requests, replies):
        open_window(client, identity)
        root = store_root(client)
        assert event_row(root, beta['key']) is None, 'the peer really left the ordinary window'
        assert event_row(root, alpha['key']) is not None, 'the broken source stays registered'
        assert retention_floor(root, identity.session_id) < alpha_sequence

        # 发送观察点：同一份（仍能通过 HMAC 的）proof 标成 original 也不能发出。
        proposal = replace_rows(intact, [alpha, with_state(beta, 'past-retention')])
        contents, frame = send(client, identity, requests, replies, 3,
                               'CURRENT_REQUEST_AFTER_DAMAGE', proposal)
        assert alpha['key'] not in keys_in(frame)
        assert beta['key'] in keys_in(frame), 'a source the window dropped is the block’s job'
        assert revocation_rows(root) == [alpha_row], 'a second observation must not add a row'

        # 修复原文件不撤销已提交的来源否决，也不让它重新签发。
        restore(root, digest, ALPHA)
        contents, frame = send(client, identity, requests, replies, 4,
                               'CURRENT_REQUEST_AFTER_REPAIR', proposal)
        assert alpha['key'] not in keys_in(frame)
        assert beta['key'] in keys_in(frame)
        assert revocation_rows(root) == [alpha_row]
        after = harness_digest.render(client, identity)
        assert alpha['key'] not in [row['key'] for row in rows_of(after)]


def test_a_revoked_source_stays_refused_across_natural_prune_while_its_peer_sends(tmp_path):
    identity = make_identity('session:prune-revoked')
    with service(tmp_path) as (client, requests, replies):
        client.attach(identity)
        send(client, identity, requests, replies, 1, BETA)
        send(client, identity, requests, replies, 2, ALPHA)
        intact = harness_digest.render(client, identity)
        rows = block_rows(intact)
        alpha = row_for(rows, 'ALPHA_ORIGINAL_WITNESS')
        beta = row_for(rows, 'BETA_ORIGINAL_WITNESS')
        root = store_root(client)
        alpha_sequence = event_sequence(root, alpha['key'])
        alpha_row = break_original(root, client, identity, alpha)

    # 同一个 store，重开时用更小的自然窗口：由真实 prune 使 A、B 的 events 行都消失。
    prune_naturally(tmp_path, identity, keep_newest=1)
    with service(tmp_path) as (client, requests, replies):
        open_window(client, identity)
        root = store_root(client)
        wait_until(lambda: event_row(root, alpha['key']) is None, timeout=15)
        assert event_row(root, beta['key']) is None, 'the peer left the window too'
        assert retention_floor(root, identity.session_id) >= alpha_sequence
        assert revocation_rows(root) == [alpha_row], 'a committed refusal is not history'

        rendered = harness_digest.render(client, identity)
        proposed = [row['key'] for row in rows_of(rendered)]
        assert alpha['key'] not in proposed, 'P drops the source the authority names as refused'
        assert beta['key'] in proposed, 'the cached past-retention peer still reaches the proposal'

        # A 已被否决；B 留作“合法 retained 仍可发”的正对照。
        block = replace_rows(intact, [with_state(alpha, 'past-retention'),
                                      with_state(beta, 'past-retention')])
        contents, frame = send(client, identity, requests, replies, 3,
                               'CURRENT_REQUEST_AFTER_PRUNE', block)
        assert alpha['key'] not in keys_in(frame), 'a pruned, revoked source must not come back'
        assert beta['key'] in keys_in(frame), 'a legitimately retained peer must still send'
        assert revocation_rows(root) == [alpha_row]


def test_temporary_io_withholds_one_row_and_recovers_inside_the_same_turn(tmp_path):
    identity = make_identity('session:transient-io')
    with service(tmp_path) as (client, requests, replies):
        client.attach(identity)
        send(client, identity, requests, replies, 1, BETA)
        # 第二条原话带着当时的派生块：它的历史副本是真实 wire 文本（块 + 请求），
        # 与复核读的原话是两个 blob——恢复才可能在出站帧上被观察到。
        send(client, identity, requests, replies, 2, ALPHA, harness_digest.render(client, identity))
        intact = harness_digest.render(client, identity)
        rows = block_rows(intact)
        alpha = row_for(rows, 'ALPHA_ORIGINAL_WITNESS')
        beta = row_for(rows, 'BETA_ORIGINAL_WITNESS')
        root = store_root(client)
        alpha_sequence = event_sequence(root, alpha['key'])

    prune_naturally(tmp_path, identity, keep_from_sequence=alpha_sequence)
    with service(tmp_path) as (client, requests, replies):
        open_window(client, identity)
        root = store_root(client)
        assert event_row(root, beta['key']) is None
        assert user_text_digest(root, alpha['key']) != replay_text_digest(root, alpha['key']), \
            'a turn that carried a block is replayed as its wire text, not as the bare original'
        origin = blob_file(root, user_text_digest(root, alpha['key']))
        replay = blob_file(root, replay_text_digest(root, alpha['key']))
        replay_away = replay.with_suffix('.history-away')
        replay.rename(replay_away)
        away = origin.with_suffix('.away')
        origin.rename(away)
        try:
            block = replace_rows(intact, [alpha, with_state(beta, 'past-retention')])
            result = submit(client, identity, 3, 'CURRENT_REQUEST_RECOVERS', block)
            first = next_carrying(requests, replies, 'CURRENT_REQUEST_RECOVERS')
            assert UNREADABLE in str_contents(first), \
                'the history copy is what the replay would have shown; the block is the only copy'
            assert alpha['key'] not in keys_in(first) and beta['key'] in keys_in(first)
            assert revocation_rows(root) == [], 'a transient I/O failure is not evidence'

            # 同一回合、同一次 exchange：恢复之后的重试必须重新看到这一行。
            origin.parent.mkdir(parents=True, exist_ok=True)
            away.rename(origin)
            barrier = Queue()
            replies.put((500, 'application/json',
                         '{"error":{"message":"retry"}}', barrier))
            assert barrier.get(timeout=10)
            second = requests.get(timeout=25)
            assert alpha['key'] in keys_in(second), 'the retry re-reads the recovered bytes'
            assert beta['key'] in keys_in(second)
            answer(replies)
            assert terminal_of(client, result.turn_id).envelope['payload']['terminalState'] == 'delivered_unverified'
            assert revocation_rows(root) == []
        finally:
            if away.exists():
                away.rename(origin)
            if replay_away.exists():
                replay_away.rename(replay)


def test_a_single_unavailable_row_recovers_inside_the_same_turn(tmp_path):
    """整块没有可发行时，映射也不能丢：同一次 exchange 的重试要能重新审到 A。"""
    identity = make_identity('session:transient-single')
    with service(tmp_path) as (client, requests, replies):
        client.attach(identity)
        send(client, identity, requests, replies, 1, BETA)
        send(client, identity, requests, replies, 2, ALPHA, harness_digest.render(client, identity))
        intact = harness_digest.render(client, identity)
        alpha = row_for(block_rows(intact), 'ALPHA_ORIGINAL_WITNESS')
        root = store_root(client)
        assert user_text_digest(root, alpha['key']) != replay_text_digest(root, alpha['key']), \
            'a turn that carried a block is replayed as its wire text, not as the bare original'
        origin = blob_file(root, user_text_digest(root, alpha['key']))
        replay = blob_file(root, replay_text_digest(root, alpha['key']))
        replay_away = replay.with_suffix('.single-history-away')
        replay.rename(replay_away)
        away = origin.with_suffix('.single-away')
        origin.rename(away)
        try:
            result = submit(client, identity, 3, 'CURRENT_REQUEST_SINGLE', replace_rows(intact, [alpha]))
            first = next_carrying(requests, replies, 'CURRENT_REQUEST_SINGLE')
            assert keys_in(first) == [], 'no unverified row is sent when it is the only row'
            assert 'CURRENT_REQUEST_SINGLE' in str_contents(first)
            assert UNREADABLE in str_contents(first)
            assert revocation_rows(root) == [], 'a transient I/O failure is not evidence'

            away.rename(origin)
            barrier = Queue()
            replies.put((500, 'application/json',
                         '{"error":{"message":"retry"}}', barrier))
            assert barrier.get(timeout=10)
            second = requests.get(timeout=25)
            assert alpha['key'] in keys_in(second)
            answer(replies)
            assert terminal_of(client, result.turn_id).envelope['payload']['terminalState'] == 'delivered_unverified'
            assert revocation_rows(root) == []
        finally:
            if away.exists():
                away.rename(origin)
            if replay_away.exists():
                replay_away.rename(replay)


def test_forged_altered_and_transplanted_rows_never_write_a_refusal(tmp_path):
    identity = make_identity('session:forged')
    with service(tmp_path) as (client, requests, replies):
        client.attach(identity)
        send(client, identity, requests, replies, 1, BETA)
        send(client, identity, requests, replies, 2, ALPHA)
        intact = harness_digest.render(client, identity)
        rows = block_rows(intact)
        alpha = row_for(rows, 'ALPHA_ORIGINAL_WITNESS')
        beta = row_for(rows, 'BETA_ORIGINAL_WITNESS')
        root = store_root(client)
        alpha_row = event_row(root, alpha['key'])
        alpha_sequence = event_sequence(root, alpha['key'])

    prune_naturally(tmp_path, identity, keep_from_sequence=alpha_sequence)
    with service(tmp_path) as (client, requests, replies):
        open_window(client, identity)
        root = store_root(client)
        assert event_row(root, beta['key']) is None
        # The source really is damaged; only a valid proof may turn that into a refusal.
        corrupt(root, user_text_digest(root, alpha['key']))

        proof = alpha['sourceProof']
        forged = dict(alpha, sourceProof=proof[:-1] + ('1' if proof[-1] != '1' else '0'))
        altered = dict(alpha, text=alpha['text'] + ' changed')
        transplanted = dict(alpha, sourceProof=beta['sourceProof'])
        peer = with_state(beta, 'past-retention')
        for number, bad in enumerate([forged, altered, transplanted], start=3):
            block = replace_rows(intact, [bad, peer])
            contents, frame = send(client, identity, requests, replies, number, 'CURRENT_REQUEST', block)
            assert alpha['key'] not in keys_in(frame)
            assert beta['key'] in keys_in(frame)
            assert revocation_rows(root) == [], 'input alone never manufactures a refusal'

        # The same damage, now with the genuine proof, is the one thing that may write.
        contents, frame = send(client, identity, requests, replies, 9, 'CURRENT_REQUEST',
                               replace_rows(intact, [alpha, peer]))
        assert alpha['key'] not in keys_in(frame)
        assert beta['key'] in keys_in(frame)
        wait_until(lambda: revocation_rows(root) == [alpha_row], timeout=15)


def test_the_same_text_on_a_new_row_is_not_tainted_by_an_older_refusal(tmp_path):
    identity = make_identity('session:same-text')
    with service(tmp_path) as (client, requests, replies):
        client.attach(identity)
        send(client, identity, requests, replies, 1, ALPHA)
        intact = harness_digest.render(client, identity)
        rows = block_rows(intact)
        alpha = row_for(rows, 'ALPHA_ORIGINAL_WITNESS')
        root = store_root(client)
        digest = user_text_digest(root, alpha['key'])
        alpha_row = break_original(root, client, identity, alpha)
        restore(root, digest, ALPHA)

        # 当前正文用同一段文字会创建**新事件**；旧 row 的行不能跟着进去。
        contents, frame = send(client, identity, requests, replies, 2, ALPHA,
                               replace_rows(intact, [alpha]))
        assert alpha['key'] not in keys_in(frame)
        assert ALPHA in contents, 'the current request text must survive the withdrawn block'
        assert revocation_rows(root) == [alpha_row]

        # 同一段正文的新事件是新的 row，不继承旧 row 的否决。它自己的原话就在普通历史里
        # （本轮这一条），所以按去重规则**不该**再进块——进不进块由"是否已在历史中"判定。
        fresh = harness_digest.render(client, identity)
        fresh_rows = [row for row in rows_of(fresh) if row['text'] == alpha['text']]
        assert fresh_rows and fresh_rows[0]['key'] != alpha['key']
        contents, frame = send(client, identity, requests, replies, 3, 'CURRENT_REQUEST',
                               replace_rows(fresh, fresh_rows))
        assert fresh_rows[0]['key'] not in keys_in(frame), 'the new row is already replayed'
        assert ALPHA in contents, 'the original text still reaches the model as history'
        assert alpha['key'] not in keys_in(frame)
        assert revocation_rows(root) == [alpha_row]

    # 真正可验证的场景：整段历史自然过留存之后，同文的新事件仍然可发，旧的否决不连坐。
    prune_naturally(tmp_path, identity, keep_newest=1)
    with service(tmp_path) as (client, requests, replies):
        open_window(client, identity)
        root = store_root(client)
        wait_until(lambda: event_row(root, fresh_rows[0]['key']) is None, timeout=15)
        assert revocation_rows(root) == [alpha_row]
        block = replace_rows(intact, [with_state(alpha, 'past-retention'),
                                      with_state(fresh_rows[0], 'past-retention')])
        contents, frame = send(client, identity, requests, replies, 4, 'CURRENT_REQUEST', block)
        assert fresh_rows[0]['key'] in keys_in(frame), 'same text, new row, delivered'
        assert alpha['key'] not in keys_in(frame), 'the refusal follows the old row, not the text'
        assert revocation_rows(root) == [alpha_row]


def test_clear_removes_only_the_refusals_its_floor_really_passed(tmp_path):
    identity = make_identity('session:clear-revoked')
    with service(tmp_path) as (client, requests, replies):
        client.attach(identity)
        send(client, identity, requests, replies, 1, ALPHA)
        intact = harness_digest.render(client, identity)
        alpha = row_for(block_rows(intact), 'ALPHA_ORIGINAL_WITNESS')
        root = store_root(client)
        digest = user_text_digest(root, alpha['key'])
        break_original(root, client, identity, alpha)

        assert client.call('history.invalidate',
                           {'identity': wire(client, identity), 'mode': 'clear'})['invalidated']
        # 清空 watermark 覆盖了这一行，持久否决可以清理；旧 proof 也随历史边界一起作废。
        assert revocation_rows(root) == []

        restore(root, digest, ALPHA)
        old_proof_block = replace_rows(intact, [alpha])
        contents, frame = send(client, identity, requests, replies, 2,
                               'CURRENT_REQUEST_AFTER_CLEAR', old_proof_block)
        assert alpha['key'] not in keys_in(frame), \
            'the boundary the proof was signed against moved; the deleted audit row is not what excludes it'

        # clear 之后的新事件（同文、同 digest、不同 row）：原话就在历史里，按去重规则不进块。
        send(client, identity, requests, replies, 3, ALPHA)
        fresh = harness_digest.render(client, identity)
        fresh_rows = [row for row in rows_of(fresh) if row['text'] == alpha['text']]
        assert fresh_rows and fresh_rows[0]['key'] != alpha['key']
        contents, frame = send(client, identity, requests, replies, 4, 'CURRENT_REQUEST',
                               replace_rows(fresh, fresh_rows))
        assert fresh_rows[0]['key'] not in keys_in(frame), 'the new row is already replayed'
        assert ALPHA in contents
        assert revocation_rows(root) == []

    # 真正可验证的场景：clear 之后的新事件过留存后照常可签可发，且不复活已作废的旧 proof。
    prune_naturally(tmp_path, identity, keep_newest=1)
    with service(tmp_path) as (client, requests, replies):
        open_window(client, identity)
        root = store_root(client)
        wait_until(lambda: event_row(root, fresh_rows[0]['key']) is None, timeout=15)
        block = replace_rows(intact, [with_state(alpha, 'past-retention'),
                                      with_state(fresh_rows[0], 'past-retention')])
        contents, frame = send(client, identity, requests, replies, 5, 'CURRENT_REQUEST', block)
        assert fresh_rows[0]['key'] in keys_in(frame), 'the event after clear is still signable'
        assert alpha['key'] not in keys_in(frame), 'the proof from before clear never becomes usable'
        assert revocation_rows(root) == []


def test_a_missing_file_is_not_evidence_and_the_healthy_peer_keeps_sending(tmp_path):
    identity = make_identity('session:missing-file')
    with service(tmp_path) as (client, requests, replies):
        client.attach(identity)
        send(client, identity, requests, replies, 1, BETA)
        send(client, identity, requests, replies, 2, ALPHA, harness_digest.render(client, identity))
        intact = harness_digest.render(client, identity)
        rows = block_rows(intact)
        alpha = row_for(rows, 'ALPHA_ORIGINAL_WITNESS')
        beta = row_for(rows, 'BETA_ORIGINAL_WITNESS')
        root = store_root(client)
        alpha_sequence = event_sequence(root, alpha['key'])

    prune_naturally(tmp_path, identity, keep_from_sequence=alpha_sequence)
    with service(tmp_path) as (client, requests, replies):
        open_window(client, identity)
        root = store_root(client)
        assert event_row(root, beta['key']) is None
        assert user_text_digest(root, alpha['key']) != replay_text_digest(root, alpha['key']), \
            'a turn that carried a block is replayed as its wire text, not as the bare original'
        origin = blob_file(root, user_text_digest(root, alpha['key']))
        replay = blob_file(root, replay_text_digest(root, alpha['key']))
        replay_away = replay.with_suffix('.history-away')
        replay.rename(replay_away)
        away = origin.with_suffix('.missing')
        origin.rename(away)
        block = replace_rows(intact, [alpha, with_state(beta, 'past-retention')])
        try:
            contents, frame = send(client, identity, requests, replies, 3, 'CURRENT_REQUEST', block)
            assert UNREADABLE in contents
            assert alpha['key'] not in keys_in(frame) and beta['key'] in keys_in(frame)
            assert revocation_rows(root) == []
        finally:
            away.rename(origin)
        contents, frame = send(client, identity, requests, replies, 4, 'CURRENT_REQUEST', block)
        assert alpha['key'] in keys_in(frame) and beta['key'] in keys_in(frame)
        assert revocation_rows(root) == []
        replay_away.rename(replay)
