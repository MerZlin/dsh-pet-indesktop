"""每一次真实 POST 都要过复核：底层 307/308 不得绕过它（18e B2）。

四条协议各有一对双端 loopback 门（307 与 308）：

1. 首帧合法——真实 POST 带着刚复核过的摘录行；
2. 权威失效（一条无关事实先加再忘，凭证随之作废）；
3. 端点这时才回 307/308，要求把**同一份正文**送到第二个地址。

断言是"第二帧不得未经复核发出"：重定向地址一帧都没有收到，本轮真实 POST 恰好一次，
回合以本地可见的拒绝结束（而不是悄悄把失效正文再发一遍）。随后同一会话再发一回合，
用的是同一份失效摘录：复核生效后失效行消失、用户当前正文保留——证明被拒的是那一行，
不是整段请求。

对照组是"工厂装了 hook 但这次请求没有 live 摘录"：同一 307 照旧被跟随，重定向地址收到
的正文与首帧逐字节相同。既有重定向策略没有被全局关掉。

不在这里测的两件事，及其理由（都在 `crates/pet-providers/tests/post_boundaries.rs`）：

* **无 hook** 的适配器只存在于直接构造的场景，Harness CLI 走工厂、四个协议都会装 hook；
* **本地编码失败（I2）** 在这条夹具路径上不可达：本夹具新建隔离 store，只接受本协议的
  正常 SSE 响应并由它回填历史，所以进不去一份目标协议无法表达的既存参数（Anthropic 的
  非对象 `input` 落成空串后按 `{}` 处理，Chat 的 `call_arguments` 拒绝非对象，Gemini 的
  `functionCall.args` 非对象直接判协议故障）。这只证明**这条新建隔离 store 的夹具路径**
  不可达，不证明所有 CLI 输入、所有既存/导入/换协议的历史都不可达——那需要另一份证据。
  该语义（零 POST、`stage=None`、`attempts=0`、预算优先序不变）由 Rust 侧对真实 loopback
  的计数门钉住，不靠本文件的间接推断。

本文件另有一处只用同一 exchange 的两次 attempt 才能观察的事实：hook 在每个真实 POST 之前
重读一次权威，所以第一次带行、第二次因撤回而不带行时，**下一次 attempt** 的正文与重定向
策略都必须跟着变。那是生产 hook 的回归，不是"再来一个回合"能替代的，见
`test_a_retry_that_lost_its_last_block_updates_the_body_and_follows_redirects`。

18i 的展示去重会让"来源已在普通历史"的行不再出现在 C4 块里。要让首帧真的带行，来源必须
已经离开历史窗口而权威签发的 proof 仍在缓存里；`retained_block` 用产品自己的留存清理制造
这个状态，不伪造 `past-retention` 行或 proof。
"""
import json
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from queue import Queue
from threading import Thread

import pytest
from c4_retained_source import cache_original, leave_history, rows_or_fail
from pet.assistant import harness_context, harness_digest
from pet.harness_client import HarnessClient, HarnessTimeout, Submission
from tests.test_harness_client_support import child_env, isolated, make_identity

TAG = '[c4-excerpts-v1]'
#: The fixed opening of the product's compaction-summary request.
SUMMARY_MARKER = 'You are compacting earlier turns of the same task'
#: A summary a model could really have written; `unfinished` is the only required key.
SUMMARY = '{"unfinished":[],"facts":[],"decisions":[]}'
#: 端点要求转到的第二个地址（同源）：跟随重定向的可观察后果就是这里多一帧。
REDIRECTED = '/v1/replayed'
#: 每个协议在请求行里的标记，用来确认"这一帧是本协议的真实请求"。
ROUTES = {
    'openai': '/chat/completions',
    'anthropic': '/messages',
    'gemini': ':streamGenerateContent',
    'responses': '/responses',
}
SEED = 'REDIRECT_SEED_WITNESS ' + '背景事实。' * 105
CURRENT = 'CURRENT_VERBATIM_REQUEST 保留'
LATER = 'LATER_VERBATIM_REQUEST 保留'


