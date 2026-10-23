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


def _agent_config(url, workspace, *, guard=()):
    runtime = at.AgentRuntime(
        fs_roots=(workspace,),
        status_guard=tuple(guard),
        progress=ap.ProgressNarrator(),
    )
    config = ProviderConfig('t', base_url=url, model='m')
    config.web_search = WebSearchSettings(enabled=False)
    config.agent = runtime
    return config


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
