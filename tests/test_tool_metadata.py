# -*- coding: utf-8 -*-
"""9A4a：工具元数据声明化（M1–M4）。

本文件是**规格**：下面的真值表写死了"每个工具可不可以并行、会不会毁东西、结果
能给 planner 多少字"。改任何一条声明都必须先改这张表——表就是被要求的那个声明式
契约，而不是实现细节的副本。

四组断言：

1. M1：`ToolSpec` 的三个新字段与它们的真值校验（违反就 `ValueError`）；
2. M2：枚举所有装配组合，**每一个**挂上来的工具都在真值表里，且三个声明值与表
   逐项相等；表本身不自相矛盾，`concurrent_safe` 只出现在只读工具上；
3. M3：任何 `destructive=True` 的工具在没有确认面时**一律被拒**（用既有原因码
   `no_surface` 与既有文案），且 handler 一次都没被调用；有确认面的正常路径行为不变；
4. M4：每工具结果预算生效时的 planner 字数，以及"写/执行/账本/回查类工具必须
   没有预算"。
"""

from __future__ import annotations

import dataclasses
import http.server
import json
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from pet.assistant import context_spill
from pet.assistant import plan as assistant_plan
from pet.chat import agent_progress
from pet.chat import agent_tools as at
from pet.chat import providers as pv
from pet.chat.models import ProviderConfig, WebSearchSettings
from pet.chat.providers import OpenAICompatibleProvider

# ---------------------------------------------------------------- 真值表（规格）

#: 工具名 → `(read_only, destructive, concurrent_safe)`。
#:
#: 口径（改表前先读）：
#: - `read_only`：不会改用户磁盘/配置/外部状态。**默认不成立**——没声明就不当只读；
#: - `destructive`：会删除/覆盖/把东西搬走（不可逆或"撤销要走另一条路"），按**影响
#:   半径**判定，不按"能不能撤销"判定：`fs_write` 覆写旧内容、`fs_move` 真的把源移走，
#:   两者都算；`fs_undo` / `fs_restore` / `fs_pdf_create` 只在"不覆盖已有内容"的前提下
#:   落盘，不算；
#: - `concurrent_safe`：允许与同轮其它并发调用同时跑（9A4b 才真正消费）。
TRUTH_TABLE = {
    # 只读证据类（全部并发安全）
    'fs_read': (True, False, True),
    'fs_list': (True, False, True),
    'fs_find': (True, False, True),
    'fs_grep': (True, False, True),
    'fs_read_many': (True, False, True),
    'fs_document': (True, False, True),
    # P5：按名字抽压缩包里的一个成员。只读（不落地、不写盘）→ 并发安全；它只挂
    # `agent_registry`（定时任务那条 `_fs_tools` 装配面看不到它），与 fs_document 同口径。
    'fs_archive_member': (True, False, True),
    'web_search': (True, False, True),
    'web_fetch': (True, False, True),
    'context_lookup': (True, False, True),
    'schedule_list': (True, False, True),
    # 只读但**不**并发：屏幕抓取共用同一份抓屏适配器与回合计数（见下方例外表）
    'screen_ocr': (True, False, False),
    'screen_look': (True, False, False),
    # 改盘/改记忆
    'memory_remember': (False, False, False),
    'memory_forget': (False, False, False),
    'fs_write': (False, True, False),
    'fs_edit': (False, True, False),
    'fs_undo': (False, False, False),
    'fs_move': (False, True, False),
    'fs_mkdir': (False, False, False),
    'fs_copy': (False, False, False),
    'fs_delete': (False, True, False),
    'fs_restore': (False, False, False),
    'fs_batch': (False, True, False),
    'fs_office_edit': (False, True, False),
    'fs_pdf_create': (False, False, False),
    # D11：一份统一 diff 一次改多处（`pet/chat/agent_patch.py`）。改的是**已存在**的
    # 文件内容 → 按影响半径算破坏性（与 `fs_edit` 同口径：有备份、能 fs_undo，但撤销要
    # 走另一条路）；多文件 + 多路径 ⇒ 不并发。`dry_run` 只校验不写盘，但它与真改共用
    # 同一份声明——三件套按**工具**判，不按参数判（保守方向）。
    'fs_patch': (False, True, False),
    'todo_write': (False, False, False),
    # 执行 / 定时
    'exec_shell': (False, True, False),
    'schedule_create': (False, False, False),
    'schedule_cancel': (False, True, False),
    'schedule_pause': (False, False, False),
    'schedule_resume': (False, False, False),
}

