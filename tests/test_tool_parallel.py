# -*- coding: utf-8 -*-
"""9A4b：只读工具有界并行 + 写入严格保序。

契约（`.scratch/assistant-45-completion/K9A4B-PARALLEL-CONTRACT.md`）里最容易写错的
三件事，每个都独占一组用例：

1. **进 planner 的 tool 消息永远按原始下标**（与完成先后无关）——并行段必须收干后
   统一 append，不许边完成边 append；
2. **写入保序**：任何非只读调用之前，在飞的并行段必须先全部收干（用例里给的是
   handler 自己的真实时间戳，不是"看起来对不对"）；
3. **取消与线程有界**：不许留常驻线程/线程池单例，取消之后必须有界收干。

编排全部走**真实**的 `OpenAICompatibleProvider._tool_rounds`：只替换
`_complete_json`（网络边界），工具执行、播报、journal 记账、planner 组装都是真的。
替身工具的墙钟耗时用 `time.sleep` 造，时间戳在工具自己的执行线程里打点——那才是
"谁和谁真的同时在跑"的唯一证据。
"""

from __future__ import annotations

import json
import threading
import time

from pet.chat import agent_tools as at
from pet.chat import providers as pv
from pet.chat import tool_execution as tx
from pet.chat.models import ProviderConfig
from pet.chat.providers import OpenAICompatibleProvider

OPENING = [{'role': 'user', 'content': '开始'}]


# ---------------------------------------------------------------- 夹具

class _Stamps:
    """工具 handler 在**自己的执行线程**里打的真实单调时钟点。"""

    def __init__(self):
        self._lock = threading.Lock()
        self._rows = []

    def mark(self, name, phase):
        with self._lock:
            self._rows.append((str(name), str(phase), time.monotonic()))

    def at(self, name, phase):
        """该工具该阶段的唯一时间戳（重复打点说明夹具写坏了，直接炸）。"""
        with self._lock:
            rows = [stamp for tool, stage, stamp in self._rows
                    if tool == name and stage == phase]
        assert len(rows) == 1, f'{name}/{phase} 打点 {len(rows)} 次：{self.rows()}'
        return rows[0]

    def rows(self):
        with self._lock:
            return list(self._rows)

    def order(self):
        """按真实时间排好的 ``(工具, 阶段)`` 序列。"""
        return [(tool, phase) for tool, phase, _ in sorted(self.rows(), key=lambda row: row[2])]

    def touched(self, name):
        return any(tool == name for tool, _phase in self.order())


class _Journal:
    """只认 K6B1 的那几个记账方法（行内顺序就是真实写入顺序）。"""

    def __init__(self):
        self._lock = threading.Lock()
        self._rows = []

    def _note(self, row):
        with self._lock:
            self._rows.append(row)

    def note_model(self, phase, state, *, code=''):
        self._note(('model', phase, state, None, ''))

    def note_tool_started(self, invocation_id, tool, *, provider_call_id=''):
        self._note((str(invocation_id), 'started', str(tool), None, ''))

    def note_tool_result(self, invocation_id, tool, ok, *, code='', provider_call_id=''):
        self._note((str(invocation_id), 'result', str(tool), bool(ok), str(code)))

    def rows_for(self, invocation_id):
        with self._lock:
            return [row for row in self._rows if row[0] == invocation_id]

    def tool_rows(self):
        with self._lock:
            return [row for row in self._rows if row[1] in ('started', 'result')]


def _tool(name, *, seconds=0.0, steps=1, stamps=None, read_only=True,
          concurrent_safe=True, fail=False, text=None, recorded=None, timeout_s=10.0):
    """一个有真实墙钟耗时的替身工具；``steps>1`` 时在循环里查检查点（可被取消）。"""

    def handler(args):
        if recorded is not None:
            recorded.append((name, dict(args)))
        if stamps is not None:
            stamps.mark(name, 'start')
        try:
            if steps > 1:
                for _ in range(steps):
                    tx.checkpoint(name)
                    time.sleep(seconds / steps)
            elif seconds:
                time.sleep(seconds)
        finally:
            if stamps is not None:
                stamps.mark(name, 'end')
        if fail:
            raise at.ToolError(f'{name} 故意失败', code='tool_fake_failure')
        return at.ToolOutcome(text if text is not None else f'{name} 完成', True, (), '')

    return at.ToolSpec(
        name, f'{name} 的说明', {'type': 'object', 'properties': {}}, handler,
        read_only=read_only, concurrent_safe=concurrent_safe,
        cancel=tx.CANCEL_COOPERATIVE if steps > 1 else tx.CANCEL_PRECHECK,
        timeout_s=timeout_s)


