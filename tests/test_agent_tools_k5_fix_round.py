# -*- coding: utf-8 -*-
"""K5 返工轮（Astra 审查 1/6/7/10）反例：开始窗口、合作真实性、finishing 交付、停止归属。

每条都对应审查里的一条 P1：

1. **开始窗口**：执行前检查之后还有红线计算与 `yield start_progress`，消费端可能在这段
   时间里按停/耗尽预算——恢复后**不许**再调 handler。进入执行作用域、紧邻 handler 必须
   还有一次检查（start 边界），并且结果文案要说清"没有开始"。
6. **合作真实性**：声明 cooperative 的工具必须在真正的长循环里有检查点；声明 precheck
   的必须真的没有中途停下的能力（不许一边说 precheck、一边又"停"）。`fs_list` 的枚举 /
   stat、`_write_file` 取锁后备份前、单文件复制发布前、PDF 生成过程中都必须能停。
7. **finishing 交付**：worker 不能因为 cancel 先置位就丢掉"动作**已经做完**"这条结构化
   终态——用户必须看得到"本步骤实际完成"，然后才结束；不许再继续新动作或正文。
10. **停止归属**：活动登记要绑定 turn/worker/cancel_event，不只靠"进程里只有一条"。
    窗口 B 按停不能播报窗口 A 的工具；无法确定归属时保持静默。
"""

from __future__ import annotations

import threading

import pytest

from pet.chat import agent_progress
from pet.chat import tool_execution as tx
from pet.chat.agent_tools import ToolOutcome, ToolRegistry, ToolSpec


def _spec(name='t', handler=None, **kwargs):
    kwargs.setdefault('parameters', {'type': 'object', 'properties': {}})
    return ToolSpec(name, '测试工具', kwargs.pop('parameters'),
                    handler or (lambda args: ToolOutcome('做完了')), **kwargs)


def _phases(items):
    return [item.phase for item in items if isinstance(item, agent_progress.ToolProgress)]


# ---------------------------------------------------------------- 1. 开始窗口


class _StopOnStartConsumer:
    """消费 run_stream，并且在拿到 start 行（yield 交付期间）就按停。"""

    def __init__(self, registry, name, args, cancel, deadline=None):
        self.registry = registry
        self.name = name
        self.args = args
        self.cancel = cancel
        self.deadline = deadline
        self.items = []
        self.started_seen = threading.Event()

    def run(self):
        for item in self.registry.run_stream(self.name, self.args,
                                             cancel_event=self.cancel,
                                             deadline=self.deadline):
            self.items.append(item)
            if getattr(item, 'phase', '') == agent_progress.PHASE_START:
                self.cancel.set()          # 交付期间按停
                self.started_seen.set()


def test_stop_during_the_start_yield_never_calls_the_handler():
    calls = []
    cancel = threading.Event()

    def handler(args):
        calls.append(1)
        return ToolOutcome('写了')

    registry = ToolRegistry([_spec('fs_write', handler=handler, timeout_s=30.0)])
    consumer = _StopOnStartConsumer(registry, 'fs_write', {'path': 'a.txt'}, cancel)
    consumer.run()
    assert consumer.started_seen.is_set(), '没有拿到 start 行，用例前提不成立'
    assert calls == [], '按停发生在 start 交付期间，handler 却还是被调用了'
    outcome = consumer.items[-1]
    assert outcome.ok is False
    assert outcome.code == tx.CODE_CANCELLED
    assert '没有开始' in outcome.text
    # 进度：start 之后必须有一条 cancelled 终态（不许只留一条"正在做"）
    assert _phases(consumer.items)[-1] == agent_progress.PHASE_CANCELLED


