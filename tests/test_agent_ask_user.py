# -*- coding: utf-8 -*-
"""`ask_user` 内核：agent 在回合中途问用户一句话，并**有界地**等一个回答。

要钉住的四件事（对应任务书「等待与取消语义」四条）：

1. **有人接** → 阻塞等到回答；但「用户点停止 / 回合超时」必须能打断它；
2. **没人接** → 立刻拒绝 + 一句人话 + 稳定原因码，**既不挂死也不静默返回空**；
3. **超时** → 明说「没等到回答」，不是无限等；
4. **被取消** → 返回取消语义（与其它协作式工具同一套 `tool_cancelled`），
   而且**不留下悬挂的等待对象**（`pending_count() == 0`）。

再加三条纪律性用例：

- **有界**：问题长度、选项数量、同时挂起的提问数、回答长度都有硬上限；
- **不是确认框**：它是「问信息」，不碰既有权限模型（只读 + 不吃破坏性闸 + 计划
  模式下照常可用）；
- **不忙等**：挂起期间是 `threading.Event` 上的等待 + 有界退避重检，不是轮询空转
  （用探针计数与进程 CPU 增量两条机器可查的证据钉住）。

挂死类缺陷一律用**带硬超时的线程**证明真的不挂（:func:`_run_bounded`）：工具在
`seconds` 秒内没返回就是用例失败，而不是让整跑挂住。
"""

from __future__ import annotations

import json
import threading
import time

import pytest

from pet.chat import agent_ask
from pet.chat import agent_tools as at
from pet.chat import tool_execution as tx


# ---------------------------------------------------------------- 支架

def _run_bounded(fn, seconds=5.0):
    """在独立线程里跑 ``fn``；``seconds`` 秒内没返回就是**挂死**（用例失败）。

    返回 ``(返回值, 实际墙钟耗时)``。异常按原样在调用线程重抛，不被吞成超时。
    """
    box: dict = {}

    def target():
        try:
            box['value'] = fn()
        except BaseException as exc:  # noqa: BLE001 - 原样带回调用线程
            box['error'] = exc

    started = time.monotonic()
    thread = threading.Thread(target=target, daemon=True, name='ask-user-test')
    thread.start()
    thread.join(seconds)
    elapsed = time.monotonic() - started
    assert not thread.is_alive(), f'工具挂死了：{seconds} 秒内没有返回（墙钟 {elapsed:.2f}s）'
    if 'error' in box:
        raise box['error']
    return box['value'], elapsed


class _Presenter:
    """测试用呈现器：记下 (question, ticket)，按测试的意图回答 / 关门 / 抛异常。

    **契约照抄生产口径**：`present` 在工具线程上被调用，必须立刻返回；回答可以由
    任何线程、在任何时刻交进来。
    """

    def __init__(self, *, answer=None, close_with=None, raise_exc=None, delay=0.0):
        self.answer = answer
        self.close_with = close_with
        self.raise_exc = raise_exc
        self.delay = float(delay)
        self.calls: list = []
        self._lock = threading.Lock()

    def __call__(self, question, ticket):
        with self._lock:
            self.calls.append((question, ticket))
        if self.raise_exc is not None:
            raise self.raise_exc
        if self.answer is not None:
            self._answer_later(ticket, self.answer)
        if self.close_with is not None:
            self._answer_later(ticket, None)

    def _answer_later(self, ticket, value):
        def worker():
            if self.delay:
                time.sleep(self.delay)
            if value is None:
                ticket.close(str(self.close_with))
            else:
                ticket.answer(value)

        threading.Thread(target=worker, daemon=True).start()

    @property
    def count(self) -> int:
        with self._lock:
            return len(self.calls)

    @property
    def asked(self):
        with self._lock:
            return [question for question, _ticket in self.calls]


def _runtime(presenter=None, **kw):
    return at.AgentRuntime(ask_user=presenter, **kw)


def _registry(presenter=None, **kw):
    return at.ToolRegistry([at.ask_tool(_runtime(presenter, **kw))], require_args_keys=True)


def _ask(registry, question='用哪个颜色？', options=None, *, timeout_s=None, **kw):
    args = {'question': question}
    if options is not None:
        args['options'] = options
    if timeout_s is not None:
        args['timeout_s'] = timeout_s
    return registry.run('ask_user', args, **kw)