#: 工具名 → 每工具结果预算（进 planner 的字符上限；`None` = 沿用全局口径）。
#: 分页型工具（`fs_read` / `fs_document`）必须容得下自己的一页正文 20000 + 不可信
#: 信封与分页元数据，否则会把 `next_offset` 所在的尾部裁掉，分页契约随之失效。
BUDGET_TABLE = {
    'fs_read': 21000,
    'fs_list': 6000,
    'fs_find': 6000,
    'fs_grep': 6000,
    'fs_read_many': 12000,
    'fs_document': 21000,
    # 分页型证据：一页 20000 字 + 信封 + 分页/截断元数据（与 fs_read 同一个理由）
    'fs_archive_member': 21000,
    'web_search': 4000,
    'web_fetch': 10000,
    'screen_ocr': 4000,
    # 以下必须是 None：结果是事实（写/执行），或工具自己已经带上限（账本/回查）
    'fs_write': None,
    'fs_edit': None,
    'fs_undo': None,
    'fs_move': None,
    'fs_mkdir': None,
    'fs_copy': None,
    'fs_delete': None,
    'fs_restore': None,
    'fs_batch': None,
    'fs_office_edit': None,
    'fs_pdf_create': None,
    # 结果是事实（改了哪些文件、几处）：不设预算，只由工具自己的上限收口。
    'fs_patch': None,
    'memory_remember': None,
    'memory_forget': None,
    'todo_write': None,
    'context_lookup': None,
    'exec_shell': None,
    'schedule_create': None,
    'schedule_list': None,
    'schedule_cancel': None,
    'schedule_pause': None,
    'schedule_resume': None,
    'screen_look': None,
}

#: 只读却**不**声明并发的工具：理由写在这里，人审能直接看到（不是遗漏）。
#: 屏幕上两个工具共用 `AgentRuntime.screen_access` 那一份 GUI 抓屏适配器，并且都要
#: 读写同一个 `screen_budget` 计数容器；在没有证据说明那条通道可重入之前，声明
#: `concurrent_safe=True` 就是一句不能兑现的承诺（9A4b 会真的并发调用它们）。
CONCURRENCY_EXCEPTIONS = {
    'screen_ocr': '共用抓屏适配器 + 回合计数，未论证可重入',
    'screen_look': '共用抓屏适配器 + 回合计数，未论证可重入',
}

#: 破坏性工具被拦时用的原因码：**既有**的 `no_surface`（文案在 `DENIED_TEXT`）。
DENIED_CODE = 'no_surface'


# ---------------------------------------------------------------- 装配矩阵

def _plan_tools(tmp_path: Path) -> tuple:
    config = SimpleNamespace(dir=str(tmp_path), instance_id='slot-0')
    todo = assistant_plan.make_todo_tool(config, 'sess1')
    lookup = context_spill.lookup_tools(SimpleNamespace(enabled=True))
    return tuple(tool for tool in (todo, *lookup) if tool is not None)