class _Scripted(OpenAICompatibleProvider):
    """只替换网络：planner 的 JSON 是脚本，其余（工具/事件/记账/组装）全是真的。"""

    def __init__(self, script, *, content=''):
        self.script = [list(batch) for batch in script]
        self.content = str(content or '')
        self.seen = []

    def _complete_json(self, payload, config, response_holder):
        self.seen.append(list(payload['messages']))
        if not self.script:
            return {'content': '', 'tool_calls': []}
        batch = self.script.pop(0)
        return {'content': self.content, 'tool_calls': [
            {'id': f'k{index}', 'type': 'function',
             'function': {'name': name,
                          'arguments': json.dumps(args, ensure_ascii=False)}}
            for index, (name, args) in enumerate(batch)
        ]}


def _config(**extra):
    config = ProviderConfig('parallel', base_url='http://127.0.0.1:1', model='parallel')
    for key, value in extra.items():
        setattr(config, key, value)
    return config


def _drain(generator):
    events = []
    while True:
        try:
            events.append(next(generator))
        except StopIteration as stop:
            return events, stop.value


def _rounds(registry, script, *, config=None, content=''):
    """跑一轮（或多轮）真实编排，返回 ``(provider, 事件列表, (notes,title,failures))``。"""
    provider = _Scripted(script, content=content)
    events, value = _drain(provider._tool_rounds(
        [dict(message) for message in OPENING], config or _config(),
        threading.Event(), None, registry))
    return provider, events, value


def _rounds_in_thread(registry, script, cancel, *, config=None, delay=0.0):
    """在**真线程**里跑编排（取消类用例需要从外面按停）。"""
    provider = _Scripted(script)
    collected = []

    def _consume():
        events, value = _drain(provider._tool_rounds(
            [dict(message) for message in OPENING], config or _config(),
            cancel, None, registry))
        collected.append((events, value))

    consumer = threading.Thread(target=_consume, name='9a4b-consumer', daemon=True)
    consumer.start()
    if delay:
        time.sleep(delay)
    return provider, consumer, collected


def _tool_messages(messages):
    return [message for message in messages if message.get('role') == 'tool']


def _body_of(tool_name):
    return f'{tool_name} 完成'


def _batches(plan, registry, **kwargs):
    return [(batch.mode, tuple(batch.indexes))
            for batch in pv.plan_batches(plan, registry, **kwargs)]


# ---------------------------------------------------------------- P1：分批规则（纯函数）

def test_plan_batches_splits_maximal_runs_and_respects_the_parallel_cap():
    registry = at.ToolRegistry([
        _tool('r1'), _tool('r2'),
        _tool('w1', read_only=False, concurrent_safe=False),
    ])
    mixed = [('r1', {}), ('r2', {}), ('w1', {}), ('r1', {})]
    assert _batches(mixed, registry) == [
        ('parallel', (0, 1)), ('sequential', (2,)), ('sequential', (3,))]
    # 空计划 / 单调用：与改动前一样是纯顺序，不多一个批次
    assert _batches([], registry) == []
    assert _batches([('w1', {})], registry) == [('sequential', (0,))]
    # 并行度上限：4 → 4+2；5 → 4+1（尾段不足 2 个，回落顺序）
    assert _batches([('r1', {})] * 6, registry) == [
        ('parallel', (0, 1, 2, 3)), ('parallel', (4, 5))]
    assert _batches([('r1', {})] * 5, registry) == [
        ('parallel', (0, 1, 2, 3)), ('sequential', (4,))]
    assert _batches([('r1', {})] * 3, registry, max_parallel=2) == [
        ('parallel', (0, 1)), ('sequential', (2,))]
    # 上限是模块常量（并发度是执行语义的一部分，不做成设置项）
    assert pv.MAX_PARALLEL_READS == 4


