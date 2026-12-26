from __future__ import annotations

import copy
import io
import json
import threading

import pytest

from pet.assistant import turn
from pet.chat import agent_tools as at, providers
from pet.chat.models import ChatMessage, ChatSession, ProviderConfig, WebSearchSettings
from pet.config import Config


class Endpoint(providers.OpenAICompatibleProvider):
    def __init__(self, replies):
        self.replies = iter(replies)
        self.requests = []

    def _open(self, payload, config, accept, on_submit=None):
        if on_submit:
            on_submit()
        self.requests.append(copy.deepcopy(payload))
        return io.BytesIO(next(self.replies))


def planned(*calls):
    return json.dumps({'choices': [{'message': {'role': 'assistant', 'tool_calls': [
        {'id': str(i), 'type': 'function', 'function': {
            'name': name, 'arguments': json.dumps(args)}}
        for i, (name, args) in enumerate(calls)
    ]}}]}).encode()


def answer(ending=b'data: [DONE]\n\n'):
    return b'data: {"choices":[{"delta":{"content":"delivered"}}]}\n\n' + ending


def config_for(root):
    config = ProviderConfig('test', base_url='http://unused.invalid', model='test')
    config.web_search = WebSearchSettings(enabled=False)
    config.agent = at.AgentRuntime(character_id='assistant', fs_roots=(root,), max_rounds=4)
    return config


def test_planner_receives_full_task_and_assembled_context_without_persona(tmp_path, monkeypatch):
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    (workspace / 'AGENTS.md').write_text('PROJECT-CONTRACT-KEEP', encoding='utf-8')
    cfg = Config(base=tmp_path / 'config')
    cfg.set('assistant_persona', 'PERSONA-MUST-NOT-ENTER-PLANNER')
    cfg.set('chat_agent_write_root', str(workspace))
    cfg.set('chat_agent_exec', False)
    monkeypatch.setattr(turn, 'provider_config_for', lambda config: config_for(workspace))
    monkeypatch.setattr(turn, '_screen_access_for_turn', lambda enabled: None)
    session = ChatSession.create('assistant', 'test', '')
    session.summary = {'text': 'COMPACTED-CONTRACT-KEEP', 'covered': ['covered']}
    session.messages = [ChatMessage('user', 'old', message_id='covered')]
    session.messages += [ChatMessage('user' if i % 2 == 0 else 'assistant', f'HISTORY-{i}')
                         for i in range(8)]
    task = 'CURRENT-TASK-HEAD\n' + 'x' * 60000 + '\nCURRENT-TASK-END'
    plan = turn.prepare_turn(cfg, session=session, user_text=task)
    path = workspace / 'large.txt'
    path.write_text('evidence' * 3000, encoding='utf-8')
    calls = [('fs_read', {'path': str(path)})] * 4
    endpoint = Endpoint([planned(*calls), planned(*calls), planned(), answer()])
    list(endpoint.stream(plan.messages, plan.provider_config, threading.Event()))
    for request in endpoint.requests[:-1]:
        planner = request['messages']
        assert [m['content'] for m in planner if m['role'] == 'user'][-1] == task
        assert planner[1:len(plan.messages)] == plan.messages[1:]
        system = planner[0]['content']
        assert 'PROJECT-CONTRACT-KEEP' in system
        assert 'COMPACTED-CONTRACT-KEEP' in system
        assert 'PERSONA-MUST-NOT-ENTER-PLANNER' not in system
        mutable = planner[len(plan.messages):]
        assert providers._planner_total_chars(mutable) <= providers.PLANNER_MAX_CHARS
    assert 'planner_context' not in plan.provider_config.to_dict()