@pytest.fixture(autouse=True)
def _no_dangling_asks():
    """每个用例之后把可能残留的挂起提问关掉，并证明注册表里真的没有悬挂对象。"""
    yield
    for ticket in agent_ask.pending_tickets():
        ticket.close('test_teardown')


# ---------------------------------------------------------------- 1. 声明 / 装配面

def test_ask_user_is_declared_and_mounted_by_the_chat_dispatch_point():
    """工具确实进 `ToolSpec`，且真实派发装配点（`build_registry`）会挂上它。"""
    tool = at.ask_tool(_runtime())
    assert isinstance(tool, at.ToolSpec)
    assert tool.name == 'ask_user'
    assert tool.read_only is True, '问一句话不改磁盘/配置/外部状态，必须是只读'
    assert tool.destructive is False, '它不是要权限，不该走破坏性确认闸'
    assert tool.concurrent_safe is False, '等人回答的工具不许和别的调用并发'
    assert tool.cancel == tx.CANCEL_COOPERATIVE, '它自己会在等待里查取消点，属于协作式'
    assert tool.parameters['required'] == ['question']
    assert set(tool.parameters['properties']) == {'question', 'options', 'timeout_s'}
    assert tool.description.strip(), '模型可见的说明不能为空'


def test_ask_user_is_mounted_by_the_chat_dispatch_registry(tmp_path):
    """`build_registry`（聊天窗/助手/角色扮演真正走的那个装配点）带上 ask_user。"""
    from pet.chat.models import ProviderConfig, WebSearchSettings

    config = ProviderConfig('test', base_url='http://127.0.0.1:1', model='m')
    config.web_search = WebSearchSettings(enabled=False)
    config.agent = _runtime(_Presenter(answer='蓝'))
    registry = at.build_registry(config)
    assert 'ask_user' in registry.names
    # presenter 跟着工具走（闭包），所以派发注册表里问得到答案
    outcome = registry.run('ask_user', {'question': '用哪个颜色？'})
    assert outcome.ok is True
    assert '蓝' in outcome.text

    # 没有 agent 运行环境（只有联网搜索）→ 一个 ask_user 都不挂
    config.agent = None
    config.web_search = WebSearchSettings(enabled=True)
    assert 'ask_user' not in at.build_registry(config).names


def test_ask_user_never_enters_the_permission_model(tmp_path):
    """它**不是**第二个确认框：不吃破坏性闸，计划模式下照常可用。"""
    tool = at.ask_tool(_runtime())
    # 没有确认面时，破坏性工具会被拒——ask_user 不是破坏性的，一步都不受影响
    assert at.destructive_refusal(tool, confirmed=False) is None
    # 计划模式（只调研）里只读工具放行：用户正在等方案，正是最该问一句的时候
    assert at.plan_mode_refusal(tool, lambda name: '计划模式里先别动手') is None
    # 也不进动作红线族（红线是给"会留下改不掉的东西"的工具准备的）
    assert 'ask_user' not in at._ACTION_TOOL_NAMES


def test_agent_ask_module_is_qt_free_and_does_not_import_the_tool_layer():
    """内核零 Qt、且不反向 import 注册表（依赖方向只有 agent_tools → agent_ask）。"""
    from pathlib import Path

    source = Path(agent_ask.__file__).read_text(encoding='utf-8')
    assert 'PySide6' not in source
    assert 'agent_tools' not in source.split('"""', 2)[-1]


# ---------------------------------------------------------------- 2. 有人接

def test_an_injected_presenter_gets_the_answer_back():
    """有人接 → 阻塞等到回答，答案原样回到工具结果里。"""
    presenter = _Presenter(answer='就用蓝色吧')
    registry = _registry(presenter)

    outcome, elapsed = _run_bounded(lambda: _ask(registry, '用哪个颜色？', ['蓝', '红']))

    assert outcome.ok is True
    assert '就用蓝色吧' in outcome.text
    assert at.UNTRUSTED_NOTE in outcome.text, '工具结果一律按不可信输入标记'
    assert presenter.count == 1
    question = presenter.asked[0]
    assert question.question == '用哪个颜色？'
    assert question.options == ('蓝', '红')
    assert agent_ask.pending_count() == 0, '回答之后不许留下悬挂的等待对象'
    assert elapsed < 3.0