def test_plan_batches_treats_an_unknown_registry_as_not_concurrent():
    """问不出来就按"不并发"处理：并发要证据，不是默认值。"""
    assert _batches([('r1', {}), ('r2', {})], object()) == [('sequential', (0, 1))]


def test_plan_batches_reads_declarations_from_the_registry_not_from_names():
    """判定依据是 `ToolSpec.concurrent_safe`，不是工具名（同名不同声明必须分开）。"""
    loose = at.ToolRegistry([_tool('fs_read')])
    strict = at.ToolRegistry([_tool('fs_read', concurrent_safe=False)])
    plan = [('fs_read', {}), ('fs_read', {})]
    assert _batches(plan, loose) == [('parallel', (0, 1))]
    assert _batches(plan, strict) == [('sequential', (0, 1))]


# ---------------------------------------------------------------- 反例 1：并行真的发生

def test_three_concurrent_safe_reads_really_overlap():
    stamps = _Stamps()
    registry = at.ToolRegistry([
        _tool('read_a', seconds=0.20, stamps=stamps),
        _tool('read_b', seconds=0.20, stamps=stamps),
        _tool('read_c', seconds=0.20, stamps=stamps),
    ])
    plan = [('read_a', {}), ('read_b', {}), ('read_c', {})]
    assert _batches(plan, registry) == [('parallel', (0, 1, 2))]

    started = time.monotonic()
    _rounds(registry, [plan])
    parallel_seconds = time.monotonic() - started

    # 顺序基线：同样的三个工具、同样的耗时，逐个跑一遍（同一台机器、同一份墙钟）。
    # 单独一份注册表/打点器，免得基线的时间点把被测那一段的戳记混起来。
    baseline_registry = at.ToolRegistry([
        _tool('read_a', seconds=0.20),
        _tool('read_b', seconds=0.20),
        _tool('read_c', seconds=0.20),
    ])
    baseline = time.monotonic()
    for name in ('read_a', 'read_b', 'read_c'):
        list(baseline_registry.run_stream(name, {}))
    sequential_seconds = time.monotonic() - baseline

    print(f'[P1] 并行墙钟 {parallel_seconds:.3f}s / 顺序基线 {sequential_seconds:.3f}s '
          f'= {parallel_seconds / sequential_seconds:.0%}')
    assert parallel_seconds < sequential_seconds * 0.6, (
        f'并行没有真的发生：{parallel_seconds:.3f}s vs 顺序 {sequential_seconds:.3f}s')

    # 墙钟还不够：三个区间必须**两两重叠**（不是靠启动顺序凑出来的）
    spans = {name: (stamps.at(name, 'start'), stamps.at(name, 'end'))
             for name in ('read_a', 'read_b', 'read_c')}
    for left, right in (('read_a', 'read_b'), ('read_a', 'read_c'), ('read_b', 'read_c')):
        assert spans[left][0] < spans[right][1] and spans[right][0] < spans[left][1], (
            f'{left} 与 {right} 没有重叠：{spans}')


# ---------------------------------------------------------------- 反例 2：顺序不变量

def test_planner_tool_messages_keep_original_order_when_completion_is_reversed():
    stamps = _Stamps()
    registry = at.ToolRegistry([
        _tool('read_a', seconds=0.30, stamps=stamps),
        _tool('read_b', seconds=0.15, stamps=stamps),
        _tool('read_c', seconds=0.02, stamps=stamps),
    ])
    provider, _events, _value = _rounds(registry, [[
        ('read_a', {}), ('read_b', {}), ('read_c', {})]])

    # 完成顺序被夹具真的倒过来了（这是本用例的前提，不成立就没意义）
    order = stamps.order()
    assert order.index(('read_c', 'end')) < order.index(('read_b', 'end'))
    assert order.index(('read_b', 'end')) < order.index(('read_a', 'end'))

    planner = provider.seen[1]
    bodies = [message['content'] for message in _tool_messages(planner)]
    assert len(bodies) == 3, bodies
    assert [_body_of(name) in body for name, body in zip(('read_a', 'read_b', 'read_c'), bodies)] == [True] * 3
    # tool_call_id 一一对应原始顺序（完成顺序完全不影响配对）
    assert [message['tool_call_id'] for message in _tool_messages(planner)] == ['k0', 'k1', 'k2']
    call_ids = [call['id'] for message in planner if message.get('role') == 'assistant'
                for call in (message.get('tool_calls') or [])]
    assert call_ids == ['k0', 'k1', 'k2']
    # assistant 的 tool_calls 仍排在所有 tool 响应之前（协议骨架不变）
    kinds = [message.get('role') for message in planner]
    assert kinds.index('assistant') < kinds.index('tool')


