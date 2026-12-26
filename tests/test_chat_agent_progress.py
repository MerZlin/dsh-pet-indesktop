# -*- coding: utf-8 -*-
"""v4 播报：结构化工具事件 + planner 回合里由模型写的人设播报。

设计稿：`.scratch/personal-agent/SPEC-v4-progress-persona.md`

本轮回归要钉住的六件事：

1. **顺序**：``start`` 事件先于工具动手（流式渐进），成功/失败/拒绝终态在真实
   执行之后才出；
2. **诚实**：失败与拒绝永远落成失败/拒绝行，模型那句「读到了」不许把失败说成成功；
3. **无额外请求**：播报复用 planner 那一轮的回答，不新增任何 provider 调用；
4. **不阻塞**：工具还没跑完，界面就能拿到「正在做」那一行；
5. **人设是动态的**：口吻来自本轮有效 system prompt（可信端传入）+ 模型这一轮的
   ``public_status``；场景卡/在场人物/系统提示回声/绝对路径一律不许进播报；
6. **兼容**：旧会话的 activity 行照常回显归类，``registry.run`` 的旧调用方逐字不变。
"""

from __future__ import annotations

import http.server
import json
import queue
import threading

import pytest

from tests.helpers.chat_transport import record_requests, send_and_wait

from pet.chat import agent_ask
from pet.chat import agent_progress as ap
from pet.chat import agent_tools as at
from pet.chat.models import ProviderConfig, WebSearchSettings
from pet.chat.providers import OpenAICompatibleProvider, SAME_PROVIDER_ATTEMPTS, StreamEvent


# ---------------------------------------------------------------- 假端点 / 夹具

class _FakeEndpoint:
    """按顺序回放 OpenAI 兼容响应；记录每次请求体（计数即「有没有多叫一次模型」）。"""

    def __init__(self, responses):
        self.responses = list(responses)
        self.requests: list[dict] = []
        endpoint = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers.get('Content-Length', 0))).decode('utf-8'))
                endpoint.requests.append(body)
                kind, *rest = endpoint.responses.pop(0)
                status = 200
                if kind == 'json':
                    out = json.dumps({'choices': [{'message': rest[0]}]}, ensure_ascii=False).encode()
                elif kind == 'http':
                    # 错误响应：`('http', 500, '错误正文')` → `{"error": {"message": ...}}`
                    status = int(rest[0])
                    out = json.dumps({'error': {'message': rest[1]}}, ensure_ascii=False).encode()
                else:
                    out = b''.join(
                        b'data: ' + json.dumps({'choices': [item]}, ensure_ascii=False).encode() + b'\n\n'
                        for item in rest[0]) + b'data: [DONE]\n\n'
                self.send_response(status)
                self.send_header('Content-Length', str(len(out)))
                self.end_headers()
                self.wfile.write(out)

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


def _tool_call(call_id, name, arguments):
    return {'id': call_id, 'type': 'function',
            'function': {'name': name, 'arguments': json.dumps(arguments, ensure_ascii=False)}}


def _tool_round(content, *calls):
    return ('json', {'role': 'assistant', 'content': content, 'tool_calls': list(calls)})


@pytest.fixture(autouse=True)
def _no_retry_wait(monkeypatch):
    """同 provider 重试的**策略**换成零等待（次数、分类、顺序全部照旧）。

    本文件关心"失败有没有留下看得见的事实、密钥有没有进状态行"，不关心墙钟；
    真实退避与 `Retry-After` 语义由 `tests/test_model_transport_recovery.py` 单独钉住。
    规划轮与回答轮共用同一个策略常量（`providers.SAME_PROVIDER_RETRY`）。
    """
    from pet.chat import providers
    from pet.chat import tool_execution as tx

    monkeypatch.setattr(
        providers, "SAME_PROVIDER_RETRY",
        tx.RetryPolicy(max_attempts=providers.SAME_PROVIDER_ATTEMPTS, base_delay=0.0,
                       max_delay=0.0, jitter=0.0, max_wait=10.0))


def _no_tools():
    return ('json', {'role': 'assistant', 'content': '无需工具'})


def _answer(text='好的'):
    return ('sse', [{'delta': {'content': text}, 'finish_reason': 'stop'}])


MESSAGES = [{'role': 'system', 'content': '你是肥鱼，圆滚滚的一条鱼，说话软软的。'},
            {'role': 'user', 'content': '看看我桌面有什么'}]


@pytest.fixture()
def workspace(tmp_path):
    allowed = tmp_path / 'desktop'
    allowed.mkdir()
    (allowed / 'note.txt').write_text('笔记内容：明天下午三点开会', encoding='utf-8')
    return allowed


def _agent_config(url, workspace, *, guard=(), strict_guard=(), memory_path=None):
    runtime = at.AgentRuntime(
        fs_roots=(workspace,),
        memory_path=memory_path,
        status_guard=tuple(guard),
        progress=ap.ProgressNarrator(),
    )
    config = ProviderConfig('t', base_url=url, model='m')
    config.web_search = WebSearchSettings(enabled=False)
    config.agent = runtime
    # 人物卡走**严格**口径（姓名不做 4 字阈值）：与本回合 roleplay_scene 分开传，
    # 见 `widgets.ChatWindow._send` 与 `providers.OpenAICompatibleProvider._tool_rounds`。
    config.agent_status_guard_strict = tuple(strict_guard)
    return config


def _memory_texts(path):
    """盘上记忆条目的正文（文件不存在 = 什么都没落）。"""
    if not path.exists():
        return []
    from pet.chat.memory import ChatMemory

    return [entry.get('text', '') for entry in ChatMemory(path).load()]


def _statuses(out):
    return [item.text for item in out if isinstance(item, StreamEvent) and item.kind == 'status']


def _run(config, messages=None):
    return list(OpenAICompatibleProvider().stream(messages or MESSAGES, config, threading.Event()))


# ---------------------------------------------------------------- 1. 顺序 / 诚实

def test_start_progress_is_emitted_before_the_handler_runs(workspace):
    """``run_stream`` 的第一条是 start，且此刻 handler 一次都没跑（流式渐进）。"""
    ran = []

    def handler(args):
        ran.append(args)
        return at.ToolOutcome('body', True)

    registry = at.ToolRegistry([at.ToolSpec('fs_read', '读文件', {'type': 'object'}, handler)])
    stream = registry.run_stream('fs_read', {'path': str(workspace / 'note.txt')})
    first = next(stream)
    assert isinstance(first, at.ToolProgress)
    assert first.phase == ap.PHASE_START
    assert first.kind == ap.KIND_READ
    assert ran == [], 'start 播报必须先于工具执行'
    rest = list(stream)
    assert ran and ran[0].get('path', '').endswith('note.txt')
    phases = [item.phase for item in rest if isinstance(item, at.ToolProgress)]
    assert phases == [ap.PHASE_OK]
    assert isinstance(rest[-1], at.ToolOutcome)


def test_run_stream_reports_failure_and_denial_truthfully():
    def boom(args):
        raise at.ToolError('文件不存在', code='fs_not_found')

    def refused(args):
        raise at.ToolError('这个位置不在允许访问的目录里', code='fs_outside_whitelist')

    registry = at.ToolRegistry([
        at.ToolSpec('fs_read', '读文件', {'type': 'object'}, boom),
        at.ToolSpec('fs_list', '看目录', {'type': 'object'}, refused),
    ])
    failed = [item for item in registry.run_stream('fs_read', {}) if isinstance(item, at.ToolProgress)]
    denied = [item for item in registry.run_stream('fs_list', {}) if isinstance(item, at.ToolProgress)]
    assert [item.phase for item in failed] == [ap.PHASE_START, ap.PHASE_FAIL]
    assert [item.phase for item in denied] == [ap.PHASE_START, ap.PHASE_DENIED]
    narrator = ap.ProgressNarrator()
    fail_lines = [line for item in failed for line in narrator.narrate(item)]
    denied_lines = [line for item in denied for line in narrator.narrate(item)]
    assert any('没成功' in line for line in fail_lines)
    assert any('被拦下' in line for line in denied_lines)
    # 失败行里不许出现"完成/好了/读到了"这类成功字样
    assert not any(word in line for line in fail_lines for word in ('完成', '好了', '读到'))


def test_legacy_run_keeps_its_contract_for_old_callers():
    """``registry.run`` 的旧契约（ToolOutcome + 旧 status 元组）逐字不变。"""
    registry = at.ToolRegistry([at.ToolSpec(
        'fs_read', '读文件', {'type': 'object'},
        lambda args: at.ToolOutcome('文件内容', True, ('📁 正在读取文件：x',)))])
    outcome = registry.run('fs_read', {})
    assert isinstance(outcome, at.ToolOutcome) and outcome.ok
    assert outcome.status == ('📁 正在读取文件：x',)
    assert at.UNTRUSTED_NOTE in outcome.text


# ---------------------------------------------------------------- 2. 不阻塞