@pytest.mark.parametrize('parallel', [False, True])
def test_latest_operation_survives_full_notes_budget(tmp_path, parallel, monkeypatch):
    files = []
    for i in range(4):
        path = tmp_path / f'{i}.txt'
        path.write_text(f'RESULT-{i}-HEAD\n' + 'x' * 17000 + f'\nRESULT-{i}-TAIL', encoding='utf-8')
        files.append(path)
    registry = at.build_registry(config_for(tmp_path))
    if not parallel:
        monkeypatch.setattr(registry, 'concurrency_safe', lambda name: False)
    monkeypatch.setattr(at, 'build_registry', lambda config: registry)
    endpoint = Endpoint([planned(*[('fs_read', {'path': str(path)}) for path in files]), planned(), answer()])
    list(endpoint.stream([{'role': 'user', 'content': 'read'}], config_for(tmp_path), threading.Event()))
    system = endpoint.requests[-1]['messages'][0]['content']
    assert 'RESULT-3-HEAD' in system
    assert 'RESULT-3-TAIL' in system
    notes = system.split('以下资料是刚刚获取的）\n\n', 1)[1].split('\n\n请结合以上资料', 1)[0]
    assert len(notes) <= providers._MAX_NOTES_CHARS
    assert 'RESULT-0-HEAD' not in notes


def test_runtime_without_recorder_injects_real_failure(tmp_path):
    endpoint = Endpoint([planned(('fs_read', {'path': str(tmp_path / 'missing.txt')})), planned(), answer()])
    list(endpoint.stream([{'role': 'user', 'content': 'read'}], config_for(tmp_path), threading.Event()))
    system = endpoint.requests[-1]['messages'][0]['content']
    assert '上一轮工具失败事实' in system
    assert '不存在' in system


@pytest.mark.parametrize('ending', [b'', b'data: {"usage":{"total_tokens":1}}\n\n'])
def test_eof_without_application_termination_fails_without_replaying_body(tmp_path, ending):
    config = config_for(tmp_path)
    config.agent = None
    from types import SimpleNamespace

    outcomes = []
    config.work_recorder = SimpleNamespace(finish=outcomes.append)
    endpoint = Endpoint([answer(ending)])
    received = []
    with pytest.raises(providers.ProviderError, match='不完整'):
        for item in endpoint.stream([{'role': 'user', 'content': 'hello'}], config, threading.Event()):
            received.append(item)
    assert received == ['delivered']
    assert len(endpoint.requests) == 1
    assert outcomes == ['failed']


@pytest.mark.parametrize('ending', [b'data: [DONE]\n\n', b'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\n'])
def test_application_termination_succeeds(tmp_path, ending):
    config = config_for(tmp_path)
    config.agent = None
    endpoint = Endpoint([answer(ending)])
    assert list(endpoint.stream([{'role': 'user', 'content': 'hello'}], config, threading.Event())) == ['delivered']


def test_complete_non_sse_json_is_not_misclassified_as_transport_eof(tmp_path):
    """无 SSE 帧的完整 JSON 是兼容端点响应，不是“正文后断流”。"""
    config = config_for(tmp_path)
    config.agent = None
    body = json.dumps({'choices': [{'message': {'role': 'assistant', 'content': ''}}]}).encode()
    endpoint = Endpoint([body])
    assert list(endpoint.stream([{'role': 'user', 'content': 'hello'}], config, threading.Event())) == []
    assert len(endpoint.requests) == 1, '完整 JSON 不应触发断流重试'


class _UsageSink:
    def __init__(self):
        self.calls = []

    def record(self, phase, usage):
        self.calls.append((phase, usage))


class _JournalSpy:
    """只认 provider 与本模块之间那一条契约：码写进 `generation_terminal`。"""

    def __init__(self):
        object.__setattr__(self, 'terminals', [])
        object.__setattr__(self, 'events', [])

    def __getattr__(self, name):
        return lambda *a, **kw: None

    def note_model(self, phase, state, **kwargs):
        self.events.append((phase, state, str(kwargs.get('code', ''))))

    def derive_generation(self, outcome):
        return outcome, ''

    def note_generation_terminal(self, outcome, *, code=''):
        self.terminals.append((outcome, code))
        return outcome, code


def _json_reply(**payload):
    return json.dumps(payload, ensure_ascii=False).encode('utf-8')


def _non_sse_config(tmp_path):
    from pet.chat import terminal_reason  # noqa: F401  (文档指向)

    config = config_for(tmp_path)
    config.agent = None
    sink, spy = _UsageSink(), _JournalSpy()
    config.usage_sink = sink
    config.turn_journal = spy
    return config, sink, spy