def _runtime(tmp_path: Path, *, roots=True, write=False, memory=False,
             screen=False, vision=False, exec_=False, plan=False) -> at.AgentRuntime:
    workspace = tmp_path / 'ws'
    workspace.mkdir(exist_ok=True)
    return at.AgentRuntime(
        fs_roots=(workspace,) if roots else (),
        write_root=workspace if write else None,
        memory_path=(tmp_path / 'memory.json') if memory else None,
        screen_access=object() if screen else None,
        vision_ready=bool(vision),
        exec_coordinator=object() if exec_ else None,
        plan_path=(tmp_path / 'plan.json') if plan else None,
        plan_tools=_plan_tools(tmp_path) if plan else (),
    )


#: 全部装配组合：工具开/关、写开/关、执行开/关、只读根有无、记忆/屏幕/账本/回查。
_COMBOS = [
    dict(roots=False),
    dict(),
    dict(write=True),
    dict(exec_=True),
    dict(write=True, exec_=True),
    dict(write=True, exec_=True, memory=True, screen=True, vision=True, plan=True),
    dict(roots=False, exec_=True, plan=True),
]


def _mounted(tmp_path: Path, combo: dict) -> dict:
    registry = at.agent_registry(_runtime(tmp_path, **combo))
    return {tool.name: tool for tool in registry.tools}


@pytest.fixture(params=_COMBOS, ids=lambda combo: '+'.join(
    f'{key}' for key in sorted(combo)) or 'readonly-roots')
def combo(request):
    return request.param


# ---------------------------------------------------------------- M1：字段与校验

def test_m1_read_only_and_destructive_conflict():
    with pytest.raises(ValueError):
        at.ToolSpec('x', 'd', {'type': 'object'}, lambda args: None,
                    read_only=True, destructive=True)


def test_m1_destructive_cannot_be_concurrent_safe():
    with pytest.raises(ValueError):
        at.ToolSpec('x', 'd', {'type': 'object'}, lambda args: None,
                    destructive=True, concurrent_safe=True)


def test_m1_concurrent_safe_requires_read_only():
    with pytest.raises(ValueError):
        at.ToolSpec('x', 'd', {'type': 'object'}, lambda args: None,
                    concurrent_safe=True)


def test_m1_read_only_without_retry_declaration_is_legal():
    """只读但没声明重试是合法的保守配置——不在 M1 里造新约束。"""
    spec = at.ToolSpec('x', 'd', {'type': 'object'}, lambda args: None,
                       read_only=True, concurrent_safe=True)
    assert spec.retry is None and spec.idempotent is False


@pytest.mark.parametrize('value', [0, -1, True, '6000', 1.5])
def test_m1_result_budget_must_be_a_positive_int_or_none(value):
    with pytest.raises(ValueError):
        at.ToolSpec('x', 'd', {'type': 'object'}, lambda args: None,
                    result_budget=value)


def test_m1_defaults_are_conservative():
    spec = at.ToolSpec('x', 'd', {'type': 'object'}, lambda args: None)
    assert (spec.read_only, spec.destructive, spec.concurrent_safe) == (False, False, False)
    assert spec.result_budget is None


def test_m1_no_duplicate_interrupt_behavior_field():
    """中断行为只有 `cancel` 一个真源（`cooperative`/`precheck`），不设同义字段。"""
    assert not hasattr(at.ToolSpec, 'interrupt_behavior')
    assert 'interrupt_behavior' not in {field.name for field in dataclasses.fields(at.ToolSpec)}
    assert 'cancel' in {field.name for field in dataclasses.fields(at.ToolSpec)}


# ---------------------------------------------------------------- M2：全量表

def test_m2_mounted_tools_match_truth_table(tmp_path, combo):
    mounted = _mounted(tmp_path, combo)
    assert mounted, '这个组合至少要挂上一个工具，否则断言是空转的'
    missing = sorted(set(mounted) - set(TRUTH_TABLE))
    assert not missing, f'这些工具挂着却没在真值表里声明：{missing}'
    for name, tool in mounted.items():
        declared = (tool.read_only, tool.destructive, tool.concurrent_safe)
        assert declared == TRUTH_TABLE[name], (
            f'{name} 的声明 {declared} 与真值表 {TRUTH_TABLE[name]} 不一致')
        assert tool.result_budget == BUDGET_TABLE[name], (
            f'{name} 的 result_budget={tool.result_budget}，表里是 {BUDGET_TABLE[name]}')