def test_activity_is_visible_while_the_tool_is_still_running():
    """工具卡在 handler 里时，消费端已经拿到「正在做」那一行（旁路不阻塞）。"""
    entered = threading.Event()
    release = threading.Event()

    def slow(args):
        entered.set()
        assert release.wait(10.0), '测试自己没放开慢工具'
        return at.ToolOutcome('done', True)

    registry = at.ToolRegistry([at.ToolSpec('screen_ocr', '识别屏幕', {'type': 'object'}, slow)])
    seen: queue.Queue = queue.Queue()

    def consume():
        for item in registry.run_stream('screen_ocr', {}):
            if isinstance(item, at.ToolProgress):
                seen.put(item)

    worker = threading.Thread(target=consume, daemon=True)
    worker.start()
    try:
        assert entered.wait(10.0)
        first = seen.get(timeout=10.0)
        assert first.phase == ap.PHASE_START
    finally:
        release.set()
        worker.join(10.0)


# ---------------------------------------------------------------- 3. 模型写播报

def test_model_voice_lands_on_the_real_start_event_without_extra_requests(workspace):
    """模型那句播报挂在真实 start 事件上；请求数不变（没有为每条状态多叫模型）。"""
    with _FakeEndpoint([
        _tool_round('我先翻翻桌面那格抽屉～',
                    _tool_call('c1', 'fs_list', {'path': str(workspace)})),
        _tool_round('让我再看看那张纸条',
                    _tool_call('c2', 'fs_read', {'path': str(workspace / 'note.txt')})),
        _no_tools(),
        _answer('三点开会'),
    ]) as ep:
        out = _run(_agent_config(ep.url, workspace))
    lines = _statuses(out)
    assert '📁 我先翻翻桌面那格抽屉～' in lines
    assert '📁 让我再看看那张纸条' in lines
    # 结果行仍然来自真实事件（本地渲染），人设句子盖不掉它
    assert any('看完目录' in line for line in lines)
    assert any('读完 note.txt' in line for line in lines)
    assert len(ep.requests) == 4, '两轮工具 + 一轮收口 + 一次正式回答，一条都没多'
    assert ''.join(item for item in out if isinstance(item, str)) == '三点开会'


def test_fixed_character_card_reaches_the_planner_but_roleplay_does_not(workspace):
    """固定角色卡进 planner 提示词；场景卡/在场人物/私人 prompt 一个字都不进。"""
    with _FakeEndpoint([
        _tool_round('', _tool_call('c1', 'fs_list', {'path': str(workspace)})),
        _no_tools(),
        _answer('ok'),
    ]) as ep:
        _run(_agent_config(ep.url, workspace,
                           guard=('海底咖啡馆', '坐在窗边的老船长')))
    planner_system = ep.requests[0]['messages'][0]['content']
    assert ap.FEIDA_YU_STYLE in planner_system
    assert '大肥鱼' in planner_system and '傲娇' in planner_system
    assert '海底咖啡馆' not in planner_system and '老船长' not in planner_system
    # 工具指令里也不许出现扮演设定
    assert '海底咖啡馆' not in json.dumps(ep.requests, ensure_ascii=False)
    # 播报只认这张公开角色卡：私人 system prompt 不下传
    assert MESSAGES[0]['content'] not in planner_system


def test_character_card_is_a_style_card_not_a_fixed_script():
    """固定角色 ≠ 写死台词：卡里没有可被当台词复读的成套句子，本地也不存台词样本。"""
    card = ap.FEIDA_YU_STYLE
    assert '不硬凹可爱' in card
    assert '括号' in card and '心声' in card and '思考过程' in card
    # 本地渲染器只出中性事实描述：不会在每步吐同一句人设台词
    narrator = ap.ProgressNarrator()
    line = narrator.narrate(ap.start_progress('fs_read', {'path': 'a/note.txt'}))[0]
    assert line == '📁 正在读取文件：note.txt'


def test_model_voice_that_leaks_roleplay_is_dropped_for_a_neutral_line(workspace):
    with _FakeEndpoint([
        _tool_round('海底咖啡馆的灯我调亮了',
                    _tool_call('c1', 'fs_list', {'path': str(workspace)})),
        _no_tools(),
        _answer('ok'),
    ]) as ep:
        out = _run(_agent_config(ep.url, workspace, guard=('海底咖啡馆',)))
    lines = _statuses(out)
    assert not any('海底咖啡馆' in line for line in lines)
    assert any('正在查看目录' in line for line in lines), '越界句子要回落到中性真实状态'


def test_voice_is_not_used_after_a_failure_so_failure_stays_failure(workspace):
    """上一轮失败 → 下一轮不采用模型句子：它可能正把失败说成成功。"""
    with _FakeEndpoint([
        _tool_round('我去把这份文件读出来～',
                    _tool_call('c1', 'fs_read', {'path': str(workspace / 'nope.txt')})),
        _tool_round('读到了，里面写得挺清楚',
                    _tool_call('c2', 'fs_list', {'path': str(workspace)})),
        _no_tools(),
        _answer('没读到'),
    ]) as ep:
        out = _run(_agent_config(ep.url, workspace))
    lines = _statuses(out)
    assert any('❗' in line and '没成功' in line for line in lines)
    assert not any('读到了' in line for line in lines), '失败之后不许出现模型的成功说法'
    assert any('正在查看目录' in line for line in lines)


def test_missing_voice_falls_back_to_neutral_truthful_state(workspace):
    with _FakeEndpoint([
        _tool_round('', _tool_call('c1', 'fs_list', {'path': str(workspace)})),
        _no_tools(),
        _answer('ok'),
    ]) as ep:
        out = _run(_agent_config(ep.url, workspace))
    lines = _statuses(out)
    assert any('正在查看目录' in line for line in lines)
    assert all(len(line) < 200 for line in lines)


def test_voice_is_dropped_for_high_risk_tools(workspace):
    """执行命令/写文件/删记忆这些高风险动作先说事实，不采用模型那句卖萌。"""
    with _FakeEndpoint([
        _tool_round('本肥鱼这就去跑一下（才不是偷懒呢）',
                    _tool_call('c1', 'exec_shell', {'recipe_id': 'git_status'})),
        _no_tools(),
        _answer('跑完了'),
    ]) as ep:
        out = _run(_agent_config(ep.url, workspace))
    lines = _statuses(out)
    assert any('正在跑一条命令' in line for line in lines)
    assert not any('偷懒' in line for line in lines), '高风险动作不许耍梗'


def test_move_is_a_fact_first_action_with_a_local_line_that_names_both_ends():
    """``fs_move`` 会真删源文件：不许用模型那句盖住事实，且本地行要显示源与目标。"""
    assert 'fs_move' in ap.SOBER_TOOLS
    narrator = ap.ProgressNarrator()
    args = {'source': 'C:/x/a.txt', 'target': 'C:/x/arch/b.txt'}
    start = ap.attach_voice(ap.start_progress('fs_move', args), '轻松搬个小家~')
    assert start.voice == ''
    assert narrator.narrate(start)[0] == '📦 正在移动文件：a.txt → b.txt'
    assert narrator.narrate(ap.result_progress('fs_move', args, ok=True))[0] == \
        '📦 移动完 a.txt → b.txt'
    # 不插值正文、也不上绝对路径
    assert 'C:' not in ''.join(narrator.narrate(start))


def test_fs_move_has_a_tool_spec_so_the_screen_is_never_blank():
    """没登记的工具会退成「调用工具 / 做完了」，源与目标全空——移动必须自己有一条。"""
    spec = ap.spec_for('fs_move')
    assert spec is not ap._OTHER_SPEC
    assert spec.label == '移动文件' and spec.done == '移动完'
    assert ap.line_bucket('📦 正在移动文件：a.txt → b.txt') == 'tool'
    empty = ap.start_progress('fs_move', {})
    assert ap.ProgressNarrator().narrate(empty)[0] == '📦 正在移动文件'


# ---------------------------------------------------------------- 4. 校验 / 降级

def test_validate_public_status_rejects_boundaries():
    assert ap.validate_public_status('我先列一下目录～') == '我先列一下目录～'
    assert ap.validate_public_status('  「我先列一下目录。」  ') == '我先列一下目录。'
    assert ap.validate_public_status('') == ''
    assert ap.validate_public_status('长' * (ap.STATUS_MAX_CHARS + 1)) == ''
    assert ap.validate_public_status(r'我去读 C:\Users\me\a.txt') == '', '绝对路径不许上播报'
    assert ap.validate_public_status('我去看 /home/me/a.txt') == ''
    assert ap.validate_public_status('【场景卡】海底咖啡馆') == ''
    assert ap.validate_public_status('暗号在海底咖啡馆', guard=('海底咖啡馆',)) == ''
    # 照抄角色卡的长片段算回声：卡是约束，不是台词
    echo = '贱兮兮、俏皮、傲娇、爱吐槽，但心软靠谱'
    assert ap.validate_public_status(echo) == ''