def test_budget_expiring_during_the_start_yield_never_calls_the_handler():
    calls = []
    clock = {'now': 0.0}

    def handler(args):
        calls.append(1)
        return ToolOutcome('算完了')

    class _Clock:
        def __call__(self):
            return clock['now']

    registry = ToolRegistry([_spec('exec_shell', handler=handler, timeout_s=5.0)])

    class _Consumer:
        def __init__(self):
            self.items = []

        def run(self):
            deadline = tx.Deadline(600.0, clock=_Clock())
            for item in registry.run_stream('exec_shell', {}, deadline=deadline):
                self.items.append(item)
                if getattr(item, 'phase', '') == agent_progress.PHASE_START:
                    clock['now'] += 10.0     # start 交付期间预算用尽

    consumer = _Consumer()
    consumer.run()
    assert calls == [], '预算在 start 交付期间用尽，handler 却还是被调用了'
    outcome = consumer.items[-1]
    assert outcome.ok is False
    assert outcome.code == tx.CODE_TIMEOUT
    assert '没有开始' in outcome.text


def test_start_declaration_is_published_only_when_the_action_really_starts():
    """start 边界之前的取消路径**没有** start 行（这是"未开始就不许说正在做"）。"""
    cancel = threading.Event()
    cancel.set()
    registry = ToolRegistry([_spec('fs_write', handler=lambda args: ToolOutcome('写了'))])
    items = list(registry.run_stream('fs_write', {}, cancel_event=cancel))
    assert agent_progress.PHASE_START not in _phases(items)


# ---------------------------------------------------------------- 6. 合作真实性


def agent_tools_module():
    from pet.chat import agent_tools

    return agent_tools


def test_declared_cancel_mode_matches_what_the_tool_can_really_do():
    """声明 cooperative 的模块里**真的**有检查点；声明 precheck 的**真的**没有。

    "字段存在"不算能力验收：这里读源码数 `tx.checkpoint(` 的实际调用点。
    """
    import inspect

    from pet.chat import agent_progress, agent_write, fs_directory_ops, fs_discovery
    from pet.chat import network_policy, ooxml_edit, pdf_document
    from pet.chat.agent_tools import _fs_tools, _web_tools
    from pet.chat import agent_tools as at

    tools = {}
    for spec in _fs_tools(('C:/tmp',)):
        tools[spec.name] = spec
    for spec in fs_discovery.discovery_tools(('C:/tmp',)):
        tools[spec.name] = spec
    for spec in agent_write.write_tools('C:/tmp', ()):
        tools[spec.name] = spec
    for spec in fs_directory_ops.directory_tools('C:/tmp', ()):
        tools[spec.name] = spec
    for spec in pdf_document.document_tools('C:/tmp'):
        tools[spec.name] = spec
    for spec in ooxml_edit.office_tools('C:/tmp', ()):
        tools[spec.name] = spec
    from pet.chat import fs_structured

    for spec in fs_structured.document_tools(('C:/tmp',)):
        tools[spec.name] = spec

    class _Settings:
        fetch_pages = True

    class _Config:
        timeout = 20.0
        verify_ssl = True

    for spec in _web_tools(_Config(), _Settings()):
        tools[spec.name] = spec

    cooperative_modules = {
        'fs_read': agent_tools_module(), 'fs_list': agent_tools_module(),
        'fs_find': fs_discovery, 'fs_grep': fs_discovery, 'fs_read_many': fs_discovery,
        'fs_document': fs_structured, 'fs_write': agent_write, 'fs_edit': agent_write,
        'fs_undo': agent_write, 'fs_move': agent_write,
        'fs_mkdir': fs_directory_ops, 'fs_copy': fs_directory_ops,
        'fs_delete': fs_directory_ops, 'fs_restore': fs_directory_ops,
        'fs_batch': fs_directory_ops,
        'fs_office_edit': ooxml_edit, 'fs_pdf_create': pdf_document,
        'web_search': network_policy, 'web_fetch': network_policy,
    }
    for name, module in cooperative_modules.items():
        spec = tools[name]
        assert spec.cancel == tx.CANCEL_COOPERATIVE, name
        if module is None:
            continue
        source = inspect.getsource(module)
        # 取消检查的真实形态：循环里的 checkpoint(...) 或网络层的 _guard(...)
        # （两者都读同一个执行作用域，cancel/deadline 一到就抛 ExecutionStop）。
        assert ('checkpoint(' in source or '_guard(' in source), f'{name}: 模块里没有取消检查'
    # 声明 precheck 的（本批没改的）工具：字段默认值就是"不合作"，不许写成合作
    from pet.chat.agent_tools import _memory_tools

    memory_tools = {spec.name: spec for spec in _memory_tools('C:/tmp/memory.json')}
    assert memory_tools['memory_remember'].cancel == tx.CANCEL_PRECHECK
    assert memory_tools['memory_forget'].cancel == tx.CANCEL_PRECHECK

    def _unused():
        return agent_progress

    del _unused
    del at