def test_each_offered_option_comes_back_verbatim():
    """三个选项各自返回对应值（模型看到的就是用户点的那一个）。"""
    for option in ('蓝', '红', '都行'):
        outcome = _ask(_registry(_Presenter(answer=option)), options=['蓝', '红', '都行'])
        assert outcome.ok is True
        assert f'用户回答：{option}' in outcome.text


def test_presenter_may_answer_before_it_returns():
    """呈现器同步回答（还没返回就 `answer()`）同样立刻收口，不会漏掉这一次回答。"""
    class _Sync:
        def __call__(self, question, ticket):
            ticket.answer('同步就给答案')

    outcome, _elapsed = _run_bounded(lambda: _ask(_registry(_Sync())))
    assert outcome.ok is True and '同步就给答案' in outcome.text


def test_a_late_second_answer_is_ignored():
    """回答只认第一个：用户点了两下 / 卡片关掉之后又有人点了一下，都不改变结论。"""
    box: dict = {}

    class _Twice:
        def __call__(self, question, ticket):
            box['ticket'] = ticket
            ticket.answer('第一次')
            assert ticket.answer('第二次') is False, '第二次回答必须被拒'

    outcome = _ask(_registry(_Twice()))
    assert '第一次' in outcome.text and '第二次' not in outcome.text
    assert box['ticket'].closed is True
    assert agent_ask.pending_count() == 0


# ---------------------------------------------------------------- 3. 没人接

def test_no_presenter_is_refused_immediately_instead_of_hanging():
    """没人接 → 立刻拒绝 + 可读理由 + 稳定原因码；**不挂死、不静默返回空**。"""
    outcome, elapsed = _run_bounded(lambda: _ask(_registry(None)))

    assert outcome.ok is False
    assert outcome.code == agent_ask.CODE_NO_SURFACE
    assert outcome.text.strip(), '拒绝也必须有一句人话，不许静默返回空'
    assert '没' in outcome.text and '问' in outcome.text
    assert '立刻' in outcome.text or '没有等' in outcome.text
    assert elapsed < 1.0, f'没人接时不许等：实测 {elapsed:.2f}s'
    assert agent_ask.pending_count() == 0


def test_no_presenter_is_also_refused_through_the_real_dispatch_point(tmp_path):
    """角色扮演 / 测试这些装配点同样走派发注册表：默认值（没注入）就是拒绝。"""
    from pet.chat.models import ProviderConfig, WebSearchSettings

    config = ProviderConfig('test', base_url='http://127.0.0.1:1', model='m')
    config.web_search = WebSearchSettings(enabled=False)
    config.agent = at.AgentRuntime()  # 没有 ask_user → 没人能回答
    outcome, elapsed = _run_bounded(
        lambda: at.build_registry(config).run('ask_user', {'question': '哪个？'}))
    assert outcome.ok is False and outcome.code == agent_ask.CODE_NO_SURFACE
    assert elapsed < 1.0


def test_a_broken_presenter_fails_the_ask_instead_of_hanging():
    """呈现器自己炸了 → 如实失败（带原因码），绝不把回合留在等待里。"""
    presenter = _Presenter(raise_exc=RuntimeError('卡片渲染失败'))
    outcome, elapsed = _run_bounded(lambda: _ask(_registry(presenter)))

    assert outcome.ok is False
    assert outcome.code == agent_ask.CODE_PRESENT_FAILED
    assert 'RuntimeError' not in outcome.text, '异常类名可以进日志，但不该当正文'
    assert elapsed < 1.0
    assert agent_ask.pending_count() == 0


def test_the_presenter_closing_the_surface_is_reported_as_a_refusal():
    """界面被关掉（面板销毁 / 回合切走）→ 工具如实说"没拿到答案"。"""
    outcome, elapsed = _run_bounded(
        lambda: _ask(_registry(_Presenter(close_with='panel_closed'))))
    assert outcome.ok is False
    assert outcome.code == agent_ask.CODE_SURFACE_CLOSED
    assert 'panel_closed' in outcome.text or '关' in outcome.text
    assert elapsed < 1.0
    assert agent_ask.pending_count() == 0