def test_validate_public_status_drops_credential_shaped_lines():
    """播报行会随回复落进 ``ChatMessage.activity`` 并持久化 → 凭据形态一律弃用。

    典型路径：模型一边调 ``memory_remember`` 一边把密钥写进播报。记忆闸会拒写，
    但播报先上屏就先把正文存进会话文件了（闸拦不住已经写下去的旁路）。
    """
    secret = 'sk-proj-QAqwertyuiop1234567890'
    assert ap.validate_public_status('记下这个' + secret) == ''
    assert ap.validate_public_status('我的令牌ghp_abcdefghijklmnopqrstuvwxyz0123456789') == ''
    # 反证：只是提到"密钥/令牌"这件事本身不算凭据，不该误杀
    assert ap.validate_public_status('我把这把钥匙收进抽屉了') != ''
    assert ap.validate_public_status('这个令牌我不记') != ''


def test_credential_in_a_voice_degrades_to_the_local_line(workspace, tmp_path):
    """含密钥的播报不许上 activity：降级成本地模板句（不是报错、不拦工具）。"""
    secret = 'sk-proj-QAqwertyuiop1234567890'
    memory_path = tmp_path / 'memory.json'
    with _FakeEndpoint([
        _tool_round('记下这个' + secret,
                    _tool_call('c1', 'memory_remember', {'text': secret})),
        _no_tools(),
        _answer('这个我不记'),
    ]) as ep:
        out = _run(_agent_config(ep.url, workspace, memory_path=memory_path))
    lines = _statuses(out)
    assert not any(secret in line for line in lines), '密钥不许进 activity'
    assert not any('QAqwertyuiop' in line for line in lines), '连片段都不许进'
    assert any('正在记住' in line for line in lines), '要降级成本地模板句，不是整段消失'
    assert _memory_texts(memory_path) == [], '记忆闸同时生效：这条没落盘'


def test_narrator_never_emits_a_line_carrying_a_credential():
    """最后一道网：即便有调用方绕过校验直接挂 voice / 把密钥塞进目标参数，也不上屏。

    目标参数这一路现在在**源头**就断了（`target_of` 判在截断之前，命中凭据整段留空），
    所以这一行仍然会出现——它是如实的一句「正在搜索」，只是不带目标。断言因此盯住
    「任何一行都不含密钥的任何片段」，而不是「一行都没有」：把"没泄露"和"没播报"
    混为一谈，会让真正的那条缺陷（截断后漏检）藏在后者背后。
    """
    secret = 'sk-proj-QAqwertyuiop1234567890'
    narrator = ap.ProgressNarrator()
    bypassed = ap.attach_voice(ap.start_progress('memory_remember', {'text': secret}),
                               '记下这个' + secret)
    assert narrator.narrate(bypassed) == ()
    # 目标参数里带密钥（例如搜索词）同样不许上播报
    lines = narrator.narrate(ap.start_progress('web_search', {'query': secret}))
    assert not any(secret in line or 'QAqwertyuiop' in line for line in lines), lines
    assert ap.target_of('web_search', {'query': secret}) == '', '命中的目标整段留空'
    # 失败行不受影响：它由固定文案表渲染，失败必须照实说
    failed = ap.result_progress('memory_remember', {'text': secret}, ok=False,
                                code='memory_credential_rejected')
    assert narrator.narrate(failed) != []


#: 长前缀凭据：截成 24 字之后长度**不够**过检测器，正是缺陷 3 的形态。
_LONG_GITHUB_PAT = 'github_pat_' + 'A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6'
_LONG_GOOGLE_KEY = 'AIza' + 'SyA' + 'b7C9d2E4f6G8h0J2k4L6n8P0q2R4w6X8z0'


def test_a_target_is_checked_for_credentials_before_it_is_clipped():
    """凭据判定必须发生在**截断之前**：长前缀凭据截成 24 字就再也认不出来了。

    `github_pat_` 要 ≥20 位后缀、`AIza` 要 ≥35 位才判得出；`_clip` 先把搜索词截成
    24 字，检测器就认不出它，于是「正在搜索 xxx」与成功行会带着凭据的**前半段**进
    `ChatMessage.activity`（那些行是落盘的）。
    """
    assert len(_LONG_GITHUB_PAT) > ap._QUERY_CHARS > 20
    # 前提：整串本身确实是凭据形态（否则这条用例证明不了任何事）
    assert ap._credential_kind(_LONG_GITHUB_PAT) == 'github_fine_pat'
    assert ap._credential_kind(_LONG_GOOGLE_KEY) == 'google_api_key'

    for tool, kwargs in (
        ('web_search', {'query': _LONG_GITHUB_PAT}),
        ('web_search', {'query': '查一下 ' + _LONG_GOOGLE_KEY}),
        ('exec_shell', {'recipe_id': _LONG_GITHUB_PAT}),
        ('fs_read', {'path': '/home/u/' + _LONG_GITHUB_PAT + '.txt'}),
        ('fs_list', {'path': _LONG_GITHUB_PAT}),
        ('fs_write', {'path': 'notes/' + _LONG_GITHUB_PAT}),
        ('web_fetch', {'url': 'https://example.com/x?token=' + _LONG_GITHUB_PAT}),
    ):
        assert ap.target_of(tool, kwargs) == '', (tool, kwargs)
    # 两段式目标（fs_move）只留干净的那一段：被污染的一段留空，另一段照常显示。
    moved = ap.target_of('fs_move', {'source': '/tmp/' + _LONG_GITHUB_PAT,
                                     'target': 'note.txt'})
    assert 'github_pat' not in moved and 'A1b2C3d4' not in moved, moved
    assert moved == 'note.txt'

    narrator = ap.ProgressNarrator()
    for tool, kwargs in (('web_search', {'query': _LONG_GITHUB_PAT}),
                         ('exec_shell', {'recipe_id': _LONG_GITHUB_PAT}),
                         ('fs_read', {'path': '/home/u/' + _LONG_GITHUB_PAT + '.txt'})):
        lines = narrator.narrate(ap.start_progress(tool, kwargs))
        lines += narrator.narrate(ap.result_progress(tool, kwargs, ok=True))
        for line in lines:
            assert 'github_pat' not in line and 'A1b2C3d4' not in line, line
            assert _LONG_GITHUB_PAT[:16] not in line, line


def test_web_fetch_target_shows_the_host_never_the_url_userinfo():
    """网页目标只留**主机名**：URL 里的用户名密码（userinfo）一个字都不许上屏/落盘。

    旧实现用正则抠 `://` 之后的整段（authority），`https://alice:rosebud99@example.com/p`
    于是把 `alice:rosebud99@example.com` 原样播报出去——start 事件在网络执行**之前**
    发出，所以网络接受与否都不影响泄露，而且这行会随回答写进会话文件。
    现在按 `urlsplit(...).hostname` 取主机名；含 userinfo 的候选整段留空（连主机名都不显示）。
    """
    cases = (
        # (参数, 期望播报, 说明)
        ('https://alice:rosebud99@example.com/page', '', '用户名+密码'),
        ('https://alice@example.com/page', '', '只有用户名'),
        ('alice:rosebud99@example.com/page', '', '缺 scheme 的 userinfo'),
        ('https://example.com:8443/page?q=1', 'example.com', '端口与查询串都丢掉'),
        ('https://[2001:db8::1]:8443/page', '2001:db8::1', 'IPv6 字面量'),
        ('https://[2001:db8::1]/page', '2001:db8::1', 'IPv6 无端口'),
        ('example.com/page?q=1', 'example.com', '缺 scheme'),
        ('example.com', 'example.com', '只有主机名'),
        ('https://example.com', 'example.com', '只有主机名带 scheme'),
        ('', '', '空参数'),
    )
    for url, expected, why in cases:
        got = ap.target_of('web_fetch', {'url': url})
        assert got == expected, (why, url, got, expected)
        for secret in ('rosebud99', 'alice', '@'):
            assert secret not in got, (why, url, got)

    # 走完整播报：authority/userinfo 不许出现在任何一行里
    narrator = ap.ProgressNarrator()
    for url, _expected, why in cases:
        lines = narrator.narrate(ap.start_progress('web_fetch', {'url': url}))
        lines += narrator.narrate(ap.result_progress('web_fetch', {'url': url}, ok=True))
        for line in lines:
            assert 'rosebud99' not in line and 'alice' not in line, (why, line)


def test_normal_targets_still_show_up_after_the_credential_gate():
    """反证：凭据闸不许把正常目标一起吃掉（否则播报变成一串没有信息量的行）。"""
    assert ap.target_of('web_search', {'query': '明天天气 北京'}) == '明天天气 北京'
    assert ap.target_of('fs_read', {'path': '/home/u/notes.txt'}) == 'notes.txt'
    assert ap.target_of('web_fetch', {'url': 'https://example.com/a/b?q=1'}) == 'example.com'
    assert ap.target_of('exec_shell', {'recipe_id': 'py_version'}) == 'py_version'
    long_query = '很长的搜索词' * 10
    assert ap.target_of('web_search', {'query': long_query}) == (
        long_query[:ap._QUERY_CHARS] + '…')


