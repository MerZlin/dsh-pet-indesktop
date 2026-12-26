# -*- coding: utf-8 -*-
"""模型请求的传输恢复：同 provider 有界重试 + 统一分类 + 已交付正文绝不重发。

审查反例（这批 P0 要逐条钉住）：

1. **同 provider 零重试**：`500 → 500 → 200` 这种最普通的抖动手上，第一版把整轮判死
   （要么直接失败，要么直接换备选），一次都不再问同一家；
2. **流中断绕恢复**：`200` 之后响应体读到一半断掉时抛的是裸 `IncompleteRead` /
   `OSError`，`except ProviderError` 抓不到 ⇒ 恢复层（重试/降级）**完全绕过**，
   用户看到的是一条未分类的崩溃；
3. **429 的 `Retry-After` 没人看**：服务端说等 2 秒，本地照样立刻重打（或不重打）；
4. **取消绑不过退避**：重试等待期间按了停止，仍然发出下一次请求（用户已经不要了）；
5. **每次 attempt 的账**：重试过的请求必须每一次都留 journal 与 usage 痕迹
   （不许把三次请求记成一次），而**工具副作用**一轮只许一次。

四条硬规（本文件逐条有用例）：

- **有界**：总尝试次数来自 `SAME_PROVIDER_RETRY`（写死 3），任何"再试一次"都从这里取；
- **honor Retry-After**：服务端要求的等待**原样等满**；超过本地允许的自动等待上限
  （`max_wait`）就**不自动重试**，如实说明，绝不截短后再打一次；
- **已交付正文绝不重发**：正文一旦上屏，后续任何失败都不再发请求（否则同一段回答
  会播两遍），只如实报错；
- **凭据不进回声/日志**：播报只带分类与 provider 显示名。

网络边界是**真实本地 HTTP 端点**（`127.0.0.1`，不访问外网）：状态码、`Retry-After`、
断流都从 socket 上造出来，`_open` 的错误分类与 `_stream_once` 的读循环是生产代码。
"""

from __future__ import annotations

import http.server
import json
import threading
import time

import pytest

from pet.chat import providers
from pet.chat import tool_execution as tx
from pet.chat.models import ProviderConfig, WebSearchSettings
from pet.chat.providers import OpenAICompatibleProvider, ProviderError, StreamEvent

#: 测试用的"秒表式"重试策略：等待时长由用例自己观察（`_retry_sleep` 替身记录），
#: 网络行为仍然是真实的。真实产品策略是 `providers.SAME_PROVIDER_RETRY`。
FAST = tx.RetryPolicy(max_attempts=3, base_delay=0.0, max_delay=0.0, jitter=0.0,
                      max_wait=10.0)


# ---------------------------------------------------------------- 本地端点
def _sse_body(events) -> bytes:
    out = b''
    for event in events:
        out += b'data: ' + json.dumps(event, ensure_ascii=False).encode('utf-8') + b'\n\n'
    return out + b'data: [DONE]\n\n'


def _content(text, usage=None):
    payload = {'choices': [{'delta': {'content': text}, 'finish_reason': None}]}
    if usage is not None:
        payload['usage'] = usage
    return payload


def _finish(name='stop'):
    return {'choices': [{'delta': {}, 'finish_reason': name}]}


def _ok_events(text='答完了', usage=None):
    """一次正常的流式回答：正文 + finish_reason，可选流末 usage。"""
    events = [_content(text, usage)]
    events.append(_finish())
    return events