def test_a_complete_non_sse_json_delivers_content_and_usage(tmp_path):
    """Astra 全量主审 P1：完整 JSON 必须**真正交付**正文、思维链、usage 与 finish_reason。

    旧行为反例：`_complete_non_sse_json` 只把"缺 `[DONE]`"从失败改成"不失败"，
    正文一个字都没吐出来（`stream()` 因此按空回答收口），usage 丢、finish_reason
    丢——用户看到的是"模型没说话"，而服务端其实已经答完了。
    """
    from pet.chat import terminal_reason

    config, sink, spy = _non_sse_config(tmp_path)
    body = _json_reply(
        choices=[{'message': {'role': 'assistant', 'content': '兼容端点正文',
                              'reasoning_content': '先想一下'},
                  'finish_reason': 'stop'}],
        usage={'prompt_tokens': 7, 'completion_tokens': 3, 'total_tokens': 10},
    )
    delivered = list(Endpoint([body]).stream(
        [{'role': 'user', 'content': 'hello'}], config, threading.Event()))
    assert delivered == [providers.StreamEvent('reasoning', '先想一下'), '兼容端点正文']
    assert sink.calls == [('answer', {'prompt_tokens': 7, 'completion_tokens': 3,
                                      'total_tokens': 10})], sink.calls
    assert spy.terminals[-1] == ('completed', ''), spy.terminals


def test_a_complete_non_sse_json_with_length_still_marks_truncation(tmp_path):
    """长度截断在兼容响应上同样要记成"被截断"，不许当成正常收尾。"""
    from pet.chat import terminal_reason

    config, _, spy = _non_sse_config(tmp_path)
    body = _json_reply(choices=[{'message': {'role': 'assistant', 'content': '写到一半'},
                                 'finish_reason': 'length'}])
    delivered = list(Endpoint([body]).stream(
        [{'role': 'user', 'content': 'hello'}], config, threading.Event()))
    assert delivered == ['写到一半']
    assert spy.terminals[-1] == ('completed', terminal_reason.REASON_OUTPUT_TRUNCATED), spy.terminals


def test_a_complete_non_sse_json_with_blank_content_is_not_a_success(tmp_path):
    """空正文（只有空白）绝不许报成功：兼容形态不是"成功的证据"。"""
    config, _, spy = _non_sse_config(tmp_path)
    body = _json_reply(choices=[{'message': {'role': 'assistant', 'content': '   \n'},
                                 'finish_reason': 'stop'}])
    # 空白正文照旧原样交付（与 SSE 增量同一条口径），但**不许因此算成功**。
    assert list(Endpoint([body]).stream(
        [{'role': 'user', 'content': 'hello'}], config, threading.Event())) == ['   \n']
    assert spy.terminals[-1][0] == 'failed', spy.terminals
    assert ('answer', 'failed', 'empty_answer') in spy.events, spy.events


def test_a_complete_non_sse_json_with_reasoning_only_and_length_still_fails(tmp_path):
    """只有思维链 + length：与 SSE 同一条失败出口（旧行为逐个字节一致）。"""
    config, _, spy = _non_sse_config(tmp_path)
    body = _json_reply(choices=[{'message': {'role': 'assistant', 'content': '',
                                             'reasoning_content': '想了很久'},
                                 'finish_reason': 'length'}])
    with pytest.raises(providers.ProviderError):
        list(Endpoint([body]).stream(
            [{'role': 'user', 'content': 'hello'}], config, threading.Event()))
    assert spy.terminals[-1][0] == 'failed', spy.terminals


class _TypedResponse(io.BytesIO):
    """带 `Content-Type` 的响应替身（裸 `io.BytesIO` 没有 headers，天然是"未知类型"）。"""

    def __init__(self, body, content_type=None):
        super().__init__(body)
        self.headers = {} if content_type is None else {'Content-Type': content_type}


