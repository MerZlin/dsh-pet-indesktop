# -*- coding: utf-8 -*-
"""K5：把 deadline / 取消 / 重试真正接到产品路径上（注册表 → provider → 工具）。

这一族测试盯的是"接上了没有"，不是"机制存在"：

- provider 把**真实的** `cancel_event` 传给 `run_stream`（不是自己造一个）；
- 取消之后同一轮剩下的调用**不再提交**；
- 文件批处理在取消后不再开始下一项（已经开始的原子提交照旧做完）；
- 写文件的取消发生在提交之前：目标文件不存在，也不留 staging 残留；
- `web_fetch` 的重试次数/原因进结果与审计，但审计里没有 URL/正文。
"""

from __future__ import annotations

import json
import threading

import pytest

from pet.chat import agent_progress
from pet.chat import network_policy as np
from pet.chat import tool_execution as tx
from pet.chat.agent_tools import ToolOutcome, ToolRegistry, ToolSpec


def _drain(generator):
    """把生成器跑到头并取回 ``return`` 的值（`_tool_rounds` 是生成器）。"""
    value = None
    while True:
        try:
            next(generator)
        except StopIteration as stop:
            value = stop.value
            break
    return value


def _tool_call(call_id, name, arguments):
    return {'id': call_id, 'type': 'function',
            'function': {'name': name, 'arguments': json.dumps(arguments)}}


# ---------------------------------------------------------------- provider 传真实 cancel_event


def test_provider_passes_the_real_cancel_event_and_stops_submitting_after_it(monkeypatch):
    from pet.chat.models import ProviderConfig
    from pet.chat.providers import OpenAICompatibleProvider

    cancel = threading.Event()
    seen = []

    def handler(args):
        seen.append(('call', args['n'], tx.cancel_requested()))
        cancel.set()  # 用户在这一步按下停止
        return ToolOutcome('做完了')

    registry = ToolRegistry([ToolSpec(
        'probe', '测试', {'type': 'object', 'properties': {'n': {'type': 'integer'}}},
        handler, cancel=tx.CANCEL_COOPERATIVE, timeout_s=30.0, idempotent=True)])

    rounds = [{'role': 'assistant', 'content': '', 'tool_calls': [
        _tool_call('c1', 'probe', {'n': 1}),
        _tool_call('c2', 'probe', {'n': 2}),
    ]}]
    provider = OpenAICompatibleProvider()
    monkeypatch.setattr(provider, '_complete_json',
                        lambda payload, config, holder: rounds.pop(0))
    config = ProviderConfig('t', base_url='http://127.0.0.1:1', model='m')
    messages = [{'role': 'user', 'content': '开始'}]
    result = _drain(provider._tool_rounds(messages, config, cancel, None, registry))
    assert result[0] == ''
    # 第二个调用一个字节都没动：取消之后不再提交新动作
    assert [item[1] for item in seen] == [1]
    # 工具的检查点看到的是**真实的** cancel_event（不是注册表自造的）
    assert seen[0][2] is False  # 调用的那一刻还没取消


# ---------------------------------------------------------------- 文件批处理：取消后不再开新项


def test_fs_batch_stops_before_the_next_operation_when_cancelled(tmp_path, monkeypatch):
    from pet.chat import fs_directory_ops as ops

    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    cancel = threading.Event()
    real_mkdir = ops.fs_mkdir

    def fake_mkdir(args, root=None):
        cancel.set()  # 第一项做完就"用户按了停止"
        return real_mkdir(args, root=root)

    monkeypatch.setattr(ops, 'fs_mkdir', fake_mkdir)
    registry = ToolRegistry(ops.directory_tools(workspace, ()))
    items = [{'operation_id': f'op{index}', 'op': 'mkdir', 'path': f'dir{index}'}
             for index in range(3)]
    outcome = registry.run('fs_batch', {'operations': items}, cancel_event=cancel)
    assert outcome.ok is False
    assert outcome.code == tx.CODE_CANCELLED
    assert (workspace / 'dir0').is_dir()
    assert not (workspace / 'dir1').exists()
    assert not (workspace / 'dir2').exists()


def test_fs_write_cancelled_before_commit_leaves_no_file_and_no_staging(tmp_path, monkeypatch):
    from pet.chat import agent_write

    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    cancel = threading.Event()
    real = tx.checkpoint

    def fake_checkpoint(*args, **kwargs):
        cancel.set()
        return real(*args, **kwargs)

    monkeypatch.setattr(tx, 'checkpoint', fake_checkpoint)
    registry = ToolRegistry(agent_write.write_tools(workspace, ()))
    outcome = registry.run('fs_write', {'path': 'made.txt', 'content': 'hello'},
                           cancel_event=cancel)
    assert outcome.ok is False
    assert outcome.code == tx.CODE_CANCELLED
    assert not (workspace / 'made.txt').exists()
    leftovers = [path.name for path in workspace.iterdir()]
    assert not [name for name in leftovers if name.endswith('.tmp')]