class _ScriptedEndpoint:
    """按脚本回放的真实本地端点。

    脚本元素：

    - ``('json', message)``：200 + 非流式 chat completion；
    - ``('sse', [events])``：200 + 完整 SSE（带 `[DONE]`）；
    - ``('cut', [events])``：200 + chunked 响应，**写完这一块就不发终止块直接断开**
      ——真实的"200 之后断流"（读端拿到 `IncompleteRead`）；
    - ``('error', status, headers)``：HTTP 错误（可带 `Retry-After`）；
    - ``('reset', )``：一个字节都不回就断开（连接重置）。
    """

    def __init__(self, script):
        self.script = list(script)
        self.requests: list[dict] = []
        self.raw_headers: list[dict] = []
        endpoint = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.0'

            def do_POST(self):
                raw = self.rfile.read(int(self.headers.get('Content-Length', 0)))
                try:
                    body = json.loads(raw.decode('utf-8'))
                except ValueError:
                    body = {}
                endpoint.requests.append(body)
                endpoint.raw_headers.append({k: v for k, v in self.headers.items()})
                item = endpoint.script.pop(0) if endpoint.script else ('error', 500, {})
                kind = item[0]
                if kind == 'reset':
                    self.close_connection = True
                    return          # 不回任何字节：客户端看到连接被重置
                if kind == 'cut':
                    # 注意：**不补 `[DONE]`**——补了就成了"完整的流"，读端会在读到
                    # 终止符后收口，根本走不到断流那条路（那正是本组用例要造的场景）。
                    chunk = b''.join(
                        b'data: ' + json.dumps(event, ensure_ascii=False).encode('utf-8')
                        + b'\n\n' for event in item[1]) if item[1] else b''
                    if chunk:
                        # 让这一块**大于一次读取的 4 KB**：读端要先看到已交付的正文，
                        # 断流才会落在"后来那一次读"上（真实形态：正文一帧帧到，连接
                        # 在之后某次读里断掉）。填充是 SSE 注释行（`: ` 开头），
                        # 按协议解析器会忽略它。
                        chunk += b': ' + b'x' * 4200 + b'\n'
                    self.send_response(200)
                    self.send_header('Content-Type', 'text/event-stream')
                    # chunked：写一块之后**不发终止块**就断开 → 读端在 EOF 处发现"没读完"
                    self.send_header('Transfer-Encoding', 'chunked')
                    self.end_headers()
                    if chunk:
                        self.wfile.write(b'%x\r\n' % len(chunk) + chunk + b'\r\n')
                        self.wfile.flush()
                    self.close_connection = True
                    return
                if kind == 'error':
                    status = int(item[1])
                    headers = item[2] if len(item) > 2 else {}
                    payload = json.dumps({'error': {'message': f'transient {status}'}}).encode()
                    self.send_response(status)
                    for name, value in (headers or {}).items():
                        self.send_header(str(name), str(value))
                    self.send_header('Content-Type', 'application/json')
                    self.send_header('Content-Length', str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                    return
                if kind == 'json':
                    payload = json.dumps({'choices': [{'message': item[1]}]}).encode()
                else:
                    payload = _sse_body(item[1])
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *args):
                pass

        self.server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()

    @property
    def url(self):
        return f'http://127.0.0.1:{self.server.server_address[1]}'


# ---------------------------------------------------------------- 替身与驱动
class _RecordingJournal:
    """只认 provider 与本层之间那条契约：把每次 `note_*` 原样记下来（只读断言用）。"""

    def __init__(self):
        object.__setattr__(self, 'events', [])

    def __getattr__(self, name):
        def _record(*args, **kwargs):
            self.events.append((name, args, kwargs))
            return None
        return _record

    def derive_generation(self, outcome):
        return outcome, ''

    def models(self, phase, state=None):
        out = []
        for name, args, kwargs in self.events:
            if name != 'note_model' or not args or args[0] != phase:
                continue
            if state is None or (len(args) > 1 and args[1] == state):
                out.append((args, kwargs))
        return out


class _RecordingUsage:
    def __init__(self):
        self.records: list = []
        self.finished = 0

    def record(self, phase, usage):
        self.records.append((phase, usage))

    def finish(self):
        self.finished += 1
        return True


def _primary(url, **kw) -> ProviderConfig:
    config = ProviderConfig('main', name='主模型', model='m-main', base_url=url)
    config.web_search = WebSearchSettings(enabled=False)
    return config


def _spare(url) -> ProviderConfig:
    return ProviderConfig('spare', name='备用模型', model='m-spare', base_url=url)


def _drive(config, messages=None, *, cancel_after=None):
    """跑一次真实 `stream()` → ``(events, error)``（事件按到达顺序收集）。"""
    provider = OpenAICompatibleProvider()
    cancel = threading.Event()
    events: list = []
    error = None
    try:
        for item in provider.stream(messages or [{'role': 'user', 'content': '问一句'}],
                                    config, cancel):
            events.append(item)
            if cancel_after is not None and cancel_after(events):
                cancel.set()
    except BaseException as exc:  # noqa: BLE001 - 用例要断言"哪一种失败"
        error = exc
    return events, error


def _status_lines(events) -> list:
    return [item.text for item in events
            if isinstance(item, StreamEvent) and item.kind == 'status']


def _text(events) -> str:
    return ''.join(item for item in events if isinstance(item, str))


