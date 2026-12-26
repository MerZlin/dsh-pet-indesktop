# -*- coding: utf-8 -*-
"""K5 返工轮（Astra 审查 2/5）反例：fs_batch 吞掉停止、planner 阶段的预算。

2. `fs_batch` 里的**合作停止**必须单独处理：它既不是"这一项失败"（`tool_exception`），
   也不是"后面几项取消"。事实只有一份：当前项停在哪、哪些项已经成功、哪些项没执行、
   整个调用是什么状态码；进度与批量账本必须与它一致。中间项与最后一项都要覆盖。

5. 工具阶段的**总预算**要贯穿 planner：每轮 planner 请求之前检查，预算尽了就不再发
   下一轮（不许"预算已经用完还继续买"）。
"""

from __future__ import annotations

import threading

import pytest

from pet.chat import agent_progress
from pet.chat import tool_execution as tx
from pet.chat.agent_tools import ToolOutcome, ToolRegistry


def _phases(items):
    return [item.phase for item in items if isinstance(item, agent_progress.ToolProgress)]


# ---------------------------------------------------------------- 2. fs_batch 里的停止


def _three_mkdir_items():
    return [{'operation_id': f'op{index}', 'op': 'mkdir', 'path': f'dir{index}'}
            for index in range(3)]


def _batch_registry(workspace):
    from pet.chat import fs_directory_ops as ops

    return ToolRegistry(ops.directory_tools(workspace, ()))


def _run_batch(registry, items, cancel=None):
    return list(registry.run_stream('fs_batch', {'operations': items}, cancel_event=cancel,
                                    deadline=None))


def test_batch_stop_inside_a_middle_item_reports_one_consistent_fact(tmp_path, monkeypatch):
    from pet.chat import fs_directory_ops as ops

    workspace = tmp_path / 'ws'
    workspace.mkdir()
    real_mkdir = ops.fs_mkdir

    def fake_mkdir(args, root=None):
        if str(args.get('path', '')).endswith('dir1'):
            raise tx.ToolCancelled(tx.CANCEL_TEXT + '（复制到一半时被停下）')
        return real_mkdir(args, root=root)

    monkeypatch.setattr(ops, 'fs_mkdir', fake_mkdir)
    items = _run_batch(_batch_registry(workspace), _three_mkdir_items())
    outcome = items[-1]

    assert outcome.ok is False
    assert outcome.code == tx.CODE_CANCELLED, outcome.code
    text = outcome.text
    # 第 1 项成功、第 2 项停止、第 3 项没执行——三件事都在同一份事实里
    assert '成功 1' in text, text
    assert 'dir0 成功' in text or '[1] mkdir dir0 成功' in text, text
    assert 'dir1' in text and ('停' in text or '未执行' in text), text
    assert '未执行' in text and 'dir2' not in text.split('未执行')[0], text
    # 停止不是"这一项失败"，也不许出现 tool_exception
    assert 'tool_exception' not in text
    # 没有真的执行第 2、3 项
    assert (workspace / 'dir0').is_dir()
    assert not (workspace / 'dir1').exists()
    assert not (workspace / 'dir2').exists()
    # 进度终态：cancelled（不是 fail）
    assert _phases(items)[-1] == agent_progress.PHASE_CANCELLED


def test_batch_stop_inside_the_last_item_is_reported_as_cancelled(tmp_path, monkeypatch):
    from pet.chat import fs_directory_ops as ops

    workspace = tmp_path / 'ws'
    workspace.mkdir()
    real_mkdir = ops.fs_mkdir

    def fake_mkdir(args, root=None):
        if str(args.get('path', '')).endswith('dir2'):
            raise tx.ToolTimeout(tx.TIMEOUT_TEXT + '（最后一项超时）')
        return real_mkdir(args, root=root)

    monkeypatch.setattr(ops, 'fs_mkdir', fake_mkdir)
    items = _run_batch(_batch_registry(workspace), _three_mkdir_items())
    outcome = items[-1]

    assert outcome.ok is False
    assert outcome.code == tx.CODE_TIMEOUT, outcome.code
    text = outcome.text
    assert '成功 2' in text, text
    # 停在**最后一项**：没有"未执行"的**条目行**，但必须有一行"停在检查点（没做完）"
    rows = [line for line in text.splitlines() if line.startswith('- [')]
    assert any('停在检查点' in line and 'dir2' in line for line in rows), rows
    assert not [line for line in rows if '未执行' in line], rows
    assert (workspace / 'dir0').is_dir() and (workspace / 'dir1').is_dir()
    assert not (workspace / 'dir2').exists()
    assert 'tool_exception' not in text
    assert _phases(items)[-1] == agent_progress.PHASE_CANCELLED