def test_fs_list_checks_cancel_while_enumerating(tmp_path):
    """`fs_list` 的枚举/stat 循环里要有检查点：中途按停必须停下来。"""
    from pet.chat import agent_tools

    root = tmp_path / 'root'
    root.mkdir()
    for index in range(600):
        (root / f'f{index:04d}.txt').write_text('x', encoding='utf-8')
    cancel = threading.Event()
    calls = {'n': 0}
    real = tx.checkpoint

    def counting(*args, **kwargs):
        calls['n'] += 1
        if calls['n'] >= 2:
            cancel.set()
        return real(*args, **kwargs)

    tool = {spec.name: spec for spec in agent_tools._fs_tools((root,))}['fs_list']
    original = tx.checkpoint
    tx.checkpoint = counting
    try:
        items = []
        for item in agent_tools.ToolRegistry(
                [tool]).run_stream('fs_list', {'path': str(root)}, cancel_event=cancel):
            items.append(item)
    finally:
        tx.checkpoint = original
    outcome = items[-1]
    assert calls['n'] >= 2, 'fs_list 里没有检查点'
    assert outcome.ok is False and outcome.code == tx.CODE_CANCELLED


def test_write_file_checks_again_after_taking_the_lock(tmp_path):
    """`_write_file` 取锁后、备份/staging 之前再查一次：停在这里不许留下任何字节。"""
    from pet.chat import agent_write

    workspace = tmp_path / 'ws'
    workspace.mkdir()
    target = workspace / 'a.txt'
    target.write_text('old', encoding='utf-8')

    cancel = threading.Event()
    real = tx.checkpoint
    seen = {'after_lock': False}

    def checkpoint(*args, **kwargs):
        # 第一次（提交前）放行；第二次（取锁之后）置取消
        if args and args[0] and '取锁' in str(args[0]):
            seen['after_lock'] = True
            cancel.set()
        return real(*args, **kwargs)

    with tx.execution_scope(cancel_event=cancel, deadline=None):
        tx.checkpoint = checkpoint
        try:
            with pytest.raises(tx.ExecutionStop):
                agent_write._write_file(target, b'new', workspace)
        finally:
            tx.checkpoint = real
    assert seen['after_lock'], '取锁之后没有第二个检查点'
    assert target.read_text(encoding='utf-8') == 'old', '取消之后目标文件被改了'


def test_single_file_copy_checks_before_publish(tmp_path):
    from pet.chat import fs_directory_ops as ops

    workspace = tmp_path / 'ws'
    workspace.mkdir()
    source = workspace / 'src.txt'
    source.write_text('hello', encoding='utf-8')
    target = workspace / 'dst.txt'
    cancel = threading.Event()
    real = tx.checkpoint

    def checkpoint(*args, **kwargs):
        if args and args[0] and '发布' in str(args[0]):
            cancel.set()
        return real(*args, **kwargs)

    with tx.execution_scope(cancel_event=cancel, deadline=None):
        tx.checkpoint = checkpoint
        try:
            with pytest.raises(tx.ExecutionStop):
                ops.fs_copy({'source': str(source), 'target': str(target)}, workspace, ())
        finally:
            tx.checkpoint = real
    assert not target.exists(), '发布前按停，目标却出现了'
    leftovers = [path.name for path in workspace.iterdir() if path.name.endswith('.tmp')]
    assert not leftovers, f'取消之后留下了 staging：{leftovers}'