# ---------------------------------------------------------------- 反例 3：写入保序

def test_a_write_waits_for_every_read_in_flight_and_later_reads_wait_for_the_write():
    stamps = _Stamps()
    registry = at.ToolRegistry([
        _tool('read_a', seconds=0.20, stamps=stamps),
        _tool('read_b', seconds=0.20, stamps=stamps),
        _tool('fs_write', seconds=0.02, stamps=stamps,
              read_only=False, concurrent_safe=False),
        _tool('read_c', seconds=0.05, stamps=stamps),
    ])
    plan = [('read_a', {}), ('read_b', {}), ('fs_write', {}), ('read_c', {})]
    assert _batches(plan, registry) == [
        ('parallel', (0, 1)), ('sequential', (2,)), ('sequential', (3,))]

    provider, _events, _value = _rounds(registry, [plan])

    a0, a1 = stamps.at('read_a', 'start'), stamps.at('read_a', 'end')
    b0, b1 = stamps.at('read_b', 'start'), stamps.at('read_b', 'end')
    w0, w1 = stamps.at('fs_write', 'start'), stamps.at('fs_write', 'end')
    c0 = stamps.at('read_c', 'start')
    print(f'[P3] read_a [{a0:.3f},{a1:.3f}] read_b [{b0:.3f},{b1:.3f}] '
          f'fs_write [{w0:.3f},{w1:.3f}] read_c [{c0:.3f},...]')
    # 两个读真的并行（否则"等它们收干"是句空话）
    assert a0 < b1 and b0 < a1
    # 写在两个读**都结束之后**才开始
    assert w0 >= max(a1, b1), f'写入比在飞只读更早开始：write {w0:.4f} vs reads {a1:.4f}/{b1:.4f}'
    # 写之后的只读必须等写**收干**
    assert c0 >= w1
    # planner 顺序仍然是原始调用顺序
    bodies = [message['content'] for message in _tool_messages(provider.seen[1])]
    assert [_body_of(name) in body
            for name, body in zip(('read_a', 'read_b', 'fs_write', 'read_c'), bodies)] == [True] * 4


# ---------------------------------------------------------------- 反例 4：非并发安全不进并行段

def test_a_read_only_tool_without_concurrent_safe_stays_sequential():
    stamps = _Stamps()
    registry = at.ToolRegistry([
        _tool('read_a', seconds=0.10, stamps=stamps),
        _tool('read_b', seconds=0.10, stamps=stamps),
        # 只读，但没声明 concurrent_safe（例如共用抓屏适配器）：必须单独顺序执行
        _tool('screen_like', seconds=0.10, stamps=stamps, concurrent_safe=False),
        _tool('read_c', seconds=0.10, stamps=stamps),
    ])
    plan = [('read_a', {}), ('read_b', {}), ('screen_like', {}), ('read_c', {})]
    assert _batches(plan, registry) == [
        ('parallel', (0, 1)), ('sequential', (2,)), ('sequential', (3,))]

    _rounds(registry, [plan])

    assert stamps.at('screen_like', 'start') >= max(
        stamps.at('read_a', 'end'), stamps.at('read_b', 'end'))
    assert stamps.at('read_c', 'start') >= stamps.at('screen_like', 'end')


# ---------------------------------------------------------------- 反例 5：一个失败不连坐