def test_guard_matches_scene_fragments_not_only_the_whole_card():
    """场景卡是「海底咖啡馆，窗边有一张红桌子」这种多段文本：泄露一段也算越界。"""
    scene = '海底咖啡馆，窗边有一张红桌子'
    assert ap.validate_public_status('我去海底咖啡馆翻翻资料', guard=(scene,)) == ''
    assert ap.validate_public_status('窗边有一张红桌子旁边坐着谁', guard=(scene,)) == ''
    assert ap.validate_public_status(scene + '里坐坐', guard=(scene,)) == '', '整串命中照旧'
    # 判据落在**实体片段**上，不是任意子串：正常播报不许被误杀
    assert ap.validate_public_status(
        '我把窗边的桌子擦了一下，顺便读完了资料', guard=(scene,)) != ''


def test_guard_splits_on_plain_spaces_too():
    """场景卡用**普通空格**分段时也必须拆开比对（分隔符里补了空格/全角空格）。

    卡片是「海底咖啡馆 窗边有红桌子」这种空格分隔的形态时，旧的分隔符只有
    `\\r\\n\\t`：`_collapse` 只把多个空白折成一个，不拆分，于是播报只泄露其中一段
    就照样放行。
    """
    card = '海底咖啡馆 窗边有红桌子'
    assert ap.validate_public_status('我正在海底咖啡馆翻资料', guard=(card,)) == ''
    assert ap.validate_public_status('窗边有红桌子就先坐那', guard=(card,)) == ''
    # 全角空格同样算边界
    wide = '海底咖啡馆\u3000窗边有红桌子'
    assert ap.validate_public_status('我在海底咖啡馆等你', guard=(wide,)) == ''
    # 折空白不会拆出一堆空片段（多空格 / 制表符混排）
    pieces = ap._guard_fragments('海底咖啡馆   窗边有红桌子\t坐着')
    assert '' not in pieces and all(piece.strip() == piece for piece in pieces), pieces
    assert pieces == ('海底咖啡馆 窗边有红桌子 坐着',) + (
        '海底咖啡馆', '窗边有红桌子', '坐着'), pieces
    assert ap._guard_fragments('   ') == ()
    # 片段阈值照旧：空格拆出来的短片段（3 字以内）不许单独判越界
    assert ap.validate_public_status('我刚把红桌子擦了', guard=('红桌子 海底咖啡馆',)) != ''


def test_guard_fragment_threshold_pins_the_false_kill_boundary():
    """3 字片段不许单独当判据（「桌子」「海底」太通用），整串仍然照旧算命中。"""
    assert ap.GUARD_FRAGMENT_MIN == 4
    card = '红桌子，海底咖啡馆'
    # 「红桌子」(3 字) 单独出现不判越界
    assert ap.validate_public_status('我刚把红桌子擦了', guard=(card,)) != ''
    # 「海底咖啡馆」(5 字) 命中
    assert ap.validate_public_status('我刚在海底咖啡馆坐下', guard=(card,)) == ''
    # 整张卡就是一个 3 字短语时，整串比对仍然生效（旧口径）
    assert ap.validate_public_status('我刚擦了红桌子', guard=('红桌子',)) == ''


def test_character_names_are_guarded_without_the_length_threshold():
    """人物姓名与场景名词是**不同敏感度**：姓名不做 4 字阈值，场景保持阈值。

    `roleplay_cast`（人物卡）里的名字通常就 2-3 个字（「李明」「王芳」）。走场景卡
    那条 4 字阈值，播报只要说出「李明」就一路放行——真名上屏且随回答落盘。人物名误杀
    的代价只是这一轮退回中性状态行，可接受；场景卡里的通用名词（「桌子」）误杀代价高，
    所以两条规矩分开：`guard`（宽松，4 字阈值）与 `guard_strict`（严格，任何非空片段）。
    """
    cast = '李明，王芳'
    # 严格口径：拆出来的每个非空片段都算命中
    for line in ('李明在旁边看着', '我先问王芳', '李明、王芳都在', cast + '都在'):
        assert ap.validate_public_status(line, guard_strict=(cast,)) == '', line
    # 宽松口径（场景）对同一个 2 字姓名放行——这就是本条缺陷的形态，两种口径必须都留着
    assert ap.validate_public_status('李明在旁边看着', guard=(cast,)) != '', (
        '场景口径的 4 字阈值不该判 2 字姓名（它守的是「桌子」这类通用名词）')

    # 场景口径照旧：通用名词不判越界（严格档只给人物卡用；场景走的是下面这条宽松档）
    scene = '海底咖啡馆，窗边有红桌子'
    assert ap.validate_public_status('我刚把桌子擦了', guard=(scene,)) != ''

    # 两条口径同时给：任一命中即拒
    assert ap.validate_public_status('王芳说好', guard=(scene,), guard_strict=(cast,)) == ''
    assert ap.validate_public_status('我去海底咖啡馆', guard=(scene,),
                                     guard_strict=(cast,)) == ''


def test_roleplay_cast_reaches_the_provider_as_a_strict_guard(workspace):
    """装配缝：人物卡以 `guard_strict` 交给 provider，播报里出现名字 → 弃用模型句子。"""
    with _FakeEndpoint([
        _tool_round('李明在旁边看着呢',
                    _tool_call('c1', 'fs_list', {'path': str(workspace)})),
        _no_tools(),
        _answer('ok'),
    ]) as ep:
        out = _run(_agent_config(ep.url, workspace, strict_guard=('李明，王芳',)))
    lines = _statuses(out)
    assert not any('李明' in line for line in lines), lines
    assert any('正在查看目录' in line for line in lines), '越界句子要回落到中性真实状态'

    # 反证：场景卡里的通用名词不许被误杀（播报照旧用模型那句）
    with _FakeEndpoint([
        _tool_round('我先把桌子擦了',
                    _tool_call('c1', 'fs_list', {'path': str(workspace)})),
        _no_tools(),
        _answer('ok'),
    ]) as ep:
        out = _run(_agent_config(ep.url, workspace, guard=('海底咖啡馆，窗边有红桌子',)))
    assert any('我先把桌子擦了' in line for line in _statuses(out)), '场景名词被误杀了'


def test_the_modern_chat_window_hands_the_cast_in_as_a_strict_guard(tmp_path, monkeypatch):
    """装配点（4.5.0 改口径）：现代窗**不再构造 agent 运行环境**，也没有播报档。

    原始不变量是"人物卡进严格档、场景卡进宽松档"——那是对话还挂着 Personal Agent
    工具、并有播报面的年代。工具面搬去肥鱼助手之后对话侧没有播报，guard 无处可去；
    本用例改钉新不变量：真 `ChatWindow.send_message` 里 provider 拿到的 `agent` 是
    None、严格档不存在，而场景卡/人物卡照旧进 system。
    """
    from pet.chat.widgets import ChatWindow
    from pet.config import Config

    _qapp()
    config = Config(tmp_path)
    config.data["roleplay_enabled"] = True
    config.data["roleplay_scene"] = "海底咖啡馆，窗边有红桌子"
    config.data["roleplay_cast"] = "李明，王芳"
    window = ChatWindow(config, "shenshen")
    captured: list = []
    record_requests(monkeypatch, window, lambda messages, cfg: captured.append(cfg))
    try:
        window.input.setPlainText("你好")
        send_and_wait(window, window.send_message)
        assert captured, "发送路径没有被走到"
        sent_config = captured[0]
        assert sent_config.agent is None, "4.5.0 起现代窗不再构造 AgentRuntime"
        assert getattr(sent_config, "agent_status_guard_strict", ()) == ()
    finally:
        window.close()
        window.deleteLater()


def test_aside_quota_keeps_inner_voice_from_becoming_a_cot_dump():
    """括号心声只许一小句：两对括号或超长括号都不合格（不许伪装成思考过程）。"""
    assert ap.validate_public_status('我去翻翻那页纸（才不是想干活呢）') != ''
    assert ap.validate_public_status('翻一页（顺便）想一想（再顺便）') == ''
    long_aside = '我这就去看（' + '想' * (ap.STATUS_ASIDE_MAX_CHARS + 1) + '）'
    assert ap.validate_public_status(long_aside) == ''
    assert ap.aside_count('我去看（嗯）') == 1  # 一条播报只许一对括号