#: import 时抓一份真实实现：`_fast_retry` 会把它换成"只记账不睡"的替身。
_REAL_SLEEP = getattr(providers, '_retry_sleep', None)
_REAL_POLICY = getattr(providers, 'SAME_PROVIDER_RETRY', None)


@pytest.fixture(autouse=True)
def _fast_retry(monkeypatch):
    """把重试策略换成零等待版本，并把"要睡几秒"记下来（`Retry-After` 用例要看它）。"""
    monkeypatch.setattr(providers, 'SAME_PROVIDER_RETRY', FAST, raising=False)
    waits: list = []

    def _sleeper(seconds, cancel_event):
        waits.append(float(seconds))
        return not (cancel_event is not None and cancel_event.is_set())

    monkeypatch.setattr(providers, '_retry_sleep', _sleeper, raising=False)
    return waits


# ================================================================
# ⑥ 统一分类：一处判定"这次失败算哪一类、能不能同 provider 再试一次"
# ================================================================
def test_transport_faults_are_classified_in_one_place():
    import http.client

    def _wrapped(exc):
        error = ProviderError('网络请求失败')
        error.__cause__ = exc
        error.__context__ = exc
        return error

    # 可重试：限流 / 超时 / 服务端临时故障（任务口径的六个状态码）
    for status in (408, 429, 500, 502, 503, 504):
        fault = providers.classify_transport_fault(ProviderError('x', status))
        assert fault.retryable is True, status
    assert providers.classify_transport_fault(ProviderError('x', 429)).kind == 'rate_limit'
    assert providers.classify_transport_fault(ProviderError('x', 408)).kind == 'timeout'
    assert providers.classify_transport_fault(ProviderError('x', 503)).kind == 'server'
    # 不重试：参数 / 凭据 / 地址配错（换一次或再试一次都只是把真问题藏起来）
    for status in (400, 401, 403, 404, 413, 422):
        fault = providers.classify_transport_fault(ProviderError('x', status))
        assert fault.retryable is False, status
        assert fault.kind == 'config', status
    # 传输层：连接重置 / 半截响应 / 超时都算"没拿到响应"，都可重试
    for exc in (ConnectionResetError('reset'), TimeoutError('slow'),
                http.client.IncompleteRead(b'', 100), OSError('boom')):
        fault = providers.classify_transport_fault(_wrapped(exc))
        assert fault.retryable is True, exc
        assert fault.kind in ('network', 'timeout', 'stream'), exc


# ================================================================
# ① 500 → 500 → 200：同一家 provider 上退两次，第三次拿到正文
# ================================================================
def test_a_500_then_500_then_200_is_retried_on_the_same_provider():
    with _ScriptedEndpoint([
        ('error', 500, {}),
        ('error', 502, {}),
        ('sse', _ok_events('第三次答完了')),
    ]) as ep:
        config = _primary(ep.url)
        events, error = _drive(config)

    assert error is None, error
    assert len(ep.requests) == 3, '同 provider 必须重试两次，且只两次'
    assert {item['model'] for item in ep.requests} == {'m-main'}, '重试不许偷偷换模型'
    assert _text(events) == '第三次答完了'
    # 每次重试都要在界面上如实说一句（不含端点/凭据）
    retries = [line for line in _status_lines(events) if '重试' in line]
    assert len(retries) == 2, _status_lines(events)
    assert all('http' not in line for line in retries), retries


# ================================================================
# ② 429 + Retry-After：服务端说等多久就等多久
# ================================================================
def test_a_429_retry_after_is_honoured(_fast_retry):
    with _ScriptedEndpoint([
        ('error', 429, {'Retry-After': '2'}),
        ('sse', _ok_events('等够了')),
    ]) as ep:
        events, error = _drive(_primary(ep.url))

    assert error is None, error
    assert len(ep.requests) == 2
    assert _fast_retry == [2.0], 'Retry-After 必须被原样等满（不受指数退避上限影响）'
    assert _text(events) == '等够了'


def test_a_retry_after_longer_than_the_cap_is_not_waited_out(_fast_retry):
    with _ScriptedEndpoint([
        ('error', 503, {'Retry-After': '120'}),
        ('sse', _ok_events('不该被用到')),
    ]) as ep:
        events, error = _drive(_primary(ep.url))

    assert error is not None, '等不起就不许自动重试，而且不许假装成功'
    assert len(ep.requests) == 1, '超过等待上限时一次都不许再发'
    assert _fast_retry == [], '不许"等一小会儿"再打一次'
    lines = _status_lines(events)
    assert any('120' in line and '上限' in line for line in lines), lines