def test_m2_every_truth_table_row_is_reachable(tmp_path):
    """表里每一行都必须真的能被装配出来（防"表里写了、代码里没有"）。"""
    mounted: set = set()
    for combo_kwargs in _COMBOS:
        mounted.update(_mounted(tmp_path, combo_kwargs))
    mounted.update(tool.name for tool in at._web_tools(
        SimpleNamespace(timeout=10.0, verify_ssl=True),
        SimpleNamespace(fetch_pages=True)))
    missing = sorted(set(TRUTH_TABLE) - mounted)
    assert not missing, f'真值表里有这些工具，但装配矩阵里没有出现：{missing}'
    assert set(BUDGET_TABLE) == set(TRUTH_TABLE), '两张表必须一一对应'


def test_m2_truth_table_is_self_consistent():
    for name, (read_only, destructive, concurrent_safe) in TRUTH_TABLE.items():
        assert not (read_only and destructive), f'{name}：只读工具不许被标成破坏性'
        assert not (destructive and concurrent_safe), f'{name}：破坏性动作不许并发'
        if concurrent_safe:
            assert read_only, f'{name}：只有只读工具才能声明并发'


def test_m2_only_read_only_tools_are_concurrent_safe(tmp_path):
    for combo_kwargs in _COMBOS:
        for name, tool in _mounted(tmp_path, combo_kwargs).items():
            if tool.concurrent_safe:
                assert tool.read_only, f'{name} 不只读却声明了 concurrent_safe'


def test_m2_read_only_tools_are_concurrent_safe_except_documented_capture_tools():
    for name, (read_only, _destructive, concurrent_safe) in TRUTH_TABLE.items():
        if not read_only:
            continue
        if name in CONCURRENCY_EXCEPTIONS:
            assert concurrent_safe is False, f'{name} 在例外表里，不该声明并发'
            continue
        assert concurrent_safe is True, f'只读工具 {name} 必须声明 concurrent_safe'


def test_m2_no_tool_is_declared_read_only_and_unmounted(tmp_path):
    """写族工具一旦被装配出来，就绝不能是只读的（误标 = 真值表立刻红）。"""
    write_family = {'fs_write', 'fs_edit', 'fs_undo', 'fs_move', 'fs_mkdir', 'fs_copy',
                    'fs_delete', 'fs_restore', 'fs_batch', 'fs_office_edit',
                    'fs_pdf_create'}
    mounted = _mounted(tmp_path, dict(write=True))
    for name in write_family:
        assert name in mounted, f'{name} 应该挂在写开的工作区里'
        assert mounted[name].read_only is False, f'{name} 被误标成只读'


def test_m2_web_only_registry_declares_its_tools():
    """`web_only` 组合（只有联网搜索、没有 agent 运行环境）同样必须逐项声明。"""
    config = SimpleNamespace(
        web_search=SimpleNamespace(enabled=True, fetch_pages=True),
        agent=None, timeout=10.0, verify_ssl=True)
    registry = at.build_registry(config)
    assert registry is not None and at.web_only(registry)
    assert set(registry.names) == {'web_search', 'web_fetch'}
    for tool in registry.tools:
        declared = (tool.read_only, tool.destructive, tool.concurrent_safe)
        assert declared == TRUTH_TABLE[tool.name]
        assert tool.result_budget == BUDGET_TABLE[tool.name]