def test_attach_voice_only_applies_to_start_events():
    start = ap.start_progress('fs_read', {'path': 'a/b.txt'})
    result = ap.result_progress('fs_read', {'path': 'a/b.txt'}, ok=True)
    assert ap.attach_voice(start, '我去翻翻那页纸').voice == '我去翻翻那页纸'
    assert ap.attach_voice(result, '读完了').voice == ''
    assert ap.ProgressNarrator().narrate(ap.attach_voice(start, '我去翻翻那页纸'))[0] == '📁 我去翻翻那页纸'
    # 高风险动作不挂台词（先说事实）
    sober = ap.start_progress('exec_shell', {'recipe_id': 'git_status'})
    assert ap.attach_voice(sober, '我这就去跑').voice == ''


# ---------------------------------------------------------------- 5. 节流 / 取消

def test_narrator_caps_lines_and_merges_repeat_successes():
    narrator = ap.ProgressNarrator()
    lines = []
    for index in range(6):
        lines.extend(narrator.narrate(ap.start_progress('fs_read', {'path': f'f{index}.txt'})))
        lines.extend(narrator.narrate(ap.result_progress('fs_read', {'path': f'f{index}.txt'},
                                                         ok=True)))
    lines.extend(narrator.flush())
    merged = [line for line in lines if '又完成' in line]
    assert merged, '连续同类成功要被合并成一句计数，不能逐条刷屏'
    assert len(lines) <= ap.MAX_LINES_PER_TURN + 3
    # 失败不受节流限制：上限用尽之后仍然必须如实报出来
    over = ap.ProgressNarrator()
    for index in range(ap.MAX_LINES_PER_TURN + 5):
        over.narrate(ap.start_progress('fs_list', {'path': f'd{index}'}))
    late_fail = over.narrate(ap.result_progress('fs_read', {}, ok=False, code='fs_not_found'))
    assert late_fail and '没成功' in late_fail[-1]


def test_cancelled_line_only_when_work_was_reported():
    quiet = ap.ProgressNarrator()
    assert quiet.cancelled() == (), '还没报过活儿时停下不该凭空多一行'
    busy = ap.ProgressNarrator()
    busy.narrate(ap.start_progress('fs_read', {'path': 'a.txt'}))
    line = busy.cancelled()[0]
    assert line.startswith('⏹') and '没做完' in line


# ---------------------------------------------------------------- 6. 隐私 / 兼容

def test_progress_never_leaks_paths_bodies_or_secrets():
    narrator = ap.ProgressNarrator()
    start = ap.start_progress('fs_read', {'path': r'C:\Users\me\Desktop\secret\说明.txt'})
    remembered = ap.start_progress('memory_remember', {'text': '我的密码是 hunter2'})
    searched = ap.start_progress('web_search', {'query': 'q' * 200})
    lines = (narrator.narrate(start) + narrator.narrate(remembered)
             + narrator.narrate(searched))
    blob = ' '.join(lines)
    assert '说明.txt' in blob
    assert 'C:\\' not in blob and 'Desktop' not in blob and 'secret' not in blob
    assert 'hunter2' not in blob and '密码' not in blob
    assert '…' in blob  # 长查询按上限截断


def test_k4_discovery_tools_narrate_without_leaking_paths():
    """K4 发现类工具的播报行：有图标、有动作名，但**不带路径正文**。

    这些行会随回答写进 `ChatMessage.activity` 并落盘：`fs_grep` 的检索词、批量读取
    的文件名都属于用户内容，播报只给「在做什么」和真实计数。
    """
    narrator = ap.ProgressNarrator()
    find_start = ap.start_progress('fs_find', {'path': r'C:\Users\me\Desktop\报表\x.docx',
                                              'pattern': '*.py'})
    grep_start = ap.start_progress('fs_grep', {'path': '/home/u/notes/日记.md',
                                              'pattern': '密钥在这里'})
    many_start = ap.start_progress('fs_read_many', {'paths': ['a.py', 'b.py', 'c.py']})
    lines = (narrator.narrate(find_start) + narrator.narrate(grep_start)
             + narrator.narrate(many_start))
    blob = ' '.join(lines)
    assert '查找文件' in blob and '检索内容' in blob and '批量读取' in blob
    assert '3 个文件' in blob
    # 只留最后一段名字（与 fs_read/fs_list 同一口径）：父目录一律不上播报
    assert 'x.docx' in blob and '日记.md' in blob
    assert 'C:\\' not in blob and '/home/' not in blob and 'Desktop' not in blob
    assert 'notes' not in blob
    # 检索词属于用户内容，一个字符都不进播报
    assert '密钥' not in blob
    # 批量读取只说「几个文件」，不逐个点名
    assert 'a.py' not in blob and 'b.py' not in blob

    ok = ap.result_progress('fs_grep', {'path': 'a.txt', 'pattern': 'TODO'},
                            ok=True, detail='2 条命中')
    fail = ap.result_progress('fs_read_many', {'paths': ['a.txt']},
                              ok=False, code='fs_read_many_partial')
    text = ' '.join(narrator.narrate(ok) + narrator.narrate(fail))
    assert '2 条命中' in text
    assert '有文件没读成' in text, '原因码必须翻成人话，不许把部分失败说成成功'


def test_line_bucket_keeps_old_and_new_glyphs_classified():
    assert ap.line_bucket('🔍 正在搜索：天气') == 'search'
    assert ap.line_bucket('📄 正在阅读：a.com') == 'search'
    assert ap.line_bucket('📁 正在读取文件：a.txt') == 'tool'
    assert ap.line_bucket('🧠 记下了') == 'tool'
    assert ap.line_bucket('❗ 读取文件没成功：文件不在这里') == 'tool'
    assert ap.line_bucket('🚫 跑一条命令被拦下：你拒绝了') == 'tool'
    assert ap.line_bucket('⏹ 已停下，这一轮没做完') == 'tool'
    # K4B 的删除图标也是工具行（它不能落进 search 档，否则面板摘要会把它当联网）
    assert ap.line_bucket('🗑️ 已移入删除区:旧报告.txt') == 'tool'
    assert ap.line_bucket('我已经把资料整理好了') == ''


def test_old_session_activity_lines_still_restore():
    """旧会话里的老格式 activity 行原样读回、原样归类（旧格式兼容）。"""
    from pet.chat.models import ChatMessage

    old = ChatMessage.from_dict({
        'role': 'assistant', 'content': '答', 'created_at': '2026-09-12T08:00:00+00:00',
        'message_id': 'm', 'activity': ['🔍 正在搜索：x', '　找到 1 条结果'],
    })
    assert old.activity == ['🔍 正在搜索：x', '　找到 1 条结果']
    assert ap.line_bucket(old.activity[0]) == 'search'
    again = ChatMessage.from_dict(json.loads(json.dumps(old.to_dict())))
    assert again.activity == old.activity


def test_thinking_summary_treats_new_tool_glyphs_as_tools():
    """新图标（写/编辑/撤销/屏幕/执行/失败/拒绝）在面板摘要里算「调工具」，不算联网。"""
    from pet.chat.widgets import MessageBubble

    app = _qapp()
    bubble = MessageBubble('assistant', '')
    for line in ('✍️ 写完 a.txt', '👀 看完了屏幕', '🖥️ 跑完 git_status',
                 '❗ 读取文件没成功：文件不在这里'):
        bubble.add_activity(line)
    bubble.finish_thinking()
    app.processEvents()
    label = bubble.thinking_toggle.text()
    assert '工具' in label and '联网' not in label
    bubble.deleteLater()
    app.processEvents()


# ---------------------------------------------------------------- 7. 装配缝

class _StubConfig:
    """``build_agent_runtime`` 只需 get/dir：用它验证人设与禁播片段真的被装进运行环境。"""

    dir = '.'

    def __init__(self, values):
        self._values = dict(values)

    def get(self, key, default=None):
        return self._values.get(key, default)


def test_build_agent_runtime_carries_status_guard_and_progress(monkeypatch):
    monkeypatch.setattr(at, 'fs_roots_from_config', lambda raw: ())
    runtime = at.build_agent_runtime(
        _StubConfig({}), '', status_guard=('海底咖啡馆', '', None))
    assert runtime is not None
    assert runtime.status_guard == ('海底咖啡馆',)
    assert isinstance(runtime.progress, ap.ProgressNarrator)
    # 私人 system prompt 不下传：运行环境上没有这个口子
    assert not hasattr(runtime, 'persona_brief')


def _qapp():
    from PySide6.QtWidgets import QApplication

    return QApplication.instance() or QApplication([])


# ---------------------------------------------------------------- 8. 错误状态行