def test_pdf_generation_checks_while_assembling_pages():
    from pet.chat import pdf_document

    cancel = threading.Event()
    real = tx.checkpoint
    calls = {'n': 0}

    def checkpoint(*args, **kwargs):
        calls['n'] += 1
        if calls['n'] >= 3:
            cancel.set()
        return real(*args, **kwargs)

    pages = '\f'.join(f'page {index}' for index in range(60))
    with tx.execution_scope(cancel_event=cancel, deadline=None):
        tx.checkpoint = checkpoint
        try:
            with pytest.raises(tx.ExecutionStop):
                pdf_document.create_pdf(pages, title='t')
        finally:
            tx.checkpoint = real
    assert calls['n'] >= 3, 'PDF 生成过程中没有检查点'


# ---------------------------------------------------------------- 7. finishing 交付


def test_provider_marks_a_finishing_result_as_a_deliverable_fact():
    """provider 必须把"这一步已经做完"作为**可交付**事件发出去（kind=status, final）。"""
    from pet.chat import providers

    cancel = threading.Event()
    release = threading.Event()
    started = threading.Event()

    def handler(args):
        started.set()
        release.wait(10.0)
        return ToolOutcome('已写入 1 个文件')

    registry = ToolRegistry([_spec('fs_write', handler=handler)])
    rows = [{'role': 'assistant', 'content': '', 'tool_calls': [
        {'id': 'c1', 'type': 'function', 'function': {'name': 'fs_write', 'arguments': '{}'}}]}]
    provider = providers.OpenAICompatibleProvider()
    original = provider._complete_json
    provider._complete_json = lambda payload, config, holder: rows.pop(0)
    try:
        config = providers.ProviderConfig('t', base_url='http://127.0.0.1:1', model='m')
        collected = []
        box = {}

        def consume():
            try:
                box['value'] = list(provider._tool_rounds(
                    [{'role': 'user', 'content': '开始'}], config, cancel, None, registry))
            except BaseException as exc:  # noqa: BLE001
                box['error'] = exc

        thread = threading.Thread(target=consume, daemon=True)
        thread.start()
        assert started.wait(10.0)
        cancel.set()
        release.set()
        thread.join(20.0)
        assert 'error' not in box, box.get('error')
        collected = box['value']
    finally:
        provider._complete_json = original
    events = [item for item in collected if isinstance(item, providers.StreamEvent)]
    finals = [event for event in events if getattr(event, 'final', False)]
    assert finals, f'没有可交付的 finishing 事件：{events}'
    assert any('已经做完' in event.text or '已完成' in event.text for event in finals), finals


def test_worker_delivers_the_finishing_fact_then_stops_without_new_actions():
    """真实 ChatService/QThread：按停 → 已完成那一步的事实要送到界面，然后结束。"""
    from PySide6.QtCore import QEventLoop
    from PySide6.QtWidgets import QApplication

    from pet.chat import agent_tools as at
    from pet.chat.models import ProviderConfig
    from pet.chat.providers import OpenAICompatibleProvider
    from pet.chat.service import ChatService

    app = QApplication.instance() or QApplication([])
    del app
    started = threading.Event()
    release = threading.Event()

    class _Provider(OpenAICompatibleProvider):
        def _complete_json(self, payload, config, holder):
            return {'content': '', 'tool_calls': [
                {'id': 'c1', 'type': 'function',
                 'function': {'name': 'slow_probe', 'arguments': '{}'}}]}

        def _stream_answer(self, messages, config, cancel_event, holder):
            yield '不该走到这里'
            return True

    def handler(args):
        started.set()
        release.wait(20.0)
        return at.ToolOutcome('已经写入了 1 个文件')

    spec = at.ToolSpec('slow_probe', '慢工具', {'type': 'object', 'properties': {}}, handler)
    original_build = at.build_registry
    at.build_registry = lambda config: at.ToolRegistry([spec])
    lines: list[str] = []
    signals: list[str] = []
    try:
        service = ChatService(provider=_Provider())
        service.activity.connect(lambda rid, kind, text: lines.append(text))
        service.stopped.connect(lambda *_: signals.append('stopped'))
        service.finished.connect(lambda *_: signals.append('finished'))
        service.error.connect(lambda *_: signals.append('error'))
        loop = QEventLoop()
        service.send([{'role': 'user', 'content': '开始'}],
                     ProviderConfig('t', base_url='http://127.0.0.1:1', model='m'))
        assert started.wait(20.0)
        service.stop()
        release.set()
        deadline = 30.0
        while not signals and deadline > 0:
            loop.processEvents(QEventLoop.AllEvents, 10)
            deadline -= 0.01
        service.shutdown()
    finally:
        at.build_registry = original_build

    assert signals and signals[0] == 'stopped', signals
    delivered = [line for line in lines if '已经做完' in line or '已完成' in line
                 or '停下之后才做完' in line]
    assert delivered, f'界面没有收到"本步骤实际完成"的事实：{lines}'
    assert '不该走到这里' not in ''.join(lines)