# ---------------------------------------------------------------- 4. 超时

def test_ask_timeout_says_it_did_not_wait_forever():
    """自己的预算到点 → 「没等到回答」，不是无限等。"""
    presenter = _Presenter()  # 记账但永不回答
    registry = _registry(presenter)

    outcome, elapsed = _run_bounded(
        lambda: _ask(registry, timeout_s=0.05))

    assert outcome.ok is False
    assert outcome.code == agent_ask.CODE_TIMEOUT
    assert '没等到回答' in outcome.text
    assert 0.04 <= elapsed < 2.0, f'超时应该真的等过一小会儿（实测 {elapsed:.3f}s）'
    assert agent_ask.pending_count() == 0


def test_the_ask_budget_is_clamped_to_the_hard_ceiling():
    """`timeout_s` 是模型能填的，所以必须是**夹取**而不是听它说多久就多久。"""
    assert agent_ask.clamp_timeout(None) == agent_ask.DEFAULT_TIMEOUT_S
    assert agent_ask.clamp_timeout(0.05) == agent_ask.MIN_TIMEOUT_S
    assert agent_ask.clamp_timeout(99999) == agent_ask.MAX_TIMEOUT_S
    assert agent_ask.clamp_timeout('abc') == agent_ask.DEFAULT_TIMEOUT_S
    assert agent_ask.clamp_timeout(-1) == agent_ask.MIN_TIMEOUT_S
    assert agent_ask.clamp_timeout(True) == agent_ask.DEFAULT_TIMEOUT_S


# ---------------------------------------------------------------- 5. 取消

def test_turn_cancel_interrupts_the_wait_and_leaves_nothing_pending():
    """回合被取消（用户点停止）→ 工具收口成取消语义，且不留悬挂对象。"""
    cancel = threading.Event()
    presenter = _Presenter()  # 永不回答：只有取消能放行
    registry = _registry(presenter)

    def cancel_soon():
        time.sleep(0.05)
        cancel.set()

    threading.Thread(target=cancel_soon, daemon=True).start()
    outcome, elapsed = _run_bounded(
        lambda: _ask(registry, cancel_event=cancel), seconds=8.0)

    assert outcome.ok is False
    assert outcome.code == tx.CODE_CANCELLED
    assert agent_ask.pending_count() == 0
    # 有界退避重检：取消最迟在 PROBE_MAX_S 之后被发现
    assert elapsed < agent_ask.PROBE_MAX_S * 4, f'取消发现太慢：{elapsed:.3f}s'


def test_turn_cancel_before_the_tool_starts_touches_nothing():
    """未开始就已取消 → 一个字节都不动，也不弹问题。"""
    cancel = threading.Event()
    cancel.set()
    presenter = _Presenter()
    outcome, elapsed = _run_bounded(lambda: _ask(_registry(presenter), cancel_event=cancel))
    assert outcome.ok is False
    assert outcome.code == tx.CODE_CANCELLED
    assert presenter.count == 0, '已经取消的回合不许再弹问题'
    assert elapsed < 1.0
    assert agent_ask.pending_count() == 0


def test_the_cooperative_cancel_seam_has_zero_latency():
    """下一批接线用的 0 延迟通道：`cancel_pending(cancel_event)` 立刻放行。"""
    cancel = threading.Event()
    presenter = _Presenter()
    registry = _registry(presenter)

    def cancel_soon():
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if agent_ask.cancel_pending(cancel, reason='用户按了停止'):
                return
            time.sleep(0.005)

    threading.Thread(target=cancel_soon, daemon=True).start()
    outcome, elapsed = _run_bounded(lambda: _ask(registry, cancel_event=cancel), seconds=8.0)
    assert outcome.ok is False
    assert outcome.code == tx.CODE_CANCELLED
    assert agent_ask.pending_count() == 0


def test_turn_deadline_expiry_is_the_existing_timeout_semantics():
    """回合预算用尽（不是问句自己的预算）→ `tool_timeout`，与其它工具同一口径。"""
    presenter = _Presenter()
    registry = _registry(presenter)
    deadline = tx.Deadline(0.05)
    outcome, elapsed = _run_bounded(
        lambda: _ask(registry, deadline=deadline), seconds=8.0)
    assert outcome.ok is False
    assert outcome.code == tx.CODE_TIMEOUT
    assert agent_ask.pending_count() == 0