def test_provider_error_text_never_reaches_activity_with_a_credential(workspace):
    """服务端错误正文里的密钥不许进 status（那些行会随回答落盘）。

    真实形态：planner 首个请求收到 500，`error.message` 回显了服务端看到的 API key；
    首轮失败后降级直接回答。那条 status 行原来**绕过**播报凭据闸（它是 provider 直接
    拼的字符串，没走 `ProgressNarrator`），于是密钥进了 `ChatMessage.activity` 并落盘。
    失败本身必须照实说（不许静默吞掉），只是不带原文。
    """
    secret = 'sk-proj-' + 'Q7w8E9r0T1y2U3i4O5p6A7s8D9f0G1h2J3k4L5z6'
    message = f'Incorrect API key provided: {secret}. You can find your API key at ...'
    with _FakeEndpoint([
        *(('http', 500, message) for _ in range(SAME_PROVIDER_ATTEMPTS)),
        _answer('好的，我直接回答'),
    ]) as ep:
        out = _run(_agent_config(ep.url, workspace))
    lines = _statuses(out)
    assert lines, '失败必须留下可见的状态行'
    joined = '\n'.join(lines)
    assert secret not in joined, joined
    assert 'sk-proj' not in joined, joined
    assert 'Q7w8E9r0' not in joined, joined
    # 失败这件事仍然看得见（不允许为了"安全"把失败吞成什么都没发生）
    assert any(('不可用' in line or '失败' in line) for line in lines), lines
    # 回答照常产出（降级成功），activity 里不含密钥
    assert ''.join(item for item in out if isinstance(item, str)) == '好的，我直接回答'


def test_error_detail_helper_scrubs_credentials_and_keeps_the_reason():
    """`_safe_error_detail` 是 HTTP 错误正文的唯一入口：命中凭据 → 整段替换成安全摘要。"""
    from pet.chat import providers

    secret = 'sk-proj-' + 'Z9y8X7w6V5u4T3s2R1q0P9o8N7m6L5k4J3i2H1g0'
    raw = json.dumps({'error': {'message': f'401 bad key {secret}'}})
    detail = providers._safe_error_detail(raw)  # noqa: SLF001
    assert secret not in detail and 'sk-proj' not in detail, detail
    assert '凭据' in detail, f'安全摘要要说清为什么被隐去：{detail}'
    # 干净的错误正文原样保留（用户要看得懂到底哪里错了）
    clean = providers._safe_error_detail(json.dumps({'error': {'message': '模型不存在'}}))
    assert clean == '模型不存在'
    # 非 JSON 正文同样过闸
    plain = providers._safe_error_detail(f'upstream said: {secret}')
    assert secret not in plain and plain, plain


# ---------------------------------------------------------------- 9. 边界分支（第四轮复审）

def test_the_classic_chat_window_hands_both_guards_to_the_provider(tmp_path, monkeypatch):
    """装配点（4.5.0 改口径）：经典窗**不再构造 agent 运行环境**，因此也没有播报档。

    原始不变量是"经典窗必须把人物卡交严格档、场景卡留在宽松档"——那是在 AI 对话
    还挂着 Personal Agent 工具、并有播报面的年代。工具面搬去肥鱼助手之后，对话侧
    没有播报，guard 无处可去；本用例改钉新不变量：经典窗发送路径同样**不构造运行
    环境**，而场景卡/人物卡照旧进 system（扮演能力不变）。
    """
    from pet.chat.legacy_widgets import ChatWindow as LegacyChatWindow
    from pet.config import Config

    _qapp()
    config = Config(tmp_path)
    config.data["roleplay_enabled"] = True
    config.data["roleplay_scene"] = "海底咖啡馆，窗边有红桌子"
    config.data["roleplay_cast"] = "李明，王芳"
    window = LegacyChatWindow(config, "shenshen")
    captured: list = []
    record_requests(monkeypatch, window, lambda messages, cfg: captured.append(cfg))
    try:
        window.input.setPlainText("你好")
        send_and_wait(window, window.send_message)
        assert captured, "发送路径没有被走到"
        sent_config = captured[0]
        assert sent_config.agent is None, "4.5.0 起经典窗也不再构造 AgentRuntime"
        assert getattr(sent_config, "agent_status_guard_strict", ()) == ()
    finally:
        window.close()
        window.deleteLater()


def test_a_later_tool_round_failure_is_reported_not_swallowed(workspace):
    """第二轮的 planner 失败必须留一条可见事实，不许静默改用已有资料。

    旧实现只对**首轮**失败播报，`round_no > 0` 的 `ProviderError` 直接 `break`——
    用户看到的是"第一轮工具成功后一切正常"，实际第二轮根本没跑成。
    """
    secret = 'sk-proj-' + 'M4n5B6v7C8x9Z0l1K2j3H4g5F6d7S8a9P0o1I2u3'
    with _FakeEndpoint([
        _tool_round('', _tool_call('c1', 'fs_list', {'path': str(workspace)})),
        # 规划轮 500 走同 provider 有界重试：按 attempt 数把错误响应排满，
        # 用尽之后才降级成"用已有资料回答"。
        *(('http', 500, f'Incorrect API key provided: {secret}.')
          for _ in range(SAME_PROVIDER_ATTEMPTS)),
        _answer('好的，我按已有资料回答'),
    ]) as ep:
        out = _run(_agent_config(ep.url, workspace))
    lines = _statuses(out)
    joined = '\n'.join(lines)
    assert any('第 2 轮' in line and '失败' in line for line in lines), (
        f'第二轮失败必须有一条看得见的行：{lines}')
    assert '已有资料' in joined, f'要写清「改用已有资料回答」：{lines}'
    # 服务端正文同样过凭据闸（这一行会随回答落盘）
    assert secret not in joined and 'sk-proj' not in joined and 'M4n5B6v7' not in joined, joined
    # 回答照常产出（降级成功）
    assert ''.join(item for item in out if isinstance(item, str)) == '好的，我按已有资料回答'


def test_the_chat_registry_refuses_a_null_write_content(workspace, tmp_path):
    """聊天注册表这条路也要挡住 `content: null`（它不经过调度器的 runner）。

    真实触发：已启用写工具，模型返回 `fs_write` 且 `content` 为 `null`。旧行为是
    「备份旧文件 → 覆写为空 → 报成功」。显式空串 ``""`` 是合法写空文件。
    """
    write_root = workspace.parent / 'workspace'
    write_root.mkdir(exist_ok=True)
    note = write_root / 'notes.txt'
    note.write_text('重要内容', encoding='utf-8')

    def _write_config(url):
        config = ProviderConfig('t', base_url=url, model='m')
        config.web_search = WebSearchSettings(enabled=False)
        config.agent = at.AgentRuntime(fs_roots=(workspace,), write_root=write_root,
                                       progress=ap.ProgressNarrator())
        config.agent_status_guard_strict = ()
        return config

    with _FakeEndpoint([
        _tool_round('', _tool_call('c1', 'fs_write', {'path': 'notes.txt', 'content': None})),
        _no_tools(),
        _answer('好的'),
    ]) as ep:
        out = _run(_write_config(ep.url))
    lines = _statuses(out)
    assert any('参数' in line for line in lines), lines
    assert note.read_text(encoding='utf-8') == '重要内容', '被拒的写调用不许动文件'

    with _FakeEndpoint([
        _tool_round('', _tool_call('c2', 'fs_write', {'path': 'notes.txt', 'content': ''})),
        _no_tools(),
        _answer('好的'),
    ]) as ep:
        _run(_write_config(ep.url))
    assert note.read_text(encoding='utf-8') == '', '显式空串照旧写空文件'


def test_web_fetch_target_only_ever_shows_a_validated_http_host():
    """播报只许出现**验证过的 HTTP(S) 主机名**；验证不了就留空。

    `_host_only` 原来只解析不验证：`urlsplit` 不把反斜杠当路径分隔符，于是
    `https://example.com\\private-note` 的 hostname 里带着 `\\private-note` 被播报出去
    （start 事件在**执行前**发出，且这行会随回答落盘）。非 http(s) scheme 也没有统一
    拒绝。判据：不认识就退化成空串——宁可少显示一句。
    """
    cases = (
        # (url, 期望播报, 说明)
        ('https://example.com\\private-note', '', '反斜杠把路径塞进 hostname'),
        ('example.com\\private-note', '', '无反斜杠 scheme 的同一形态'),
        ('javascript:alert(document.cookie)', '', 'javascript: 伪协议'),
        ('javascript://example.com/%0aalert(1)', '', '伪协议带 //'),
        ('file:///etc/passwd', '', 'file:// 本地文件'),
        ('file://example.com/etc/passwd', '', 'file:// 带主机名'),
        ('ftp://example.com/pub/file', '', 'ftp:// 非 HTTP(S)'),
        ('data:text/html,<b>x</b>', '', 'data: 伪协议'),
        ('https://exa mple.com/page', '', '主机名里有空格'),
        ('https://exa%6dple.com/page', '', '主机名里有百分号编码'),
        ('https://user:pw@example.com/', '', '含 userinfo（旧口径保持整段留空）'),
        ('https://[2001:db8::1]:8443/page', '2001:db8::1', 'IPv6 字面量带端口'),
        ('http://93.184.216.34/x', '93.184.216.34', 'IPv4 字面量'),
        ('https://example.com/a/b?q=1#f', 'example.com', '路径/查询串/片段都丢掉'),
        ('HTTPS://Example.COM/Path', 'example.com', 'scheme 大小写无关、主机名归一化'),
        ('example.com:8443/page', 'example.com', '缺 scheme 的 host:port'),
        ('localhost:8000/health', 'localhost', '单标签主机名'),
        ('https://example.com', 'example.com', '只有主机名'),
        ('', '', '空参数'),
        ('/home/user/notes.txt', '', '纯路径没有主机'),
        ('C:\\Users\\me\\notes.txt', '', 'Windows 绝对路径'),
    )
    for url, expected, why in cases:
        got = ap.target_of('web_fetch', {'url': url})
        assert got == expected, (why, url, got, expected)

    # 走完整播报：所有畸形形态都不许出现在任何一行里
    narrator = ap.ProgressNarrator()
    for url, _expected, why in cases:
        lines = narrator.narrate(ap.start_progress('web_fetch', {'url': url}))
        lines += narrator.narrate(ap.result_progress('web_fetch', {'url': url}, ok=True))
        for line in lines:
            for leaked in ('private-note', 'passwd', 'alert(', 'text/html', '@', '\\'):
                assert leaked not in line, (why, url, line)