def test_fs_find_stops_mid_walk_when_cancelled(tmp_path, monkeypatch):
    from pet.chat import agent_tools
    from pet.chat import fs_discovery

    root = tmp_path / 'root'
    for index in range(8):
        sub = root / f'd{index}'
        sub.mkdir(parents=True)
        (sub / f'file{index}.txt').write_text('x', encoding='utf-8')
    cancel = threading.Event()
    fired = {'n': 0}
    real = tx.checkpoint

    def counting_checkpoint(*args, **kwargs):
        fired['n'] += 1
        if fired['n'] >= 3:
            cancel.set()
        return real(*args, **kwargs)

    monkeypatch.setattr(tx, 'checkpoint', counting_checkpoint)
    assert fs_discovery is not None
    registry = ToolRegistry(agent_tools._fs_tools((root,)))
    outcome = registry.run('fs_find', {'path': str(root)}, cancel_event=cancel)
    assert outcome.ok is False
    assert outcome.code == tx.CODE_CANCELLED


# ---------------------------------------------------------------- web_fetch：重试元信息


def test_web_fetch_reports_retry_count_and_reasons_without_urls(monkeypatch):
    from pet.chat import web_search as ws
    from pet.chat.agent_tools import _web_tools

    payload = np.HttpPayload(raw=b'<html><body>hi</body></html>', url='https://public.example/x',
                             status=200, content_type='text/html', headers={})
    report = np.RetryReport(attempts=2, reasons=('transport',), delays=(0.5,))
    monkeypatch.setattr(ws.np, 'fetch_with_retry',
                        lambda url, **kwargs: (payload, report))

    class _Settings:
        fetch_pages = True

    class _Config:
        timeout = 20.0
        verify_ssl = True

    tools = {tool.name: tool for tool in _web_tools(_Config(), _Settings())}
    outcome = tools['web_fetch'].handler({'url': 'https://public.example/x'})
    assert outcome.ok is True
    assert '试了 2 次' in outcome.text
    assert '传输失败' in outcome.text
    assert outcome.audit_args == {'retry_attempts': 2, 'retry_reasons': ['transport']}
    # 审计参数里没有 URL / 正文
    assert 'https://public.example/x' not in json.dumps(outcome.audit_args, ensure_ascii=False)


def test_web_fetch_single_attempt_keeps_the_old_text(monkeypatch):
    from pet.chat import web_search as ws
    from pet.chat.agent_tools import _web_tools

    payload = np.HttpPayload(raw=b'plain text', url='https://public.example/x',
                             status=200, content_type='text/plain', headers={})
    report = np.RetryReport(attempts=1, reasons=(), delays=())
    monkeypatch.setattr(ws.np, 'fetch_with_retry', lambda url, **kwargs: (payload, report))

    class _Settings:
        fetch_pages = True

    class _Config:
        timeout = 20.0
        verify_ssl = True

    tools = {tool.name: tool for tool in _web_tools(_Config(), _Settings())}
    outcome = tools['web_fetch'].handler({'url': 'https://public.example/x'})
    assert outcome.ok is True
    assert '重试' not in outcome.text
    assert outcome.audit_args is None


def test_web_fetch_blocked_internal_address_never_reaches_the_network(monkeypatch):
    from pet.chat import web_search as ws
    from pet.chat.agent_tools import _web_tools

    def _boom(*args, **kwargs):
        raise AssertionError('内网地址不该进入传输层')

    monkeypatch.setattr(np, '_open', _boom)

    class _Settings:
        fetch_pages = True

    class _Config:
        timeout = 20.0
        verify_ssl = True

    tools = {tool.name: tool for tool in _web_tools(_Config(), _Settings())}
    assert np  # 传输层替身只在"真的拨号"时才该被调用
    outcome = tools['web_fetch'].handler({'url': 'http://169.254.169.254/latest/meta-data/'})
    assert outcome.ok is False
    assert '不允许' in outcome.text or '内网' in outcome.text
    assert ws is not None


def test_web_search_tool_and_fetch_share_one_network_policy(monkeypatch):
    """搜索页与网页正文共用 `_http_get`：安全策略只有一处。"""
    from pet.chat import web_search as ws

    calls = []

    def fake_fetch(url, **kwargs):
        calls.append(url)
        return (np.HttpPayload(raw=b'<html></html>', url=url, status=200,
                               content_type='text/html', headers={}),
                np.RetryReport(attempts=1, reasons=(), delays=()))

    monkeypatch.setattr(ws.np, 'fetch_with_retry', fake_fetch)

    class _Settings:
        engine = 'bing'
        max_results = 3
        api_key = ''

    ws.search('测试', _Settings(), timeout=5.0, verify_ssl=True)
    assert calls and calls[0].startswith('https://www.bing.com/search')


# ---------------------------------------------------------------- 进度与审计一致


def test_cancelled_tool_keeps_audit_and_progress_in_the_same_state(tmp_path):
    rows = []

    class _Audit:
        def record(self, tool, args, ok, chars, duration_ms, code=''):
            rows.append({'ok': ok, 'code': code})

    cancel = threading.Event()
    cancel.set()
    registry = ToolRegistry(
        [ToolSpec('fs_read', '读', {'type': 'object', 'properties': {'path': {'type': 'string'}}},
                  lambda args: ToolOutcome('读到了'), cancel=tx.CANCEL_COOPERATIVE,
                  timeout_s=30.0, idempotent=True)],
        audit=_Audit())
    items = list(registry.run_stream('fs_read', {'path': 'a.txt'}, cancel_event=cancel))
    terminal = [item for item in items if isinstance(item, agent_progress.ToolProgress)]
    assert terminal[-1].phase == agent_progress.PHASE_CANCELLED
    assert rows[-1]['ok'] is False and rows[-1]['code'] == tx.CODE_CANCELLED