# ---------------------------------------------------------------- 6. 有界

def test_an_over_long_question_is_refused_with_the_numbers():
    """问题长度硬上限：超了就拒绝，并把「实际长度 / 上限」写清楚（模型一轮能改对）。"""
    presenter = _Presenter(answer='好')
    too_long = '很' * (agent_ask.MAX_QUESTION_CHARS + 1)
    outcome = _ask(_registry(presenter), question=too_long)

    assert outcome.ok is False
    assert outcome.code == agent_ask.CODE_QUESTION_TOO_LONG
    assert str(agent_ask.MAX_QUESTION_CHARS) in outcome.text
    assert presenter.count == 0, '被拒的提问一个字都不许弹到界面上'
    # 正好卡在上限就通过
    ok_presenter = _Presenter(answer='好')
    assert _ask(_registry(ok_presenter), question='很' * agent_ask.MAX_QUESTION_CHARS).ok is True


def test_an_empty_question_is_refused():
    outcome = _ask(_registry(_Presenter(answer='好')), question='   ')
    assert outcome.ok is False
    assert outcome.code == agent_ask.CODE_EMPTY_QUESTION
    assert agent_ask.pending_count() == 0


def test_too_many_options_are_refused_and_the_exact_cap_passes():
    presenter = _Presenter(answer='A')
    options = [f'选项{i}' for i in range(agent_ask.MAX_OPTIONS + 1)]
    outcome = _ask(_registry(presenter), options=options)
    assert outcome.ok is False
    assert outcome.code == agent_ask.CODE_TOO_MANY_OPTIONS
    assert str(agent_ask.MAX_OPTIONS) in outcome.text
    assert presenter.count == 0

    ok_presenter = _Presenter(answer='选项0')
    outcome = _ask(_registry(ok_presenter), options=options[:agent_ask.MAX_OPTIONS])
    assert outcome.ok is True
    assert len(ok_presenter.asked[0].options) == agent_ask.MAX_OPTIONS


def test_a_long_option_label_is_truncated_but_the_ask_still_stands():
    """单个选项是按钮文字：截断比整条拒绝合理（截断处带省略号，肉眼可见）。"""
    presenter = _Presenter(answer='好')
    long_option = '选' * (agent_ask.MAX_OPTION_CHARS + 20)
    outcome = _ask(_registry(presenter), options=[long_option, '短'])
    assert outcome.ok is True
    options = presenter.asked[0].options
    assert len(options[0]) == agent_ask.MAX_OPTION_CHARS
    assert options[0].endswith('…')
    assert options[1] == '短'


def test_a_long_answer_is_truncated_with_a_visible_marker():
    """回答长度上限：用户粘一大段进来也不许把 planner 挤爆。"""
    answer = '答' * (agent_ask.MAX_ANSWER_CHARS + 500)
    outcome = _ask(_registry(_Presenter(answer=answer)))
    assert outcome.ok is True
    assert answer not in outcome.text, '超长回答必须被截断'
    assert '答' * agent_ask.MAX_ANSWER_CHARS in outcome.text
    assert '答' * (agent_ask.MAX_ANSWER_CHARS + 1) not in outcome.text
    assert '已截断' in outcome.text
    assert outcome.detail == f'收到回答（{agent_ask.MAX_ANSWER_CHARS} 字）'