# ------------------------------------------------------------------ K3 任务账本
def test_todo_write_has_a_progress_spec_and_its_detail_is_the_line():
    """账本工具沿用既有播报口径：图标/动作名/完成说法都在同一张表里。"""
    assert ap.spec_for('todo_write').glyph == '📋'
    assert ap.spec_for('todo_write').label == '更新任务账本'
    assert ap.line_bucket('📋 共 3 项 · 待办 1 · 完成 1') == 'tool'
    progress = ap.result_progress(
        'todo_write', {}, ok=True, detail='共 3 项 · 进行中「修 add()」· 待办 1 · 完成 1')
    lines = ap.ProgressNarrator().narrate(progress)
    assert lines == ('📋 共 3 项 · 进行中「修 add()」· 待办 1 · 完成 1',)
    # 计划正文不进 target（target 只放文件名/主机名这类短目标）
    assert ap.target_of('todo_write', {'items': [{'text': '修 add()'}]}) == ''


@pytest.mark.parametrize('code, expected', [
    ('plan_too_many', '清单最多 12 条'),
    ('plan_duplicate', '有两项内容重复'),
    ('plan_empty_text', '有一项没写内容'),
    ('plan_invalid_status', '状态只能是待办/进行中/完成'),
    ('plan_multiple_in_progress', '同时只能有一个进行中'),
    ('plan_credential', '账本里不许写凭据'),
    ('plan_path', '账本里不许写绝对路径'),
    ('plan_write_failed', '账本没写进磁盘'),
])
def test_plan_reason_codes_have_plain_language(code, expected):
    assert ap.reason_text(code) == expected
    assert ap.reason_text(code, denied=False) != code


def test_failed_todo_update_never_reads_as_success():
    progress = ap.result_progress('todo_write', {}, ok=False, code='plan_too_many')
    assert progress.phase == ap.PHASE_FAIL
    line = ap.ProgressNarrator().narrate(progress)[0]
    assert '没成功' in line
    assert '待办' not in line and '完成' not in line


# ------------------------------------------------------------------ P1 播报名册补齐
#: `ask_user` 的全部原因码。**从内核常量取，不抄字面量**：`agent_ask` 加一个码，
#: 这一份清单跟着长，下面每条用例也跟着红——"新码没进表"不可能悄悄发生。
ASK_CODES = tuple(
    value for name, value in sorted(vars(agent_ask).items())
    if name.startswith('CODE_') and isinstance(value, str))


def test_ask_user_has_its_own_progress_spec_instead_of_the_default_tool_line():
    """`ask_user` 进 `TOOL_SPECS`：动作名说「提问」，不再笼统「正在调用工具」。"""
    spec = ap.spec_for('ask_user')
    assert spec is not ap._OTHER_SPEC, 'ask_user 必须有自己的口径，不许走默认那条'
    assert spec.label == '提问'
    assert spec.done == '问完了'
    assert spec.kind == ap.KIND_OTHER, '它既不是读也不是写/跑，归到「其他」那一档'
    # glyph 取的是**通用工具 glyph**（`_OTHER_SPEC.glyph`）。原因不是省事：助手面板的
    # 步骤 glyph 是闭集（`pet/assistant/cards._STEP_GLYPHS`，属 `pet/assistant/**`，
    # 本批禁改），`❓` 不在其中——用它这一行会掉出步骤条、emoji 会漏进正文（实测见
    # `docs/PR-REPORT-PROGRESS-VOCAB-2026-10-31.md`）。闭集扩了之后换 glyph 是一行。
    assert spec.glyph == ap._OTHER_SPEC.glyph


def test_ask_user_start_line_names_the_action_never_the_question():
    """问句正文属于隐私：播报只说「正在提问」，一个字都不带问题内容。"""
    lines = ap.ProgressNarrator().narrate(
        ap.start_progress('ask_user', {'question': '用户家的门牌号是多少'}))
    assert lines == (f'{ap.spec_for("ask_user").glyph} 正在提问',), lines
    assert ap.target_of('ask_user', {'question': '门牌号是多少'}) == ''
    assert ap.target_of('ask_user', {'question': '门牌号', 'options': ['蓝']}) == ''


def test_every_ask_reason_code_reads_as_plain_language():
    """十个原因码一个不落：上屏的是人话，不是 `ask_no_surface` 这种英文码。"""
    assert len(ASK_CODES) >= 10, ASK_CODES
    for code in ASK_CODES:
        sentence = ap.ASK_REASON_TEXT[code]
        assert sentence and not sentence.isascii(), (code, sentence)
        assert ap.reason_text(code) == sentence, code
        # 两张文案表都答得出来：将来判档换了（失败 ↔ 拒绝），文案不会掉回英文码。
        assert ap.reason_text(code, denied=True) == sentence, code
        line = ap.ProgressNarrator().narrate(
            ap.result_progress('ask_user', {'question': '这题怎么答'}, ok=False,
                               code=code))[0]
        assert code not in line, f'原因码原样上屏了：{line!r}'
        assert sentence in line, f'没有换成一句人话：{line!r}'


def test_the_core_ask_wording_is_one_sentence_with_the_panel_fallback():
    """同一件事只有一句可见措辞：核心表与界面兜底**逐字相同**。

    为什么必须相等：老会话落盘的 `activity` 行里还留着原因码，重开时由界面侧的
    `ask_card.readable_step` 换成句子；新会话走核心表。两处不同 = 同一件事在
    "老会话"与"新会话"里说两句不同的话。
    """
    from pet.assistant import ask_card as ask_card_mod

    assert ask_card_mod.CODE_TEXTS == ap.ASK_REASON_TEXT
    assert set(ask_card_mod.CODE_TEXTS) == set(ASK_CODES)


def test_ask_codes_stay_in_the_failure_bucket_not_the_gate_bucket():
    """ask 码**不**进 `DENIED_CODES`：可见契约是「提问没成功：…」。

    这不是漏了——`DENIED_CODES` 决定的是"被闸门拦下"这一档，同时还要被
    `pet.chat.terminal_reason` 的两个集合覆盖（`tests/test_assistant_terminal_codes.py`
    钉住）。把"没问到答案"改判成"被拦下"会同时改掉面板上那句已经被用例钉住的
    可见措辞；要改是产品裁决，不是补表。
    """
    for code in ASK_CODES:
        assert code not in ap.DENIED_CODES, code
        assert ap.phase_of(False, code) == ap.PHASE_FAIL, code
        line = ap.ProgressNarrator().narrate(
            ap.result_progress('ask_user', {'question': 'x'}, ok=False, code=code))[0]
        assert '没成功' in line, line


def test_plan_mode_readonly_is_a_gate_denial_with_the_panel_wording():
    """只读期的拒绝：`🚫 被拦下` + 一句人话，不再是 `❗ 没成功：plan_mode_readonly`。"""
    from pet.assistant import plan_mode as plan_mode_mod

    code = plan_mode_mod.CODE_READONLY
    assert code in ap.DENIED_CODES
    assert ap.DENIED_TEXT[code] == plan_mode_mod.READONLY_STEP_TEXT
    assert ap.phase_of(False, code) == ap.PHASE_DENIED
    line = ap.ProgressNarrator().narrate(
        ap.result_progress('fs_write', {'path': 'notes.txt'}, ok=False, code=code))[0]
    assert line.startswith('🚫'), line
    assert code not in line and '计划模式' in line, line
    assert '没成功' not in line, line