def test_m2_evidence_tools_have_a_budget_and_fact_tools_have_none(tmp_path):
    mounted = _mounted(tmp_path, dict(write=True, exec_=True, memory=True,
                                     screen=True, vision=True, plan=True))
    for name in ('exec_shell', 'fs_write', 'todo_write', 'context_lookup'):
        assert mounted[name].result_budget is None, f'{name} 不许有结果预算'
    for name in ('fs_read', 'fs_grep', 'fs_read_many', 'fs_find', 'fs_document',
                 'web_search', 'web_fetch', 'screen_ocr'):
        if name in mounted:
            assert mounted[name].result_budget, f'{name} 是证据型工具，必须有预算'
    assert at._web_tools(
        SimpleNamespace(timeout=10.0, verify_ssl=True),
        SimpleNamespace(fetch_pages=True))[0].result_budget


def test_m2_module_budget_constants_match_the_table():
    assert at.RESULT_BUDGET_FS_READ == BUDGET_TABLE['fs_read']
    assert at.RESULT_BUDGET_FS_LIST == BUDGET_TABLE['fs_list']
    assert at.RESULT_BUDGET_FS_FIND == BUDGET_TABLE['fs_find']
    assert at.RESULT_BUDGET_FS_GREP == BUDGET_TABLE['fs_grep']
    assert at.RESULT_BUDGET_FS_READ_MANY == BUDGET_TABLE['fs_read_many']
    assert at.RESULT_BUDGET_FS_DOCUMENT == BUDGET_TABLE['fs_document']
    assert at.RESULT_BUDGET_FS_ARCHIVE_MEMBER == BUDGET_TABLE['fs_archive_member']
    assert at.RESULT_BUDGET_WEB_SEARCH == BUDGET_TABLE['web_search']
    assert at.RESULT_BUDGET_WEB_FETCH == BUDGET_TABLE['web_fetch']
    assert at.RESULT_BUDGET_SCREEN_OCR == BUDGET_TABLE['screen_ocr']


# ---------------------------------------------------------------- M3：破坏性动作

class _Spy:
    def __init__(self, handler):
        self.handler = handler
        self.calls = 0

    def __call__(self, args):
        self.calls += 1
        return self.handler(args)


def _spied(registry) -> tuple[at.ToolRegistry, dict]:
    """把每个工具的 handler 包一层计数（证明"没被执行"不靠结果文本猜）。"""
    spies: dict = {}
    tools = []
    for tool in registry.tools:
        spy = _Spy(tool.handler)
        spies[tool.name] = spy
        tools.append(dataclasses.replace(tool, handler=spy))
    return at.ToolRegistry(tools), spies


#: 每个破坏性工具的最小合法入参（只为过参数契约；被拦时 handler 一次都不会跑）。
_MIN_ARGS = {
    'fs_write': lambda ws: {'path': 'x.txt', 'content': 'x'},
    'fs_edit': lambda ws: {'path': 'x.txt', 'old_text': 'a', 'new_text': 'b'},
    'fs_move': lambda ws: {'source': 'a.txt', 'target': 'b.txt'},
    'fs_delete': lambda ws: {'path': 'x.txt'},
    'fs_batch': lambda ws: {'operations': [
        {'operation_id': 'op1', 'op': 'mkdir', 'path': 'newdir'}]},
    'fs_office_edit': lambda ws: {'path': 'x.xlsx', 'sheet': 'S', 'cell': 'B2', 'value': 1},
    # D11：最小合法补丁（只为过参数契约；被拦时 handler 一次都不会跑，磁盘不会动）。
    'fs_patch': lambda ws: {'patch': '--- a/x.txt\n+++ b/x.txt\n@@ -1,1 +1,1 @@\n-a\n+b\n'},
    'exec_shell': lambda ws: {'recipe_id': 'py_version'},
    'schedule_cancel': lambda ws: {'task_id_prefix': 'abc'},
}