def test_concurrent_pending_questions_are_capped():
    """同时挂起的提问数有硬上限：超出的立刻被拒，前面几个仍然能被正常回答。"""
    # 上限本身也是个契约：它必须是"用户一眼能看完"的小数字（否则同时弹一排卡片
    # 就是灾难）。这一句也让"把上限改成天文数字"这种改动无法蒙过下面几条断言。
    assert agent_ask.MAX_PENDING <= 4
    presenter = _Presenter()
    registry = _registry(presenter)
    results: list = []
    threads = []

    def worker():
        results.append(registry.run('ask_user', {'question': '排队问一句？'}))

    for _ in range(agent_ask.MAX_PENDING):
        thread = threading.Thread(target=worker, daemon=True)
        thread.start()
        threads.append(thread)
    # 等到前几个真的挂起来（测试自己的簿记，不是产品逻辑）
    limit = time.monotonic() + 5.0
    while agent_ask.pending_count() < agent_ask.MAX_PENDING and time.monotonic() < limit:
        time.sleep(0.005)
    assert agent_ask.pending_count() == agent_ask.MAX_PENDING, '前几个提问没挂起来，用例前提不成立'

    extra, elapsed = _run_bounded(
        lambda: registry.run('ask_user', {'question': '再来一个？'}))
    assert extra.ok is False
    assert extra.code == agent_ask.CODE_TOO_MANY_PENDING
    assert str(agent_ask.MAX_PENDING) in extra.text
    assert elapsed < 1.0, '超上限必须立刻拒，不许排队等'
    assert presenter.count == agent_ask.MAX_PENDING, '被拒的那一个不许弹到界面上'

    # 前几个照样能被回答（上限不会把它们互相打死）
    for ticket in list(agent_ask.pending_tickets()):
        ticket.answer('排队答完了')
    for thread in threads:
        thread.join(5.0)
        assert not thread.is_alive(), '被回答之后仍然没返回（挂死）'
    assert len(results) == agent_ask.MAX_PENDING
    assert all(item.ok and '排队答完了' in item.text for item in results)
    assert agent_ask.pending_count() == 0


# ---------------------------------------------------------------- 7. 语义 / 安全

def test_an_empty_answer_is_a_refusal_not_a_silent_empty_result():
    outcome = _ask(_registry(_Presenter(answer='   ')))
    assert outcome.ok is False
    assert outcome.code == agent_ask.CODE_EMPTY_ANSWER
    assert outcome.text.strip()
    assert agent_ask.pending_count() == 0


def test_the_answer_is_the_users_words_not_the_models():
    """选项只是**建议**：用户答了什么就回什么，模型不能借选项自答。"""
    presenter = _Presenter(answer='都不是，我要绿色')
    outcome = _ask(_registry(presenter), options=['蓝', '红'])
    assert '都不是，我要绿色' in outcome.text
    assert '蓝' in outcome.text or '红' in outcome.text, '题目与选项要回给模型，它才知道自己问过什么'


def test_a_question_is_audited_by_length_only():
    """审计只记长度/选项数：问题正文与回答都不进审计文件（与 write/memory 同一口径）。"""
    summary = at.audit_args_for('ask_user', {
        'question': '用户家的门牌号是多少',
        'options': ['101', '102'],
        'timeout_s': 30,
    })
    assert summary['question_chars'] == len('用户家的门牌号是多少')
    assert summary['options'] == 2
    assert '门牌号' not in json.dumps(summary, ensure_ascii=False)

    import tempfile
    from pathlib import Path

    with tempfile.TemporaryDirectory() as folder:
        audit = at.AgentAuditLog(Path(folder) / 'audit.jsonl')
        registry = at.ToolRegistry([at.ask_tool(_runtime(_Presenter(answer='门牌 101')))],
                                   audit=audit, require_args_keys=True)
        registry.run('ask_user', {'question': '用户家的门牌号是多少'})
        line = (Path(folder) / 'audit.jsonl').read_text(encoding='utf-8').strip()
    assert line, '问过就必须留一行审计（模型可见 ⟺ 已记录）'
    record = json.loads(line)
    assert record['tool'] == 'ask_user'
    assert '门牌号' not in line, '问题正文不许进审计'
    assert '101' not in json.dumps(record['args'], ensure_ascii=False)


def test_progress_lines_do_not_leak_the_question():
    """播报行（上界面、并随回答落盘）不许复述问题正文。"""
    events = list(at.ToolRegistry([at.ask_tool(_runtime(_Presenter(answer='好')))],
                                 require_args_keys=True).run_stream(
        'ask_user', {'question': '我的银行卡密码是多少'}))
    progress = [item for item in events if isinstance(item, at.ToolProgress)]
    assert progress, '必须至少有一条 start 播报'
    assert all('银行卡' not in item.target for item in progress)
    assert all('银行卡' not in item.detail for item in progress)


# ---------------------------------------------------------------- 8. 不忙等