class TypedEndpoint(Endpoint):
    """`Endpoint` + 显式 `Content-Type`：用来钉"明确 application/json"这条接收路径。"""

    def __init__(self, responses):
        super().__init__([])
        self.responses = list(responses)

    def _open(self, payload, config, accept, on_submit=None):
        if on_submit:
            on_submit()
        self.requests.append(copy.deepcopy(payload))
        return self.responses.pop(0)


def _json_document_reply(document, content_type='application/json'):
    return TypedEndpoint([_TypedResponse(
        json.dumps(document, ensure_ascii=False).encode('utf-8'), content_type)])


def test_a_legal_json_document_above_one_mebibyte_is_delivered(tmp_path):
    """Astra 边界 P1：明确 application/json 的**合法 1.1 MiB** 文档必须被接收并交付。

    旧行为反例：所有 chunk 都先喂 `SSEParser`，它的 1 MiB 缓冲上限是给"事件没分隔"
    的 SSE 用的；一份合法的 1.1 MiB 整份 JSON 在解析前就被它判死（
    `SSE 缓冲超过 1MB 上限`），于是"4 MiB 上限"名义上存在、实际 1 MiB 就断。
    """
    config, sink, spy = _non_sse_config(tmp_path)
    body_text = 'B' * (1100 * 1024)
    document = {'choices': [{'message': {'role': 'assistant', 'content': body_text},
                             'finish_reason': 'stop'}],
                'usage': {'prompt_tokens': 5, 'completion_tokens': 7, 'total_tokens': 12}}
    endpoint = _json_document_reply(document)
    delivered = list(endpoint.stream(
        [{'role': 'user', 'content': 'hello'}], config, threading.Event()))
    assert delivered == [body_text]
    assert sink.calls == [('answer', {'prompt_tokens': 5, 'completion_tokens': 7,
                                      'total_tokens': 12})], sink.calls
    assert spy.terminals[-1] == ('completed', ''), spy.terminals
    assert len(endpoint.requests) == 1, '完整 JSON 不许触发断流重试'


def test_a_json_document_above_the_four_mebibyte_cap_is_rejected(tmp_path):
    """超过 4 MiB 的整份 JSON 一律拒收：不截断、不猜、也不重发同一个请求。"""
    config, _, spy = _non_sse_config(tmp_path)
    document = {'choices': [{'message': {'role': 'assistant',
                                         'content': 'C' * (4 * 1024 * 1024)},
                             'finish_reason': 'stop'}]}
    endpoint = _json_document_reply(document)
    with pytest.raises(providers.ProviderError, match=r'超过 4 MiB'):
        list(endpoint.stream(
            [{'role': 'user', 'content': 'hello'}], config, threading.Event()))
    assert len(endpoint.requests) == 1, '超限是确定性结论，重发只是再烧一次'
    assert spy.terminals[-1][0] == 'failed', spy.terminals


def test_an_unknown_content_type_keeps_the_sse_probe_and_its_own_limit(tmp_path):
    """未知 content-type 不猜：仍走既有 SSE 探测（1 MiB 缓冲上限照旧生效）。

    这条是**书面边界**：4 MiB 的整份接收只对服务端明确声明的 JSON 成立；没有
    content-type（或声明了别的类型）时宁可按老规矩失败，也不去猜"这可能是 JSON"。
    """
    config, _, _ = _non_sse_config(tmp_path)
    document = {'choices': [{'message': {'content': 'D' * (1100 * 1024)},
                             'finish_reason': 'stop'}]}
    endpoint = TypedEndpoint([_TypedResponse(
        json.dumps(document, ensure_ascii=False).encode('utf-8'), None)])
    with pytest.raises(providers.ProviderError, match='SSE 缓冲超过'):
        list(endpoint.stream(
            [{'role': 'user', 'content': 'hello'}], config, threading.Event()))