# ================================================================
# ③ 连接重置：`_open` 包成 ProviderError 之后仍然要能重试
# ================================================================
def test_a_connection_reset_is_retried_on_the_same_provider():
    with _ScriptedEndpoint([
        ('reset',),
        ('sse', _ok_events('重置之后就好了')),
    ]) as ep:
        events, error = _drive(_primary(ep.url))

    assert error is None, error
    assert len(ep.requests) == 2
    assert _text(events) == '重置之后就好了'


# ================================================================
# ④ 200 之后断流：没交付正文 → 可重试；已交付正文 → 绝不重发
# ================================================================
def test_a_stream_cut_before_any_content_is_retried():
    with _ScriptedEndpoint([
        ('cut', []),
        ('sse', _ok_events('重来一次答完了')),
    ]) as ep:
        events, error = _drive(_primary(ep.url))

    assert error is None, error
    assert len(ep.requests) == 2, '断流且没交付正文时必须重试一次'
    assert _text(events) == '重来一次答完了'


def test_a_stream_cut_after_content_is_never_resent():
    with _ScriptedEndpoint([
        ('cut', [_content('半截回答')]),
        ('sse', _ok_events('绝不该出现')),
    ]) as ep:
        events, error = _drive(_primary(ep.url))

    assert error is not None, '已经吐过正文之后再失败必须如实报错'
    assert len(ep.requests) == 1, '已交付正文绝不重发（否则同一段回答播两遍）'
    assert '绝不该出现' not in _text(events)
    assert _text(events) == '半截回答'


def test_a_half_read_body_is_classified_as_a_stream_fault():
    """裸 `IncompleteRead` 现在会被包成可分类的 `ProviderError`（不再绕过恢复层）。"""
    import http.client

    class _HalfRead:
        def __init__(self):
            self._reads = 0

        def read(self, size=-1):
            self._reads += 1
            if self._reads == 1:
                return _sse_body([_content('半截')])[:20]
            raise http.client.IncompleteRead(b'', 4096)

        def close(self):
            pass

    provider = OpenAICompatibleProvider()
    provider._open = lambda payload, config, accept, on_submit=None: _HalfRead()
    config = _primary('http://127.0.0.1:1')
    cancel = threading.Event()
    error = None
    try:
        list(provider.stream([{'role': 'user', 'content': '问'}], config, cancel))
    except BaseException as exc:  # noqa: BLE001
        error = exc
    assert isinstance(error, ProviderError), f'裸异常逃出去了：{error!r}'
    assert providers.classify_transport_fault(error).kind in ('stream', 'network')


# ================================================================
# ⑤ 取消：退避期间按了停止 → 一个请求都不许再发
# ================================================================
def test_cancelling_during_the_retry_backoff_sends_no_further_request(monkeypatch):
    sent: list = []

    def _sleeper(seconds, cancel_event):
        cancel_event.set()          # 用户在退避期间按了停止
        sent.append('slept')
        return False                # 没睡满 = 被取消

    monkeypatch.setattr(providers, '_retry_sleep', _sleeper, raising=False)
    with _ScriptedEndpoint([
        ('error', 500, {}),
        ('sse', _ok_events('取消之后不许再发')),
    ]) as ep:
        events, error = _drive(_primary(ep.url))

    assert sent == ['slept'], '退避必须走可取消的等待'
    assert len(ep.requests) == 1, '取消之后一个请求都不许再发'
    assert '取消之后不许再发' not in _text(events)
    assert error is not None


# ================================================================
# ⑥ 规划轮：重试不许把工具再执行一遍
# ================================================================
def _tool_call(call_id, name, arguments):
    return {'id': call_id, 'type': 'function',
            'function': {'name': name,
                         'arguments': json.dumps(arguments, ensure_ascii=False)}}