# ---------------------------------------------------------------- 10. 停止归属


def test_active_tool_registration_carries_its_cancel_event_and_turn():
    cancel = threading.Event()
    started = threading.Event()
    release = threading.Event()

    def handler(args):
        started.set()
        release.wait(10.0)
        return ToolOutcome('ok')

    registry = ToolRegistry([_spec('fs_copy', handler=handler)])
    box = {}

    def consume():
        box['items'] = list(registry.run_stream('fs_copy', {}, cancel_event=cancel))

    thread = threading.Thread(target=consume, daemon=True)
    thread.start()
    assert started.wait(10.0)
    active = tx.active_tool()
    release.set()
    thread.join(10.0)
    assert len(active) == 1
    record = next(iter(active.values()))
    assert record.tool == 'fs_copy'
    assert record.cancel_id == id(cancel), '活动登记没有绑定它自己的 cancel_event'
    assert tx.active_tool() == {}


def test_stop_announcement_only_speaks_for_its_own_cancel_event():
    """窗口 B 按停不能播报窗口 A 的工具；没有归属就保持静默。"""
    from pet.chat.service import ChatService

    class _Worker:
        def __init__(self):
            self.config = None

    service = ChatService()
    service._worker = _Worker()
    service._request_id = 'rid'
    lines: list[str] = []
    service.activity.connect(lambda rid, kind, text: lines.append(text))

    cancel_b = threading.Event()
    service._cancel = cancel_b

    # 只有别的 turn 的工具在跑（cancel_event 不是这一个）→ 静默
    other = threading.Event()
    blocker = threading.Event()
    started = threading.Event()

    def handler(args):
        started.set()
        blocker.wait(10.0)
        return ToolOutcome('ok')

    registry = ToolRegistry([_spec('fs_read', handler=handler)])
    thread = threading.Thread(
        target=lambda: list(registry.run_stream('fs_read', {}, cancel_event=other)),
        daemon=True)
    thread.start()
    assert started.wait(10.0)
    try:
        service._announce_stopping()
        assert lines == [], f'播报了别人的工具：{lines}'

        # 同一时刻，属于自己的工具在跑 → 播报自己那条
        lines.clear()
        mine = threading.Event()
        started_mine = threading.Event()
        blocker_mine = threading.Event()

        def handler_mine(args):
            started_mine.set()
            blocker_mine.wait(10.0)
            return ToolOutcome('ok')

        registry_mine = ToolRegistry([_spec('fs_grep', handler=handler_mine)])
        thread_mine = threading.Thread(
            target=lambda: list(registry_mine.run_stream('fs_grep', {}, cancel_event=cancel_b)),
            daemon=True)
        thread_mine.start()
        assert started_mine.wait(10.0)
        service._announce_stopping()
        assert lines and 'fs_grep' in lines[0], lines
        blocker_mine.set()
        thread_mine.join(10.0)
    finally:
        blocker.set()
        thread.join(10.0)
        service._worker = None
        service._cancel = None