def test_a_failing_read_does_not_take_the_rest_of_the_batch_down_with_it():
    stamps = _Stamps()
    journal = _Journal()
    registry = at.ToolRegistry([
        _tool('read_a', seconds=0.05, stamps=stamps),
        _tool('read_b', seconds=0.05, stamps=stamps, fail=True),
        _tool('read_c', seconds=0.05, stamps=stamps),
    ])
    provider, _events, value = _rounds(
        registry, [[('read_a', {}), ('read_b', {}), ('read_c', {})]],
        config=_config(turn_journal=journal))

    notes, _title, failures = value
    assert _body_of('read_a') in notes and _body_of('read_c') in notes
    assert 'read_b 故意失败' in failures
    assert 'read_b 故意失败' not in notes

    bodies = [message['content'] for message in _tool_messages(provider.seen[1])]
    assert len(bodies) == 3, bodies
    assert 'read_b 故意失败' in bodies[1]
    assert _body_of('read_a') in bodies[0] and _body_of('read_c') in bodies[2]

    # 账本如实：成功/失败各自照真
    assert journal.rows_for('r0c0')[-1][3] is True
    assert journal.rows_for('r0c1')[-1][3] is False
    assert journal.rows_for('r0c1')[-1][4] == 'tool_fake_failure'
    assert journal.rows_for('r0c2')[-1][3] is True


# ---------------------------------------------------------------- 反例 6：取消有界收干

def test_cancel_stops_new_calls_and_the_segment_drains_within_a_bound():
    stamps = _Stamps()
    journal = _Journal()
    registry = at.ToolRegistry([
        _tool('read_a', seconds=0.40, steps=40, stamps=stamps),
        _tool('read_b', seconds=0.40, steps=40, stamps=stamps),
        _tool('read_c', seconds=0.40, steps=40, stamps=stamps),
        _tool('writer', seconds=0.05, stamps=stamps,
              read_only=False, concurrent_safe=False),
    ])
    cancel = threading.Event()
    provider = _Scripted([[
        ('read_a', {}), ('read_b', {}), ('read_c', {}), ('writer', {})]])
    collected = []

    def _consume():
        events, value = _drain(provider._tool_rounds(
            [dict(message) for message in OPENING], _config(turn_journal=journal),
            cancel, None, registry))
        collected.append((events, value))

    consumer = threading.Thread(target=_consume, name='9a4b-cancel-consumer', daemon=True)
    started = time.monotonic()
    consumer.start()
    time.sleep(0.15)
    cancel.set()
    consumer.join(20.0)
    elapsed = time.monotonic() - started

    assert not consumer.is_alive(), '取消之后没有收干（消费线程还挂着）'
    assert elapsed < 5.0, f'取消之后收干用了 {elapsed:.2f}s，超出有界预期'
    # 不再启动新调用：第 4 个（写）一个字节都没动，账本里也没有它
    assert not stamps.touched('writer')
    assert journal.rows_for('r0c3') == []
    # 在飞的三个按各自模式（cooperative 检查点）收口，账本如实记了停下
    for index in range(3):
        rows = journal.rows_for(f'r0c{index}')
        assert [row[1] for row in rows] == ['started', 'result'], rows
        assert rows[-1][4] == tx.CODE_CANCELLED, rows
    assert len(collected) == 1


def test_a_read_that_finishes_after_the_stop_still_delivers_its_finishing_line():
    """P3.2：FINISHING_CODES 的终态行仍必须能穿过取消送达（并行段同样要）。"""
    stamps = _Stamps()
    journal = _Journal()
    registry = at.ToolRegistry([
        # precheck（不合作）：停止指令先到、它随后才做完 → tool_cancelled_finishing
        _tool('slow_read', seconds=0.30, stamps=stamps),
        _tool('read_fast', seconds=0.02, stamps=stamps),
    ])
    cancel = threading.Event()
    _provider, consumer, collected = _rounds_in_thread(
        registry, [[('slow_read', {}), ('read_fast', {})]], cancel,
        config=_config(turn_journal=journal), delay=0.10)
    cancel.set()
    consumer.join(20.0)
    assert not consumer.is_alive(), '取消之后没有收干'

    events, _value = collected[0]
    final_lines = [item.text for item in events if item.final]
    assert any('slow_read' in line and '已经做完' in line for line in final_lines), final_lines
    rows = journal.rows_for('r0c0')
    assert [row[1] for row in rows] == ['started', 'result']
    assert rows[-1][4] == tx.CODE_CANCELLED_FINISHING, rows