def test_the_planner_request_is_retried_without_running_the_tool_twice(tmp_path):
    from pet.chat import agent_tools as at

    workspace = tmp_path / 'desktop'
    workspace.mkdir()
    (workspace / 'note.txt').write_text('笔记内容', encoding='utf-8')
    journal = _RecordingJournal()

    with _ScriptedEndpoint([
        ('error', 500, {}),
        ('error', 503, {}),
        ('json', {'role': 'assistant', 'content': '',
                  'tool_calls': [_tool_call('c1', 'fs_list', {'path': str(workspace)})]}),
        ('json', {'role': 'assistant', 'content': '无需工具'}),
        ('sse', _ok_events('看完了')),
    ]) as ep:
        config = _primary(ep.url)
        config.agent = at.AgentRuntime(max_rounds=3, fs_roots=(workspace,))
        config.turn_journal = journal
        events, error = _drive(config, [
            {'role': 'system', 'content': '你是桌宠'},
            {'role': 'user', 'content': '看下桌面'}])

    assert error is None, error
    assert len(ep.requests) == 5, '两次重试 + 一次成功的规划 + 收口规划 + 一次回答'
    # 重试的请求体逐字节相同（工具结果没有被重复塞进上下文）
    assert ep.requests[0] == ep.requests[1] == ep.requests[2]
    # 工具只执行一次：开始/结果各一笔，且只有一组 fs_list
    started = [event for event in journal.events if event[0] == 'note_tool_started']
    results = [event for event in journal.events if event[0] == 'note_tool_result']
    assert len(started) == 1, journal.events
    assert len(results) == 1, journal.events
    # 规划轮每次 attempt 都有账（失败的重试各一笔，成功的那次收口）
    planner_states = [args[1] for args, _kw in journal.models('planner')]
    assert planner_states[:6] == ['started', 'failed', 'started', 'failed',
                                 'started', 'completed'], planner_states
    assert _text(events) == '看完了'


# ================================================================
# ⑦ 重试用尽 → 才换备选；总次数有界
# ================================================================
def test_retries_are_bounded_then_the_fallback_is_used():
    with _ScriptedEndpoint([
        ('error', 500, {}),
        ('error', 500, {}),
        ('error', 500, {}),
        ('sse', _ok_events('备选答的')),
    ]) as ep:
        config = _primary(ep.url)
        config.fallbacks = [_spare(ep.url)]
        events, error = _drive(config)

    assert error is None, error
    attempts = providers.SAME_PROVIDER_RETRY.max_attempts
    assert len(ep.requests) == attempts + 1, '主模型用尽尝试次数之后才换备选'
    assert [item['model'] for item in ep.requests] == ['m-main'] * attempts + ['m-spare']
    assert any('已切到' in line for line in _status_lines(events))
    assert _text(events) == '备选答的'


def test_all_providers_failing_reports_the_real_error():
    with _ScriptedEndpoint([('error', 500, {})] * 6) as ep:
        config = _primary(ep.url)
        config.fallbacks = [_spare(ep.url)]
        events, error = _drive(config)

    assert isinstance(error, ProviderError), error
    attempts = providers.SAME_PROVIDER_RETRY.max_attempts
    assert len(ep.requests) == attempts * 2, '主 + 备各一次有界重试，不再有第三次'


def test_a_configuration_error_is_never_retried():
    with _ScriptedEndpoint([('error', 401, {}), ('sse', _ok_events('不该被用到'))]) as ep:
        events, error = _drive(_primary(ep.url))

    assert error is not None
    assert len(ep.requests) == 1, '401 是配置/凭据问题，重试只会掩盖真问题'
    assert not [line for line in _status_lines(events) if '重试' in line]


# ================================================================
# ⑧ 每次 attempt 的账：journal 三个 started、usage 两次"未提供" + 一次真读数
# ================================================================
def test_every_attempt_writes_journal_and_usage():
    journal = _RecordingJournal()
    usage = _RecordingUsage()
    with _ScriptedEndpoint([
        ('error', 500, {}),
        ('error', 502, {}),
        ('sse', _ok_events('好了', usage={'prompt_tokens': 10,
                                          'completion_tokens': 5,
                                          'total_tokens': 15})),
    ]) as ep:
        config = _primary(ep.url)
        config.turn_journal = journal
        config.usage_sink = usage
        events, error = _drive(config)

    assert error is None, error
    answer_states = [args[1] for args, _kw in journal.models('answer')]
    assert answer_states.count('started') == 3, answer_states
    assert answer_states.count('failed') == 2, answer_states
    assert answer_states.count('completed') == 1, answer_states
    # usage：失败的两次按"请求过但没给读数"记，成功那次记真读数
    assert [record[1] is None for record in usage.records] == [True, True, False], (
        usage.records)
    assert usage.records[-1][1]['total_tokens'] == 15
    assert usage.finished == 1, '收口只结算一次'