def test_batch_ledger_matches_the_reported_fact(tmp_path, monkeypatch):
    from pet.chat import fs_directory_ops as ops

    workspace = tmp_path / 'ws'
    workspace.mkdir()
    real_mkdir = ops.fs_mkdir

    def fake_mkdir(args, root=None):
        if str(args.get('path', '')).endswith('dir1'):
            raise tx.ToolCancelled(tx.CANCEL_TEXT)
        return real_mkdir(args, root=root)

    monkeypatch.setattr(ops, 'fs_mkdir', fake_mkdir)
    _run_batch(_batch_registry(workspace), _three_mkdir_items())
    ledger = ops._read_ledger(workspace)
    assert ledger['op0']['status'] == 'ok'
    # 被停止的那一项**不许**记成功（它没做完）；也不许记成一次普通失败
    assert ledger.get('op1', {}).get('status') != 'ok'
    assert 'op2' not in ledger or ledger['op2']['status'] != 'ok'


def test_batch_cancelled_between_items_still_reports_remaining_as_not_run(tmp_path):
    import threading

    workspace = tmp_path / 'ws'
    workspace.mkdir()
    cancel = threading.Event()
    registry = _batch_registry(workspace)

    # 用真实 checkpoint 契约：第一项之后置取消
    from pet.chat import fs_directory_ops as ops

    real_mkdir = ops.fs_mkdir
    calls = []

    def fake_mkdir(args, root=None):
        calls.append(args.get('path'))
        cancel.set()
        return real_mkdir(args, root=root)

    ops.fs_mkdir = fake_mkdir
    try:
        items = _run_batch(registry, _three_mkdir_items(), cancel=cancel)
    finally:
        ops.fs_mkdir = real_mkdir
    outcome = items[-1]
    assert calls == ['dir0']
    assert outcome.code == tx.CODE_CANCELLED
    assert '未执行' in outcome.text


# ---------------------------------------------------------------- 5. planner 阶段预算


class _Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += float(seconds)


def _tool_call(call_id, name):
    return {'id': call_id, 'type': 'function',
            'function': {'name': name, 'arguments': '{}'}}


def _drain(generator):
    value = None
    while True:
        try:
            next(generator)
        except StopIteration as stop:
            value = stop.value
            break
    return value


def test_planner_does_not_request_another_round_when_the_phase_budget_is_gone(monkeypatch):
    from pet.chat import agent_tools as at
    from pet.chat import providers
    from pet.chat.models import ProviderConfig

    clock = _Clock()
    monkeypatch.setattr(at, 'tool_phase_deadline',
                        lambda **kw: tx.Deadline(5.0, clock=clock))

    def handler(args):
        clock.advance(10.0)      # 第一步就把阶段预算用完
        return ToolOutcome('ok')

    registry = ToolRegistry([at.ToolSpec(
        'probe', '探针', {'type': 'object', 'properties': {}}, handler,
        cancel=tx.CANCEL_COOPERATIVE, timeout_s=None)])

    planner_calls = []

    def complete_json(payload, config, holder):
        planner_calls.append(1)
        return {'content': '', 'tool_calls': [_tool_call(f'c{len(planner_calls)}', 'probe')]}

    provider = providers.OpenAICompatibleProvider()
    provider._complete_json = complete_json
    config = ProviderConfig('t', base_url='http://127.0.0.1:1', model='m')
    events = []
    gen = provider._tool_rounds([{'role': 'user', 'content': '开始'}], config,
                                threading.Event(), None, registry)
    while True:
        try:
            item = next(gen)
        except StopIteration as stop:
            result = stop.value
            break
        events.append(item)
    assert len(planner_calls) == 1, f'预算用完还发了第 {len(planner_calls)} 轮 planner 请求'
    # 已经拿到的工具结果照常进'资料'（它确实做完了），但**不会再买一轮规划**。
    assert 'ok' in result[0]
    statuses = [event.text for event in events if isinstance(event, providers.StreamEvent)]
    assert any('预算' in line or '时间' in line for line in statuses), statuses


def test_planner_keeps_planning_while_the_budget_lasts(monkeypatch):
    from pet.chat import agent_tools as at
    from pet.chat import providers
    from pet.chat.models import ProviderConfig

    clock = _Clock()
    monkeypatch.setattr(at, 'tool_phase_deadline',
                        lambda **kw: tx.Deadline(60.0, clock=clock))
    registry = ToolRegistry([at.ToolSpec(
        'probe', '探针', {'type': 'object', 'properties': {}},
        lambda args: ToolOutcome('ok'), cancel=tx.CANCEL_COOPERATIVE)])

    planner_calls = []

    def complete_json(payload, config, holder):
        planner_calls.append(1)
        if len(planner_calls) < 2:
            return {'content': '', 'tool_calls': [_tool_call(f'c{len(planner_calls)}', 'probe')]}
        return {'content': '', 'tool_calls': []}

    provider = providers.OpenAICompatibleProvider()
    provider._complete_json = complete_json
    config = ProviderConfig('t', base_url='http://127.0.0.1:1', model='m')
    result = _drain(provider._tool_rounds([{'role': 'user', 'content': '开始'}], config,
                                          threading.Event(), None, registry))
    assert planner_calls == [1, 1]
    assert result[1]   # 标题仍然正常