def test_m3_every_destructive_tool_is_refused_without_a_confirmation_surface(tmp_path):
    """M3.2：遍历**所有** `destructive=True` 的工具，证明它们都会被拦。

    "没有确认面"的唯一判据是 `ToolRegistry` 的授权状态，而不是"工具名在不在某个
    集合里"：漏网的破坏性工具因此结构上不可能被放过。
    """
    workspace = tmp_path / 'ws'
    workspace.mkdir()
    base = at.agent_registry(_runtime(tmp_path, write=True, exec_=True, memory=True,
                                      screen=True, vision=True, plan=True))
    registry, spies = _spied(base)
    # 撤掉确认面：这一份注册表没有建立破坏性动作的既有确认/完全授权条件。
    registry = at.ToolRegistry(registry.tools, destructive_confirmed=False)
    destructive = [name for name in registry.names if TRUTH_TABLE[name][1]]
    assert destructive, '真值表里必须至少有一个破坏性工具，否则这条断言是空转的'
    for name in destructive:
        args = _MIN_ARGS[name](workspace)
        outcome = registry.run(name, args)
        assert outcome.ok is False, f'{name} 没有确认面却成功了'
        assert outcome.code == DENIED_CODE, f'{name} 的原因码是 {outcome.code}'
        assert agent_progress.DENIED_TEXT[DENIED_CODE] in outcome.text
        assert spies[name].calls == 0, f'{name} 的 handler 被执行了——门在动作之后'


def test_m3_read_only_tools_are_not_affected_by_the_destructive_gate(tmp_path):
    workspace = tmp_path / 'ws'
    workspace.mkdir()
    (workspace / 'note.txt').write_text('内容', encoding='utf-8')
    registry = at.ToolRegistry(
        at.agent_registry(_runtime(tmp_path)).tools, destructive_confirmed=False)
    outcome = registry.run('fs_read', {'path': str(workspace / 'note.txt')})
    assert outcome.ok is True and '内容' in outcome.text


def test_m3_authorized_registry_keeps_existing_behaviour(tmp_path):
    """M3.2：既有路径行为不变——有确认面的写/删工具照旧真的动手。"""
    workspace = tmp_path / 'ws'
    workspace.mkdir()
    registry = at.agent_registry(_runtime(tmp_path, write=True))
    written = registry.run('fs_write', {'path': 'a.txt', 'content': 'hello'})
    assert written.ok is True
    assert (workspace / 'a.txt').read_text(encoding='utf-8') == 'hello'
    deleted = registry.run('fs_delete', {'path': 'a.txt'})
    assert deleted.ok is True
    assert not (workspace / 'a.txt').exists()


def test_m3_refusal_happens_before_any_progress_or_side_effect(tmp_path):
    """未授权时不许先播一句「正在做」，也要留一行审计（模型可见 ⟺ 已记录）。"""
    workspace = tmp_path / 'ws'
    workspace.mkdir()
    (workspace / 'keep.txt').write_text('别动我', encoding='utf-8')
    audit = at.AgentAuditLog(tmp_path / 'audit.jsonl')
    registry = at.ToolRegistry(
        at.agent_registry(_runtime(tmp_path, write=True)).tools,
        audit=audit, destructive_confirmed=False)
    events = list(registry.run_stream('fs_delete', {'path': 'keep.txt'}))
    outcome = events[-1]
    assert isinstance(outcome, at.ToolOutcome) and outcome.code == DENIED_CODE
    assert all(getattr(item, 'phase', '') != 'start' for item in events
               if isinstance(item, at.ToolProgress))
    assert (workspace / 'keep.txt').exists(), '被拦的动作动了盘'
    rows = [json.loads(line) for line in
            Path(audit.path).read_text(encoding='utf-8').splitlines() if line.strip()]
    assert [row['code'] for row in rows] == [DENIED_CODE]


def test_m3_leaked_destructive_tool_cannot_run(tmp_path):
    """结构上不可能：新工具只要声明了 destructive，门就自动生效。"""
    ran: list = []
    spec = at.ToolSpec('brand_new_tool', 'd', {'type': 'object'},
                       lambda args: ran.append(1) or at.ToolOutcome('done'),
                       destructive=True)
    registry = at.ToolRegistry([spec], destructive_confirmed=False)
    outcome = registry.run('brand_new_tool', {})
    assert outcome.ok is False and outcome.code == DENIED_CODE
    assert ran == []