def test_the_panel_fallbacks_are_live_but_become_no_ops_for_the_new_lines():
    """面板侧那两道 `readable_step` **必须留着**，补表之后对**新行**自动变 no-op。

    它们是给**已经落盘的旧行**兜底的：老会话里的 activity 还带着英文码，重开时只有
    它们能换成人话。所以判据不是"删掉它们"，而是"新行进来时一个字都不动"。
    """
    from pet.assistant import ask_card as ask_card_mod
    from pet.assistant import plan_mode as plan_mode_mod

    lines = []
    for code in ASK_CODES:
        lines.extend(ap.ProgressNarrator().narrate(
            ap.result_progress('ask_user', {'question': '这题怎么答'}, ok=False,
                               code=code)))
    lines.extend(ap.ProgressNarrator().narrate(
        ap.result_progress('fs_write', {'path': 'notes.txt'}, ok=False,
                           code=plan_mode_mod.CODE_READONLY)))
    assert len(lines) == len(ASK_CODES) + 1, lines
    for line in lines:
        assert ask_card_mod.readable_step(line) == line, line
        assert plan_mode_mod.readable_step(line) == line, line
    # 旧行（还带着码）仍然被它们救回来——兜底不是装饰
    old = '🛠 调用工具没成功：ask_no_surface'
    assert ask_card_mod.readable_step(old) != old
    old_plan = '🛠 写文件没成功：plan_mode_readonly'
    assert plan_mode_mod.readable_step(old_plan) != old_plan


def test_the_ask_lines_stay_step_lines_in_the_assistant_panel():
    """glyph 留在助手面板的步骤 glyph 闭集里：进行中/完成/失败行仍是"步骤行"。"""
    from pet.assistant import cards as cards_mod

    glyph = ap.spec_for('ask_user').glyph
    start = ap.ProgressNarrator().narrate(ap.start_progress('ask_user', {'question': 'x'}))
    assert cards_mod.split_step_glyph(start[0])[0] == glyph, start
    for progress in (ap.start_progress('ask_user', {'question': 'x'}),
                     ap.result_progress('ask_user', {'question': 'x'}, ok=True),
                     ap.result_progress('ask_user', {'question': 'x'}, ok=False,
                                        code=agent_ask.CODE_TIMEOUT)):
        line = ap.ProgressNarrator().narrate(progress)[0]
        assert cards_mod.line_is_step(line), line
        assert cards_mod.split_step_glyph(line)[0], f'glyph 没被认出来：{line!r}'
    assert ap.line_bucket(f'{glyph} 正在提问') == 'tool'
    assert ap.line_bucket('❗ 提问没成功：没等到回答（时间到了）') == 'tool'


# ------------------------------------------------------------------ P2-a 播报词的归属
#: 同一图标下"读类完成词"能被**另一档工具那一轮的播报**原样说开头，`step_tool_kind`
#: 就会把那条播报认成读（`cards.file_fact` 于是写下"只做了查看和读取"）。第三轮复审用
#: 682 种组合扫出最后 8 种：`⏰` 下 `schedule_list` 的完成词是 `看完了`，而
#: `schedule_create/cancel/pause/resume` 允许挂人设播报 ⇒ 播报恰好以 `看完了` 开头、
#: 这一轮又在结果行之前失败的那次，卡上写「只做了查看和读取，文件没有被改动」。
#: 判据是"专属"：读类完成词必须与它**自己的**标签共享一段 ≥2 字的主题词——只有动作
#: 一个字的说法（`看完了` / `读完`）谁都说得出来，不算专属。
READ_KINDS = (ap.KIND_READ, ap.KIND_SEARCH)


def _topic_shared(done: str, label: str) -> str:
    """`done` 与 `label` 共享的最长 ≥2 字片段（空串 = 这个完成词没有主题词）。"""
    for size in range(len(done), 1, -1):
        for start in range(0, len(done) - size + 1):
            piece = done[start:start + size]
            if piece in label:
                return piece
    return ""


def test_a_read_done_word_is_never_speakable_by_a_narratable_tool_on_the_same_glyph():
    """P2-a 守卫：同一个图标下，读类工具的完成词必须是它自己才说得出的说法。"""
    collisions: list[str] = []
    for tool, spec in ap.TOOL_SPECS.items():
        if spec.kind not in READ_KINDS:
            continue
        # 播报只挂给不在 `SOBER_TOOLS` 里的工具（`attach_voice`），所以只有同一图标下
        # 存在这样一档**写/其他类**工具时，才存在"它说的话被认成读"的撞面。
        narratable = sorted(
            other for other, other_spec in ap.TOOL_SPECS.items()
            if other_spec.glyph == spec.glyph
            and other_spec.kind not in READ_KINDS
            and other not in ap.SOBER_TOOLS)
        if not narratable:
            continue
        collisions.append(f"{tool}{spec.done}⊂{narratable}")
        assert _topic_shared(spec.done, spec.label), (
            f"{tool} 的完成词 {spec.done!r} 没有自己的主题词（标签是 {spec.label!r}），"
            f"同图标下 {narratable} 的人设播报可以原样说开头 ⇒ 那条播报会被认成读")
    assert collisions, "这条守卫扫了个空：没有任何图标的读类完成词存在撞面"


# ---------------------------------------------------------------- F1 编排/状态行
#: f-string 里的可变片段在判据里填这个（形状按 `.+` 匹配，填什么都行）。
_FILLER = "X"


def _status_argument_texts(node) -> list:
    """`StreamEvent('status', X)` 的 X 若是字面量，返回它会变成的那些文本。

    只认字面量：`Name` / 调用（播报器渲染出来的工具行、`finishing_line`）**不是**
    编排文案，不归这张表管，也不该被它管。
    """
    import ast

    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return [node.value]
    if isinstance(node, ast.JoinedStr):
        parts = []
        for value in node.values:
            if isinstance(value, ast.Constant):
                parts.append(str(value.value))
            else:
                parts.append(_FILLER)
        return ["".join(parts)]
    if isinstance(node, ast.IfExp):
        return _status_argument_texts(node.body) + _status_argument_texts(node.orelse)
    return []


def _status_literal_texts(source: str) -> list:
    """源码里每一条 `StreamEvent('status', <字面量>)` 会产出的文本（含条件表达式的两支）。"""
    import ast

    texts: list = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if not (isinstance(func, ast.Name) and func.id == "StreamEvent"):
            continue
        if len(node.args) < 2:
            continue
        kind = node.args[0]
        if not (isinstance(kind, ast.Constant) and kind.value == "status"):
            continue
        texts.extend(_status_argument_texts(node.args[1]))
    return texts


def test_every_status_literal_is_registered_as_orchestration():
    """F1 守卫：`providers` 里每一条**字面量** status 行都必须登记进编排表。

    为什么要有这条守卫：这些行没有工具 glyph、`step_tool_kind` 认不出，`cards.file_fact`
    靠 `ap.is_orchestration_line` 把它们与"认不出的工具"分开。漏登记的方向是安全的
    （退化成"不说"），但那正是 F1 本身——失败卡上那句真话又被顶掉了。新写的 status
    文案要么登记（编排事实），要么改成经 `ProgressNarrator` 渲染的工具行（那就不是
    字面量，也不会被这条守卫扫到）。
    """
    from pathlib import Path

    from pet.chat import providers as pv

    source = Path(pv.__file__).read_text(encoding="utf-8")
    texts = _status_literal_texts(source)
    assert len(texts) >= 8, f"这条守卫扫到的样本太少（{len(texts)}），判据可能失灵：{texts}"
    missing = [text for text in texts if not ap.is_orchestration_line(text)]
    assert missing == [], f"这些 status 字面量没有登记成编排/状态行：{missing}"


def test_no_narrated_tool_line_is_classified_as_orchestration():
    """反向守卫（防"新加工具被编排表吞掉"）：每个工具的真实播报行都不许算编排。

    加工具只需在 `TOOL_SPECS` 登记，这条用例自动把它算进来——它的开始/成功/失败三种
    播报行都必须仍被当成**工具行**，否则那个工具留下的步骤会被 `file_fact` 跳过。
    """
    narratable = sorted(ap.TOOL_SPECS)
    assert len(narratable) >= 20, narratable
    swallowed = []
    for tool in narratable:
        narrator = ap.ProgressNarrator()
        for progress in (ap.start_progress(tool, {}),
                         ap.result_progress(tool, {}, ok=True),
                         ap.result_progress(tool, {}, ok=False, code="tool_fake_failure")):
            for line in narrator.narrate(progress):
                if ap.is_orchestration_line(line):
                    swallowed.append((tool, line))
    assert swallowed == [], swallowed


def test_orchestration_lines_say_nothing_but_also_never_excuse_a_real_step():
    """`is_orchestration_line` 只认登记过的形状：停下/截断/工具行一律 `False`。"""
    assert ap.is_orchestration_line("正在判断是否需要使用工具…") is True
    assert ap.is_orchestration_line("") is False
    for line in ("⏹ 已停下，这一轮没做完",
                 "…后面还有步骤，先不逐条报了",
                 "已按用户要求停下（未完成）",
                 "📁 正在复制",
                 "📁 fs_copy 这一步已经做完（停下之后完成的，结果有效）",
                 "我没有动过你的文件"):
        assert ap.is_orchestration_line(line) is False, line