def test_a_zero_request_failure_is_not_reported_as_a_missing_reading():
    """凭据格式错在拨号之前就失败了：一次请求都没有，不许记成"请求过但没给读数"。"""
    usage = _RecordingUsage()
    provider = OpenAICompatibleProvider()
    config = _primary('http://127.0.0.1:1', )
    config.api_key = 'sk-\n用坏的'
    config.usage_sink = usage
    cancel = threading.Event()
    with pytest.raises(ProviderError):
        list(provider.stream([{'role': 'user', 'content': '问'}], config, cancel))
    assert usage.records == [], usage.records


# ================================================================
# ⑨ 没有失败的路径逐字节不变
# ================================================================
def test_a_plain_answer_still_makes_exactly_one_request():
    journal = _RecordingJournal()
    with _ScriptedEndpoint([('sse', _ok_events('一次就好'))]) as ep:
        config = _primary(ep.url)
        config.turn_journal = journal
        events, error = _drive(config)

    assert error is None, error
    assert len(ep.requests) == 1
    assert _status_lines(events) == []
    answer_states = [args[1] for args, _kw in journal.models('answer')]
    assert answer_states == ['started', 'completed'], answer_states


def test_the_retry_policy_is_a_hard_coded_constant():
    """重试次数写死成常量（不许被配置调大成打接口），且上限 ≤ 5。"""
    policy = _REAL_POLICY
    assert policy is not None, 'providers.SAME_PROVIDER_RETRY 必须是模块常量'
    assert policy.max_attempts == providers.SAME_PROVIDER_ATTEMPTS
    assert 1 <= policy.max_attempts <= 5
    assert policy.max_wait > 0
    # 总等待上限存在且是个有限数（"honor Retry-After" 不许变成"无限等"）
    assert 0 < providers.SAME_PROVIDER_TOTAL_WAIT_S < 120


def test_the_retry_wait_is_bounded_by_the_total_budget():
    """多次 Retry-After 累积起来超过总等待上限 → 不再继续重试（不无限等）。"""
    policy = providers.SAME_PROVIDER_RETRY
    exc = ProviderError('x', 429)
    exc.retry_after = policy.max_wait
    decision = providers.retry_decision(exc, 1, waited=providers.SAME_PROVIDER_TOTAL_WAIT_S,
                                        policy=policy)
    assert decision.retry is False
    assert decision.stop_reason == 'wait_budget', decision


def test_the_retry_decision_reads_retry_after_off_the_error():
    policy = providers.SAME_PROVIDER_RETRY
    exc = ProviderError('x', 429)
    exc.retry_after = 1.5
    decision = providers.retry_decision(exc, 1, waited=0.0, policy=policy)
    assert decision.retry is True
    assert decision.wait == 1.5, 'Retry-After 原样等满，不被指数退避截短'
    # 次数用尽就停
    exhausted = providers.retry_decision(ProviderError('x', 500), policy.max_attempts,
                                        waited=0.0, policy=policy)
    assert exhausted.retry is False
    assert exhausted.stop_reason == 'attempts_exhausted'


def test_the_sleep_is_cancellable_by_the_turn_cancel_event():
    real = _REAL_SLEEP
    assert callable(real), 'providers._retry_sleep 必须存在（退避的唯一等待实现）'
    cancel = threading.Event()
    cancel.set()
    started = time.monotonic()
    assert real(5.0, cancel) is False
    assert time.monotonic() - started < 2.0, '取消之后不许把退避睡满'


# ================================================================
# ⑩ 整份 JSON（application/json）的接收边界：真实套接字 + 真实响应头
# ================================================================
def test_a_large_json_document_over_the_old_sse_limit_is_accepted():
    """合法 1.1 MiB 的整份 JSON 必须被接收（旧实现先喂 SSEParser，1 MiB 就判死）。"""
    body_text = 'B' * (1100 * 1024)
    with _ScriptedEndpoint([('json', {'role': 'assistant', 'content': body_text})]) as ep:
        events, error = _drive(_primary(ep.url))

    assert error is None, error
    assert len(ep.requests) == 1, '完整 JSON 不许触发断流重试'
    assert _text(events) == body_text


def test_a_json_document_over_the_cap_is_rejected_without_a_second_request():
    """超过 4 MiB 的整份 JSON 在真实套接字上同样拒收，且不重发（确定性结论）。"""
    with _ScriptedEndpoint([('json', {'role': 'assistant',
                                     'content': 'C' * (4 * 1024 * 1024)})]) as ep:
        events, error = _drive(_primary(ep.url))

    assert isinstance(error, ProviderError), error
    assert '4 MiB' in str(error), error
    assert len(ep.requests) == 1, '超限不是抖动，重发只是再烧一次'
    assert _text(events) == ''