def test_the_model_voice_line_is_attached_to_the_call_at_index_zero_only():
    """P3.2：那句人设播报只挂在**原始下标 0** 的调用上，并发也不许挂错、不许重复。"""
    voice = '我先把这几个文件都看一遍'
    registry = at.ToolRegistry([
        _tool('fs_read', seconds=0.10),
    ])
    plan = [('fs_read', {'path': 'a.txt'}), ('fs_read', {'path': 'b.txt'}),
            ('fs_read', {'path': 'c.txt'})]
    _provider, events, _value = _rounds(registry, [plan], content=voice)

    hits = [item.text for item in events if voice in item.text]
    assert len(hits) == 1, f'播报被挂到了 {len(hits)} 条事件上：{hits}'
    assert hits[0].startswith('📁'), f'挂了播报的不是读取的开始行：{hits[0]}'
    # 另外两个调用仍然有各自的真实开始行（播报不是"替换掉了谁的进度"）
    others = [item.text for item in events
              if '正在读取文件' in item.text and voice not in item.text]
    assert others == ['📁 正在读取文件：b.txt', '📁 正在读取文件：c.txt'], others


def test_parallel_does_not_extend_any_single_call_deadline():
    """P4.2：并行只省墙钟，**不**给任何调用延长预算——三个 0.2s 上限的工具
    并行超时应该在 ~0.2s 内全部收口，而不是 0.6s，更不是各自 5s 跑完。"""
    journal = _Journal()
    registry = at.ToolRegistry([
        _tool('read_a', seconds=5.0, steps=100, timeout_s=0.2),
        _tool('read_b', seconds=5.0, steps=100, timeout_s=0.2),
        _tool('read_c', seconds=5.0, steps=100, timeout_s=0.2),
    ])
    plan = [('read_a', {}), ('read_b', {}), ('read_c', {})]
    started = time.monotonic()
    provider, _events, _value = _rounds(
        registry, [plan], config=_config(turn_journal=journal))
    elapsed = time.monotonic() - started

    assert elapsed < 1.5, f'并行段用了 {elapsed:.2f}s：单调用预算被延长了'
    for index in range(3):
        rows = journal.rows_for(f'r0c{index}')
        assert [row[1] for row in rows] == ['started', 'result'], rows
        assert rows[-1][3] is False
        assert rows[-1][4] == tx.CODE_TIMEOUT, rows
    bodies = [message['content'] for message in _tool_messages(provider.seen[1])]
    assert len(bodies) == 3
    assert all('时间预算' in body for body in bodies), bodies
    assert [message['tool_call_id'] for message in _tool_messages(provider.seen[1])] == [
        'k0', 'k1', 'k2']


# ---------------------------------------------------------------- 反例 7：账本配对

def test_journal_pairs_every_invocation_started_before_result():
    journal = _Journal()
    registry = at.ToolRegistry([
        _tool('read_a', seconds=0.10),
        _tool('read_b', seconds=0.02),
        _tool('read_c', seconds=0.06),
    ])
    _rounds(registry, [[('read_a', {}), ('read_b', {}), ('read_c', {})]],
            config=_config(turn_journal=journal))

    for index, name in enumerate(('read_a', 'read_b', 'read_c')):
        rows = journal.rows_for(f'r0c{index}')
        assert [row[1] for row in rows] == ['started', 'result'], rows
        assert [row[2] for row in rows] == [name, name]
        assert rows[0][3] is None and rows[1][3] is True
    # 没有多出来的 invocation（不串号、不丢号）
    assert {row[0] for row in journal.tool_rows()} == {'r0c0', 'r0c1', 'r0c2'}


# ---------------------------------------------------------------- 反例 8：线程不增长

def test_parallel_segment_leaves_no_thread_behind():
    before = {thread.ident for thread in threading.enumerate()}
    stamps = _Stamps()
    registry = at.ToolRegistry([
        _tool('read_a', seconds=0.10, stamps=stamps),
        _tool('read_b', seconds=0.10, stamps=stamps),
        _tool('read_c', seconds=0.10, stamps=stamps),
    ])
    _rounds(registry, [[('read_a', {}), ('read_b', {}), ('read_c', {})]])

    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        leftover = [thread for thread in threading.enumerate()
                    if thread.ident not in before and thread.is_alive()]
        if not leftover:
            break
        time.sleep(0.02)
    leftover = [thread.name for thread in threading.enumerate()
                if thread.ident not in before and thread.is_alive()]
    assert not leftover, f'并行段留下了线程：{leftover}'
    assert threading.active_count() == len(before)