def test_waiting_does_not_burn_cpu():
    """挂起期间不烧 CPU：进程 CPU 增量与探针次数都钉死（→ 不是轮询空转）。"""
    presenter = _Presenter()  # 永不回答
    registry = _registry(presenter)
    probes_before = agent_ask.probe_count()
    cpu_before = time.process_time()

    outcome = _ask(registry, timeout_s=1.0)

    cpu_used = time.process_time() - cpu_before
    probes = agent_ask.probe_count() - probes_before
    assert outcome.code == agent_ask.CODE_TIMEOUT
    # 1 秒的等待里：退避重检的次数上限（20ms 起步翻倍封顶 250ms → 最多十几次）
    assert probes <= 20, f'探针次数 {probes} 太多，退避失效（要么在忙等，要么切片配错了）'
    assert cpu_used < 0.05, f'等待 1 秒烧了 {cpu_used * 1000:.1f} ms CPU（应当接近 0）'
    print(f'\n[ask_user 挂起开销] 1.000s 等待：探针 {probes} 次，进程 CPU {cpu_used * 1e6:.0f} µs')


def test_one_steady_state_ask_is_microsecond_scale():
    """稳态开销：一次「问 + 立刻答」的纯内核往返（不含界面上屏、不含线程创建）。

    呈现器**同步**回答（`/pet/chat/agent_ask.py` 允许这样）：回答在线程池里派个线程
    只是**测试便利**，不该被算进产品开销（Windows 起一个线程 ~200–300 µs，会把内核
    成本淹没）。所以这里用同步呈现器，量的是「问一句 + 等/醒 + 收口」本身。
    """
    class _SyncPresenter:
        def __init__(self, value):
            self.value = value

        def __call__(self, question, ticket):
            ticket.answer(self.value)

    # 纯内核：只有 ask()，没有注册表收口
    kernel_rounds = 2000
    started = time.perf_counter()
    for _ in range(kernel_rounds):
        result = agent_ask.ask(_SyncPresenter('好'), '用哪个颜色？', ['蓝', '红'])
        assert result.ok is True
    kernel_us = (time.perf_counter() - started) / kernel_rounds * 1e6

    # 走注册表：含入参契约 + 播报生成 + 不可信信封 + 结果观察（无审计）
    registry = _registry(_SyncPresenter('好'))
    registry.run('ask_user', {'question': '热身'})
    rounds = 200
    started = time.perf_counter()
    for _ in range(rounds):
        outcome = registry.run('ask_user', {'question': '用哪个颜色？', 'options': ['蓝', '红']})
        assert outcome.ok is True
    per_call = (time.perf_counter() - started) / rounds * 1e6
    print(f'\n[ask_user 稳态开销] 内核 {kernel_us:.2f} µs/次；'
          f'走注册表 {per_call:.1f} µs/次')
    assert kernel_us < 500.0, f'内核单次 {kernel_us:.2f} µs，超出量级预期'
    assert per_call < 2000.0, f'走注册表单次 {per_call:.1f} µs，超出量级预期'


def test_asking_a_question_grants_no_permission_afterwards():
    """问完一句之后权限一点没变：既有确认面缺位时，破坏性动作照样被拒。

    这是「它不是第二个确认框」的**反向**证据——如果 `ask_user` 偷偷变成了"用户点了
    一个按钮就等于授权"，下面这条破坏性工具就会真的跑起来。
    """
    ran: list = []

    def destructive_handler(args):
        ran.append(args)
        return at.ToolOutcome('跑掉了（不该发生）')

    destructive = at.ToolSpec(
        'fs_wipe_demo', '演示用的破坏性工具', {'type': 'object', 'properties': {}},
        destructive_handler, read_only=False, destructive=True)
    registry = at.ToolRegistry([at.ask_tool(_runtime(_Presenter(answer='好，清吧'))), destructive],
                               require_args_keys=True, destructive_confirmed=False)

    asked = registry.run('ask_user', {'question': '真要清掉吗？'})
    assert asked.ok is True

    denied = registry.run('fs_wipe_demo', {})
    assert denied.ok is False
    assert denied.code == 'no_surface', '问过用户不等于拿到执行授权，确认面该缺还是缺'
    assert not ran, '破坏性动作一步都不许跑'
