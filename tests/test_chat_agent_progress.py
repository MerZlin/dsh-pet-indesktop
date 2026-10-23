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

from pet.chat import agent_progress as ap
from pet.chat import agent_tools as at
from pet.chat.models import ProviderConfig, WebSearchSettings
from pet.chat.providers import OpenAICompatibleProvider, StreamEvent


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
                if kind == 'json':
                    out = json.dumps({'choices': [{'message': rest[0]}]}, ensure_ascii=False).encode()
                else:
                    out = b''.join(
                        b'data: ' + json.dumps({'choices': [item]}, ensure_ascii=False).encode() + b'\n\n'
                        for item in rest[0]) + b'data: [DONE]\n\n'
                self.send_response(200)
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


def _agent_config(url, workspace, *, guard=(), memory_path=None):
    runtime = at.AgentRuntime(
        fs_roots=(workspace,),
        memory_path=memory_path,
        status_guard=tuple(guard),
        progress=ap.ProgressNarrator(),
    )
    config = ProviderConfig('t', base_url=url, model='m')
    config.web_search = WebSearchSettings(enabled=False)
    config.agent = runtime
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


def test_line_bucket_keeps_old_and_new_glyphs_classified():
    assert ap.line_bucket('🔍 正在搜索：天气') == 'search'
    assert ap.line_bucket('📄 正在阅读：a.com') == 'search'
    assert ap.line_bucket('📁 正在读取文件：a.txt') == 'tool'
    assert ap.line_bucket('🧠 记下了') == 'tool'
    assert ap.line_bucket('❗ 读取文件没成功：文件不在这里') == 'tool'
    assert ap.line_bucket('🚫 跑一条命令被拦下：你拒绝了') == 'tool'
    assert ap.line_bucket('⏹ 已停下，这一轮没做完') == 'tool'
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