# ---------------------------------------------------------------------------
# 一个只走 loopback 的端点：记下每一帧，按脚本答复
# ---------------------------------------------------------------------------

@contextmanager
def endpoint(protocol):
    posts = Queue()
    redirected = Queue()
    replies = Queue()
    # Compaction requests are real model calls, but never the target POST. They are kept
    # apart from `posts` so no assertion can mistake one for the turn's own request.
    compactions = Queue()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            # 原字节与解析结果一起留下：结构断言读解析结果，逐字节相等的断言读 socket 上
            # 收到的这一份，后者才是"同一个正文被再发一次"的证据。
            raw = self.rfile.read(int(self.headers['Content-Length']))
            frame = json.loads(raw)
            if SUMMARY_MARKER in texts(frame):
                compactions.put((self.path, raw, frame))
                self.reply(200, 'text/event-stream', answer_sse(protocol, SUMMARY))
                return
            if self.path.startswith(REDIRECTED):
                # 重定向目标只记录、只拒绝：它是"多出来的那一帧"的证人，不是另一个端点。
                # 400 是判定类（不重试），所以这一帧不会引出第三帧。
                redirected.put((self.path, raw, frame))
                self.reply(400, 'application/json', '{"error":{"message":"redirect target reached"}}')
                return
            posts.put((self.path, raw, frame))
            status, content_type, body, headers = replies.get(timeout=25)
            self.reply(status, content_type, body, headers)

        def reply(self, status, content_type, text, headers=None):
            data = text.encode()
            self.send_response(status)
            self.send_header('Content-Type', content_type)
            self.send_header('Content-Length', str(len(data)))
            for name, value in (headers or {}).items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(data)
            self.wfile.flush()

        def log_message(self, *_args):
            pass

    with ThreadingHTTPServer(('127.0.0.1', 0), Handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f'http://127.0.0.1:{server.server_port}/v1', posts, redirected, replies
        finally:
            server.shutdown()
            thread.join(5)


def script(replies, status, content_type='text/plain', body='', headers=None):
    replies.put((status, content_type, body, headers or {}))


def answer_sse(protocol, text='ack'):
    if protocol == 'openai':
        chunk = {'id': 'chatcmpl-c4', 'object': 'chat.completion.chunk', 'model': 'fixture',
                 'choices': [{'index': 0, 'delta': {'content': text}, 'finish_reason': None}]}
        finish = {'id': 'chatcmpl-c4', 'object': 'chat.completion.chunk', 'model': 'fixture',
                  'choices': [{'index': 0, 'delta': {}, 'finish_reason': 'stop'}]}
        return (f'data: {json.dumps(chunk)}\n\ndata: {json.dumps(finish)}\n\n'
                'data: [DONE]\n\n')
    if protocol == 'anthropic':
        return '\n'.join([
            'event: message_start',
            'data: {"type":"message_start","message":{"id":"msg_c4","usage":{"input_tokens":40,"output_tokens":1}}}',
            'event: content_block_start',
            'data: {"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}',
            'event: content_block_delta',
            'data: ' + json.dumps({'type': 'content_block_delta', 'index': 0,
                                   'delta': {'type': 'text_delta', 'text': text}}),
            'event: content_block_stop',
            'data: {"type":"content_block_stop","index":0}',
            'event: message_delta',
            'data: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":2}}',
            'event: message_stop',
            'data: {"type":"message_stop"}',
        ]) + '\n\n'
    if protocol == 'gemini':
        chunk = {'candidates': [{'content': {'parts': [{'text': text}], 'role': 'model'},
                                 'finishReason': 'STOP', 'index': 0}],
                 'usageMetadata': {'promptTokenCount': 40, 'candidatesTokenCount': 2,
                                   'totalTokenCount': 42}}
        return f'data: {json.dumps(chunk)}\n\n'
    if protocol == 'responses':
        return '\n'.join([
            'event: response.output_text.delta',
            'data: ' + json.dumps({'type': 'response.output_text.delta', 'output_index': 0,
                                   'delta': text}),
            'event: response.completed',
            'data: {"type":"response.completed","response":{"id":"resp_c4","status":"completed",'
            '"output":[{"type":"message","id":"m_c4","role":"assistant",'
            '"content":[{"type":"output_text","text":' + json.dumps(text) + '}]}],'
            '"usage":{"input_tokens":40,"output_tokens":2,"total_tokens":42}}}',
        ]) + '\n\n'
    raise AssertionError(f'unknown protocol {protocol}')


# ---------------------------------------------------------------------------
# 服务与提交
# ---------------------------------------------------------------------------

@contextmanager
def service(tmp_path, protocol, *, retention=None):
    workspace = tmp_path / 'workspace'
    workspace.mkdir(exist_ok=True)
    extra = [] if retention is None else ['--retention-events', str(retention)]
    # 四条协议都用 bearer + 一条只在本机 loopback 上使用的假密钥：没有真实端点、没有真实凭据。
    env = dict(child_env(tmp_path), DSH_TEST_API_KEY='test-key-for-loopback-only')
    with isolated(tmp_path), endpoint(protocol) as (base, posts, redirected, replies), HarnessClient.open_stdio(
            str(tmp_path / 'store'), env=env, approval='allow', workspace=str(workspace),
            extra_args=['--workspace-id', 'workspace:c4', '--provider', protocol,
                        '--base-url', base, '--model', 'fixture',
                        '--api-key-env', 'DSH_TEST_API_KEY',
                        '--context-window', '131072', '--max-output-tokens', '4096',
                        '--test-tools', *extra]) as client:
        yield client, posts, redirected, replies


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
    return client.submit(Submission(identity, f'submission:boundary-{number}',
                                    harness_context.payload_for(context)))


def terminal(client, timeout=25.0):
    """等到本回合的终态事件：真实总预算，不是"一次静默就当结束"。

    `next_event` 的一次调用只等一小段（静默超过它即抛 `HarnessTimeout`），把那个单次等待
    当成总预算会把"这一小段没有事件"误报成"25 秒内不会再有事件"。这里把静默算作继续等，
    只有整段预算用尽才算失败。
    """
    deadline = time.monotonic() + float(timeout)
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise AssertionError(f'no turn_terminal event within {timeout:g}s')
        try:
            row = client.next_event(timeout=remaining)
        except HarnessTimeout:
            continue
        if getattr(row, 'category', '') == 'turn_terminal':
            return row


def forget(client, identity, label):
    entry = client.call('memory.mutate', {
        'operation': 'add', 'mutationId': f'mutation:add-{label}',
        'draft': {'scope': 'session', 'scopeId': identity.session_id, 'kind': 'fact',
                  'origin': 'explicit_user', 'text': f'temporary scoped fact {label}'}})['entry']
    assert client.call('memory.mutate', {
        'operation': 'forget', 'mutationId': f'mutation:forget-{label}',
        'entryId': entry['id']})['outcome'] == 'applied'


def retained_block(client, identity, posts, replies, protocol, *, label):
    """A live C4 block whose source has really left this session's history window.

    The seed turn is answered normally, then rendered once so the producer caches its
    excerpt and the authority's proof. A later ordinary turn lets retention prune the
    seed row; only then is the block rendered again — as `past-retention` with that same
    proof. Harness re-reads the registered row, finds none, and accepts the proof against
    the retention floor, which is exactly the state a live block needs after 18i.
    """
    submit(client, identity, f'seed-{label}', SEED)
    path, _, frame = posts.get(timeout=20)
    assert ROUTES[protocol] in path, path
    assert SEED in texts(frame)
    script(replies, 200, 'text/event-stream', answer_sse(protocol))
    assert terminal(client).envelope['payload']['terminalState'] == 'delivered_unverified'
    key = cache_original(client, identity, harness_digest.render, label='REDIRECT_SEED_WITNESS')

    # Keep the pressure message within the 96-character excerpt so its row text is
    # the whole message, exactly the substring `background` can exclude.
    pressure_text = f'PRUNE_PRESSURE {label} pressure'

    def pressure(turn):
        submit(client, identity, f'prune-{label}-{turn}', pressure_text)
        path, _, frame = posts.get(timeout=20)
        assert ROUTES[protocol] in path, path
        assert pressure_text in texts(frame)
        script(replies, 200, 'text/event-stream', answer_sse(protocol))
        terminal(client)

    leave_history(client, identity, [key], pressure=pressure,
                  read_original=harness_digest.read_original)
    block = harness_digest.render(client, identity, background=pressure_text)
    rows = rows_or_fail(block)
    assert [row['key'] for row in rows] == [key], block
    assert rows[0]['sourceState'] == 'past-retention', block
    return block, key


# ---------------------------------------------------------------------------
# 从一帧请求里读出正文与摘录行
# ---------------------------------------------------------------------------

def strings(value):
    """一条请求里所有字符串字段，按到达顺序。"""
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from strings(item)


def texts(frame):
    return '\n'.join(strings(frame))


def rows_in(frame):
    """这一帧携带的 C4 行；一帧不带块就是空表（不是断言失败）。"""
    text = texts(frame)
    if TAG not in text:
        return []
    return json.loads(text.split(TAG, 1)[1].split('\n', 1)[0])


def failure_detail(row):
    payload = row.envelope['payload']
    codes = payload.get('reasonCodes') or []
    return ' '.join(str(code.get('detail', '')) for code in codes)


# ---------------------------------------------------------------------------
# B2：被复核过的正文不得由底层重定向再发一次
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('protocol', sorted(ROUTES))
@pytest.mark.parametrize('status', [307, 308])
def test_a_redirect_never_re_sends_a_reviewed_body(tmp_path, protocol, status):
    identity = make_identity(f'session:redirect-{protocol}-{status}')
    with service(tmp_path, protocol, retention=8) as (client, posts, redirected, replies):
        client.attach(identity)

        # 1. 一条可核事实，来自一次普通回合；随后它真的离开历史窗口，但 proof 还在缓存里。
        block, key = retained_block(client, identity, posts, replies, protocol,
                                    label=f'redirect-{protocol}-{status}')

        # 2. 带摘录的一回合：首帧合法，端点要求转到第二个地址。
        submit(client, identity, 2, CURRENT, block)
        path, _, frame = posts.get(timeout=20)
        assert ROUTES[protocol] in path, path
        assert CURRENT in texts(frame)
        assert key in [row['key'] for row in rows_in(frame)]

        # 3. 权威失效之后才放行 307/308：任何跟随都是把刚失效的正文再发一次。
        forget(client, identity, f'redirect-{protocol}-{status}')
        script(replies, status, 'text/plain', '',
               {'Location': REDIRECTED})

        failed = terminal(client)
        assert failed.envelope['payload']['terminalState'] == 'failed'
        detail = failure_detail(failed)
        assert 'redirect' in detail and str(status) in detail, detail

        # 4. 没有第二帧：重定向地址一帧都没有收到，本轮真实 POST 恰好一次。
        assert redirected.empty(), 'a redirect re-sent a body the re-read had just invalidated'
        assert posts.empty(), 'the turn made a second POST nobody re-read'

        # 5. 同一份失效摘录再发一回合：失效行消失，用户当前正文保留。
        submit(client, identity, 3, LATER, block)
        path, _, later = posts.get(timeout=20)
        assert ROUTES[protocol] in path, path
        assert LATER in texts(later)
        assert key not in [row['key'] for row in rows_in(later)]
        script(replies, 200, 'text/event-stream', answer_sse(protocol))
        # 这一回合也要走到终态：只看"帧发出去了"会把一个没跑完的回合当成通过。
        assert terminal(client).envelope['payload']['terminalState'] == 'delivered_unverified'


@pytest.mark.parametrize('protocol', sorted(ROUTES))
def test_a_request_without_a_live_block_keeps_following_redirects(tmp_path, protocol):
    """工厂装了 hook ≠ 这次请求有 live 摘录：没有摘录的请求照旧跟随重定向。"""
    identity = make_identity(f'session:no-block-{protocol}')
    with service(tmp_path, protocol) as (client, posts, redirected, replies):
        client.attach(identity)
        submit(client, identity, 1, 'plain request without any application block')
        path, first_raw, frame = posts.get(timeout=20)
        assert ROUTES[protocol] in path, path
        assert TAG not in texts(frame)

        script(replies, 307, 'text/plain', '', {'Location': REDIRECTED})
        target, replayed_raw, replayed = redirected.get(timeout=20)
        assert target == REDIRECTED
        # 逐字节相同：比较用的是两次 socket 上收到的原字节，解析结果只用于结构断言。
        assert replayed_raw == first_raw, 'the redirect re-sent different bytes'
        assert replayed == frame

        # 重定向目标回 400（判定类，不重试），回合以可见的失败收尾。
        assert terminal(client).envelope['payload']['terminalState'] == 'failed'
        assert posts.empty()


@pytest.mark.parametrize('protocol', sorted(ROUTES))
def test_a_retry_that_lost_its_last_block_updates_the_body_and_follows_redirects(
        tmp_path, protocol):
    """同一 exchange 的两次 attempt：首帧带行，撤回之后的下一次 attempt 不带行。

    这是生产 hook 的回归，不是"再开一个回合"的替代：hook 在每个真实 POST 之前重读一次
    权威，答案是"这一次请求现在带不带 live 内容"。首帧带着刚复核过的行；权威失效后端点
    才回一个**可重试**的答复，于是同一 exchange 的第二次 attempt 在同一个 REFRESH 作用域
    里重读、发现行已撤、把正文改写成不含该行的版本并回答 false——这条路径只能由一次
    exchange 内的两次 attempt 观察到。

    撤回之后的这一帧没有任何 live 内容，所以 307 按默认策略被跟随（重定向收到的是这一帧
    的原字节）；带 live 的那一帧仍由 `test_a_redirect_never_re_sends_a_reviewed_body` 钉住。
    """
    identity = make_identity(f'session:reread-{protocol}')
    with service(tmp_path, protocol, retention=8) as (client, posts, redirected, replies):
        client.attach(identity)

        # 一条可核事实，来自一次普通回合；随后它真的离开历史窗口，但 proof 还在缓存里。
        block, key = retained_block(client, identity, posts, replies, protocol,
                                    label=f'reread-{protocol}')

        # 1. 带摘录的一回合：首帧带着刚复核过的行。
        submit(client, identity, 2, CURRENT, block)
        path, first_raw, first = posts.get(timeout=20)
        assert ROUTES[protocol] in path, path
        assert CURRENT in texts(first)
        assert key in [row['key'] for row in rows_in(first)]

        # 2. 权威失效，然后才放行一个可重试的答复：第二次 attempt 的准备发生在失效之后，
        #    所以它必须已经看不到这一行。`Retry-After: 0` 让重试立即发生。
        forget(client, identity, f'reread-{protocol}')
        script(replies, 503, 'text/plain', '', {'Retry-After': '0'})

        # 3. 同一 exchange 的第二次 attempt：正文照发，撤掉的那一行不再出现。
        path, second_raw, second = posts.get(timeout=20)
        assert ROUTES[protocol] in path, path
        assert CURRENT in texts(second), 'the current request text must survive the withdrawal'
        assert key not in [row['key'] for row in rows_in(second)], \
            'an attempt whose re-read withdrew the row still carried it'
        assert second_raw != first_raw, 'the body was not re-encoded after the withdrawal'

        # 4. 这一帧没有 live 内容，所以 307 被跟随：重定向目标是这一帧的原字节，不是首帧。
        script(replies, 307, 'text/plain', '', {'Location': REDIRECTED})
        target, replayed_raw, replayed = redirected.get(timeout=20)
        assert target == REDIRECTED
        assert replayed_raw == second_raw, 'the default redirect policy re-sent other bytes'
        assert key not in [row['key'] for row in rows_in(replayed)]

        # 5. 重定向目标回 400（判定类）：回合以可见的失败收尾，且没有第三帧。
        failed = terminal(client)
        assert failed.envelope['payload']['terminalState'] == 'failed'
        assert posts.empty()