# ---------------------------------------------------------------- 反例 9：单调用/纯顺序逐字节等价

#: 下面两份字面量取自**改动前**的编排（`.scratch/assistant-45-completion/k9a4b-probe-seq.py`
#: 在改代码之前跑出来的原始输出）。并行化不许改动这两个形态的任何一条事件。
SINGLE_EVENTS = [
    ('status', '正在判断是否需要使用工具…', False),
    ('status', '🛠 正在调用工具', False),
    ('status', '🛠 做完了', False),
]
ORDERED_EVENTS = [
    ('status', '正在判断是否需要使用工具…', False),
    ('status', '🛠 正在调用工具', False),
    ('status', '🛠 做完了', False),
    ('status', '🛠 正在调用工具', False),
    ('status', '🛠 做完了', False),
]


def test_a_single_call_is_byte_identical_to_the_pre_parallel_implementation():
    registry = at.ToolRegistry([_tool('read_one')])
    provider, events, value = _rounds(registry, [[('read_one', {})]])

    assert [(item.kind, item.text, item.final) for item in events] == SINGLE_EVENTS
    notes, title, failures = value
    assert notes == (f'{at.UNTRUSTED_HEAD}\nread_one 完成\n{at.UNTRUSTED_END}')
    assert (title, failures) == ('工具返回资料', '')
    assert [message['content'] for message in _tool_messages(provider.seen[1])] == [
        f'{at.UNTRUSTED_HEAD}\nread_one 完成\n{at.UNTRUSTED_END}']


def test_two_calls_without_any_concurrent_safe_tool_keep_the_old_event_order():
    registry = at.ToolRegistry([
        _tool('write_one', read_only=False, concurrent_safe=False),
        _tool('write_two', read_only=False, concurrent_safe=False),
    ])
    provider, events, value = _rounds(
        registry, [[('write_one', {}), ('write_two', {})]])

    assert [(item.kind, item.text, item.final) for item in events] == ORDERED_EVENTS
    notes, _title, _failures = value
    assert notes == (
        f'{at.UNTRUSTED_HEAD}\nwrite_one 完成\n{at.UNTRUSTED_END}\n\n---\n\n'
        f'{at.UNTRUSTED_HEAD}\nwrite_two 完成\n{at.UNTRUSTED_END}')
    assert [message['tool_call_id'] for message in _tool_messages(provider.seen[1])] == [
        'k0', 'k1']


# ---------------------------------------------------------------- 反例 10：计划不被压缩动

def test_parallel_calls_execute_with_their_declared_arguments_when_the_planner_is_over_budget():
    """K4D-FIX 在并行段上同样成立：历史可以被压成 `{}`，执行参数一个字符都不许变。"""
    recorded = []
    big_text = '页' * 20000
    registry = at.ToolRegistry([
        _tool('read_big', text=big_text, recorded=recorded)])
    payload = 'ARGS-' + 'x' * 20000
    plan = [('read_big', {'note': f'{payload}-{index}'}) for index in range(4)]
    assert _batches(plan, registry) == [('parallel', (0, 1, 2, 3))]

    provider, _events, _value = _rounds(registry, [plan])

    assert [args.get('note') for _name, args in recorded] == [
        f'{payload}-{index}' for index in range(4)], '并行段的执行参数被历史压缩改掉了'
    assert all(len(args.get('note') or '') > 20000 for _name, args in recorded)
    # 前提成立：历史**真的**被压过（否则这条用例证明不了任何事）
    second = provider.seen[1]
    shrunk = [call for message in second if message.get('role') == 'assistant'
              for call in (message.get('tool_calls') or [])
              if str(call['function']['arguments']).strip() == '{}']
    assert shrunk, '夹具没把 planner 顶到预算之外，用例失去意义'
    assert pv._planner_total_chars(second) <= pv.PLANNER_MAX_CHARS
    assert [message['tool_call_id'] for message in _tool_messages(second)] == [
        'k0', 'k1', 'k2', 'k3']