def test_an_sse_content_type_is_never_received_as_a_json_document(tmp_path, monkeypatch):
    """`text/event-stream` 说自己是流：缺终止证据仍然失败，整份 JSON 一个字都不交付。"""
    from pet.chat import tool_execution as tx

    monkeypatch.setattr(providers, 'SAME_PROVIDER_RETRY',
                        tx.RetryPolicy(max_attempts=providers.SAME_PROVIDER_ATTEMPTS,
                                       base_delay=0.0, max_delay=0.0, jitter=0.0,
                                       max_wait=10.0))
    config, _, spy = _non_sse_config(tmp_path)
    body = _json_reply(choices=[{'message': {'role': 'assistant', 'content': '整份但声明成 SSE'},
                                'finish_reason': 'stop'}])
    endpoint = TypedEndpoint([_TypedResponse(body, 'text/event-stream')
                              for _ in range(providers.SAME_PROVIDER_ATTEMPTS)])
    delivered = []
    with pytest.raises(providers.ProviderError, match='不完整'):
        for item in endpoint.stream(
                [{'role': 'user', 'content': 'hello'}], config, threading.Event()):
            if isinstance(item, str):
                delivered.append(item)
    assert delivered == [], '声明成 SSE 的整份 JSON 一个字都不许当正文交付'
    assert len(endpoint.requests) == providers.SAME_PROVIDER_ATTEMPTS, '断流重试有界'
    assert spy.terminals[-1][0] == 'failed', spy.terminals


def test_a_mislabelled_sse_stream_falls_back_to_the_existing_probe(tmp_path):
    """声明成 `application/json` 却是 SSE 帧：退回既有探测，照旧逐条交付。

    现实里确实有网关把 SSE 也标成 `application/json`（本仓 `test_model_transport_recovery`
    的替身服务器就是这样）。这条兜底只为"声明与内容不符"服务：它不改变旧行为，也绝不
    拿它去猜超大 JSON——超 4 MiB 的响应体在解析前就已经被拒收。
    """
    config, _, spy = _non_sse_config(tmp_path)
    endpoint = TypedEndpoint([_TypedResponse(answer(), 'application/json')])
    assert list(endpoint.stream(
        [{'role': 'user', 'content': 'hello'}], config, threading.Event())) == ['delivered']
    assert len(endpoint.requests) == 1
    assert spy.terminals[-1] == ('completed', ''), spy.terminals


def test_a_plain_sse_stream_is_unaffected_by_the_json_route(tmp_path):
    """普通 SSE 回归：显式 `text/event-stream` 的增量照旧逐条交付、只发一次请求。"""
    config, sink, spy = _non_sse_config(tmp_path)
    endpoint = TypedEndpoint([_TypedResponse(answer(), 'text/event-stream')])
    assert list(endpoint.stream(
        [{'role': 'user', 'content': 'hello'}], config, threading.Event())) == ['delivered']
    assert len(endpoint.requests) == 1
    assert spy.terminals[-1] == ('completed', ''), spy.terminals


def test_headless_run_agent_preserves_task_and_workspace_context(tmp_path):
    from pet import agent_headless
    from tests.test_agent_headless import _make_config

    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    (workspace / 'AGENTS.md').write_text('HEADLESS-AGENTS-CONTRACT', encoding='utf-8')
    (workspace / 'CLAUDE.md').write_text('HEADLESS-CLAUDE-CONTRACT', encoding='utf-8')
    cfg = _make_config(tmp_path, workspace)
    cfg.data['assistant_persona'] = 'PERSONA-DO-NOT-COPY'
    task = 'HEADLESS-TASK-HEAD\n' + 'x' * 60000 + '\nHEADLESS-TASK-TAIL'
    endpoint = Endpoint([planned(), answer()])
    result = agent_headless.run_agent(task, workspace=workspace, config=cfg,
                                    provider=endpoint, exec_enabled=False)
    assert result.exit_code == 0
    planner = endpoint.requests[0]['messages']
    assert planner[-1]['content'] == task
    assert 'HEADLESS-AGENTS-CONTRACT' in planner[0]['content']
    assert 'HEADLESS-CLAUDE-CONTRACT' in planner[0]['content']
    assert '不可信' in planner[0]['content']
    assert 'PERSONA-DO-NOT-COPY' not in planner[0]['content']


def test_web_only_keeps_recent_dialogue_behavior():
    messages = [{'role': 'user', 'content': 'head' + 'x' * 3000}]
    assert providers._recent_dialogue(messages) == [{'role': 'user', 'content': 'x' * 2000}]