# ---------------------------------------------------------------- M4：结果预算

class _FakeEndpoint:
    """回放 JSON 规划响应（不访问外网）。"""

    def __init__(self, responses):
        self.responses = list(responses)
        self.requests: list[dict] = []
        endpoint = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(
                    self.rfile.read(int(self.headers.get('Content-Length', 0))).decode('utf-8'))
                endpoint.requests.append(body)
                message = endpoint.responses.pop(0)
                out = json.dumps({'choices': [{'message': message}]}).encode()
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
            'function': {'name': name,
                         'arguments': json.dumps(arguments, ensure_ascii=False)}}


def _grep_corpus(root: Path) -> list:
    """6 份各自能产出约 24000 字命中清单的文件（fs_grep 自己的输出上限）。"""
    files = []
    for index in range(6):
        path = root / f'corpus{index}.txt'
        line = 'needle ' + ('x' * 140)
        path.write_text('\n'.join(f'{line} {n:04d}' for n in range(160)), encoding='utf-8')
        files.append(path)
    return files


def _run_greps(url, workspace: Path, files: list) -> list:
    calls = [_tool_call(f'c{index}', 'fs_grep', {'path': str(path), 'pattern': 'needle'})
             for index, path in enumerate(files)]
    responses = [
        {'role': 'assistant', 'content': '', 'tool_calls': calls[:4]},
        {'role': 'assistant', 'content': '', 'tool_calls': calls[4:]},
        {'role': 'assistant', 'content': '无需工具'},
        {'role': 'assistant', 'content': '找到了'},
    ]
    runtime = at.AgentRuntime(max_rounds=3, fs_roots=(workspace,))
    config = ProviderConfig('t', base_url=url, model='m')
    config.web_search = WebSearchSettings(enabled=False)
    config.agent = runtime
    with _FakeEndpoint(responses) as endpoint:
        config.base_url = endpoint.url
        messages = [{'role': 'system', 'content': '你是桌宠'},
                    {'role': 'user', 'content': '在语料里找 needle'}]
        list(OpenAICompatibleProvider().stream(messages, config, threading.Event()))
        planner = [body for body in endpoint.requests if 'tools' in body]
    return planner


def _tool_messages(planner_body) -> list:
    return [message for message in planner_body['messages'] if message.get('role') == 'tool']


def _measure(workspace: Path) -> tuple[int, list[int], int]:
    """跑一遍 6 条 grep，量"进 planner 的工具正文"：合计/单条/被整段省略的条数。"""
    planner = _run_greps('http://127.0.0.1:1', workspace, _grep_corpus(workspace))
    messages = _tool_messages(planner[-1])
    sizes = [len(message['content']) for message in messages]
    hidden = sum(1 for message in messages
                 if str(message.get('content', '')).startswith('…（已省略'))
    return sum(sizes), sizes, hidden


def test_m4_result_budget_caps_each_result_and_keeps_every_result_visible(
        tmp_path, monkeypatch, capsys):
    """同一份 6×24000 字的 grep 结果：改前靠全局裁剪整段丢弃，改后每条都还在。"""
    workspace = tmp_path / 'ws'
    workspace.mkdir()

    original = at.build_registry

    def _no_budget(config):
        registry = original(config)
        tools = [dataclasses.replace(tool, result_budget=None) for tool in registry.tools]
        return at.ToolRegistry(tools)

    monkeypatch.setattr(at, 'build_registry', _no_budget)
    before_total, before_sizes, before_hidden = _measure(workspace)
    monkeypatch.undo()
    after_total, after_sizes, after_hidden = _measure(workspace)

    print(f'\n[9A4a M4] grep 6×24000 字结果进 planner：'
          f'改前 合计={before_total} 单条={before_sizes} 整段省略={before_hidden} 条；'
          f'改后 合计={after_total} 单条={after_sizes} 整段省略={after_hidden} 条')

    assert len(after_sizes) == 6 and len(before_sizes) == 6
    assert after_hidden == 0, '有了每工具预算之后，任何一条结果都不该被整段省略'
    assert before_hidden > 0, '没有每工具预算时，全局裁剪必须真的会整段丢掉旧结果'
    assert all(size <= at.RESULT_BUDGET_FS_GREP + 40 for size in after_sizes)
    assert after_total <= pv.PLANNER_MAX_CHARS, '每工具预算必须让它落在全局硬预算内'
    assert after_total > before_total, (
        '改后应保留更多证据：改前那 5 条被整段换成了省略标记，模型等于没看到')
    capsys.readouterr()


def test_m4_tools_without_a_budget_follow_the_global_planner_budget(tmp_path):
    """M5.2：没声明预算的工具行为逐字节不变（仍由全局口径收口）。"""
    registry = at.agent_registry(_runtime(tmp_path, write=True, exec_=True, plan=True))
    assert registry.result_budget('fs_list') == at.RESULT_BUDGET_FS_LIST
    assert registry.result_budget('fs_grep') == at.RESULT_BUDGET_FS_GREP
    for name in ('exec_shell', 'fs_write', 'todo_write', 'context_lookup'):
        assert registry.result_budget(name) is None, f'{name} 不许有结果预算'
    assert registry.result_budget('no_such_tool') is None


def test_m4_paging_metadata_survives_the_tool_budget(tmp_path, monkeypatch):
    """分页型工具的预算必须容得下自己的一页：`next_offset` 不许被外层裁掉。

    `fs_read` 的预算是 21000（一页 20000 + 信封/分页元数据），所以一整页读完后
    planner 里仍然带着 `next_offset`/`has_more`，模型能接着读下一页。
    """
    workspace = tmp_path / 'ws'
    workspace.mkdir()
    (workspace / 'long.txt').write_text('z' * 30000, encoding='utf-8')
    calls = [_tool_call('c1', 'fs_read', {'path': str(workspace / 'long.txt'),
                                          'limit': 20000})]
    responses = [
        {'role': 'assistant', 'content': '', 'tool_calls': calls},
        {'role': 'assistant', 'content': '无需工具'},
        {'role': 'assistant', 'content': '读完了'},
    ]
    runtime = at.AgentRuntime(max_rounds=2, fs_roots=(workspace,))
    config = ProviderConfig('t', base_url='http://127.0.0.1:1', model='m')
    config.web_search = WebSearchSettings(enabled=False)
    config.agent = runtime
    with _FakeEndpoint(responses) as endpoint:
        config.base_url = endpoint.url
        list(OpenAICompatibleProvider().stream(
            [{'role': 'user', 'content': '读一下 long.txt'}], config, threading.Event()))
        planner = [body for body in endpoint.requests if 'tools' in body]
    content = _tool_messages(planner[-1])[0]['content']
    assert '规划预算：省略' not in content, '一整页正文不该被每工具预算裁掉'
    assert 'next_offset=' in content and 'has_more=true' in content
    assert len(content) <= at.RESULT_BUDGET_FS_READ


def test_m4_budget_is_applied_before_the_global_clipper():
    """预算是"先于全局预算收口"：超限如实标注省略量，标记沿用既有字面量。"""
    body = 'a' * 50000
    capped = pv._apply_result_budget(body, 6000)
    assert len(capped) <= 6000
    assert '规划预算：省略' in capped
    assert capped.startswith('a') and capped.endswith('a'), '头尾都要留（尾部常有分页/剪枝标记）'
    assert pv._apply_result_budget('短结果', 6000) == '短结果'
    assert pv._apply_result_budget(body, None) == body
