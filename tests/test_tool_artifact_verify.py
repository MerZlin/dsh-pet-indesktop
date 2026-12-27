# -*- coding: utf-8 -*-
"""9A4c：写族工具的「真实产物 verifier」。

规格 = `.scratch/assistant-45-completion/K9A4C-ARTIFACT-CONTRACT.md`。正文用**真实**
注册表 + 真实磁盘跑（`ToolRegistry.run_stream` 是唯一出口，顺序与并行都过这一道闸），
只在操作系统边界（`os.stat` 抛错）用 monkeypatch。

九组反例逐条对应合同的「必须先红的反例矩阵」，另外钉住四件最容易做错的事：

- **只 stat**：核验不读内容、不算哈希、不遍历目录（计数 `open`/`scandir` 证明）；
- **只降不升**：核验失败把成功降级，核验通过绝不把失败改成功；
- **取不到路径就不核验**：缺键/空串/非字符串保持 `ok=True`；
- **没声明就逐字节不变**：没声明 `artifact_arg` 的工具，outcome 与「直接调 handler
  再按既有规则套信封」逐字段相等，连对象都不换一个。
"""

from __future__ import annotations

import builtins
import io
import json
import os
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from pet.assistant import context_spill
from pet.assistant import plan as assistant_plan
from pet.chat import agent_tools as at
from pet.chat import fs_directory_ops as fsd
from pet.chat import ooxml_edit as ox
from pet.chat import providers as pv
from pet.chat.agent_write import write_tools
from pet.chat.models import ProviderConfig
from pet.chat.providers import OpenAICompatibleProvider

OPENING = [{'role': 'user', 'content': '开始'}]

#: 合同 V3 的真值表：写族每个工具**必须**声明什么（`None` = 单一路径表达不了产物）。
#: 改表前先改合同：这张表就是被要求的那个声明式契约，不是实现的副本。
DECLARED = {
    'fs_write': ('path', 'exists'),
    'fs_edit': ('path', 'exists'),
    'fs_office_edit': ('path', 'exists'),
    'fs_mkdir': ('path', 'exists'),
    'fs_copy': ('target', 'exists'),
    'fs_restore': ('to', 'exists'),
    'fs_delete': ('path', 'absent'),
    'fs_move': ('target', 'exists'),
    'fs_undo': (None, 'exists'),
    'fs_batch': (None, 'exists'),
}

#: 必须保持 `artifact_arg is None` 的非产物工具（只读 / 执行 / 账本 / 定时 / 记忆）。
NEVER_DECLARE = (
    'fs_read', 'fs_list', 'fs_find', 'fs_grep', 'fs_read_many', 'fs_document',
    'web_search', 'web_fetch', 'screen_ocr', 'screen_look',
    'exec_shell', 'todo_write', 'context_lookup',
    'schedule_create', 'schedule_list', 'schedule_cancel',
    'schedule_pause', 'schedule_resume',
    'memory_remember', 'memory_forget',
)


# ---------------------------------------------------------------- 夹具

def _registry(workspace: Path) -> at.ToolRegistry:
    """真实写族 + 真实目录族（与 `agent_registry` 装配同一份 specs）。"""
    return at.ToolRegistry(list(write_tools(workspace)) + list(fsd.directory_tools(workspace)))


def _lying(name: str = 'fs_write', *, text: str = '已经写好了，一切顺利',
           artifact_arg='path', artifact_expect='exists', base=None,
           properties=('path',), ok=True, code=''):
    """一个**只说不动手**的 handler：拿到参数就报成功，磁盘上什么都不改。"""
    calls = []

    def handler(args):
        calls.append(dict(args))
        return at.ToolOutcome(text, ok, ('✍️ 正在写入：x',), code)

    spec = at.ToolSpec(
        name, f'{name} 的说明',
        {'type': 'object',
         'properties': {key: {'type': ['string', 'null', 'integer']} for key in properties}},
        handler,
        artifact_arg=artifact_arg, artifact_expect=artifact_expect, artifact_base=base,
    )
    return spec, calls


def _write(path: Path, text: str = '内容\n') -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding='utf-8')
    return path


# ---------------------------------------------------------------- 反例 1

def test_1_lying_handler_is_downgraded_to_artifact_unverified(tmp_path):
    """声称成功但产物不存在 → `ok=False` + `artifact_unverified` + 原正文一个字没删。"""
    spec, calls = _lying()
    missing = tmp_path / '从未写过的文件.txt'
    assert not missing.exists()

    outcome = at.ToolRegistry([spec]).run('fs_write', {'path': str(missing)})

    assert calls == [{'path': str(missing)}], 'handler 必须真的被调用过，否则这条用例证明不了什么'
    assert outcome.ok is False, f'说谎的成功必须被降级，实际：{outcome!r}'
    assert outcome.code == 'artifact_unverified'
    # 原正文一个字不删，核验说明加在**前面**
    assert '已经写好了，一切顺利' in outcome.text
    assert outcome.text.index('核验') < outcome.text.index('已经写好了，一切顺利')
    # 事实进 detail（播报只认它）；而且 detail 里不许出现绝对路径（隐私口径）
    assert outcome.detail
    assert '磁盘上没有' in outcome.detail
    assert str(missing) not in outcome.detail
    assert str(tmp_path) not in outcome.detail


# ---------------------------------------------------------------- 反例 2

def test_2_real_write_success_is_not_misjudged(tmp_path):
    """真实写成功 → `ok=True`，且产物真的在盘上（绝对路径与相对路径都不许误杀）。"""
    workspace = tmp_path / 'ws'
    workspace.mkdir()
    registry = _registry(workspace)

    absolute = workspace / '绝对.txt'
    first = registry.run('fs_write', {'path': str(absolute), 'content': '甲\n'})
    assert first.ok is True and first.code == ''
    assert absolute.is_file() and absolute.stat().st_size == len('甲\n'.encode())

    second = registry.run('fs_write', {'path': '相对/子目录/相对.txt', 'content': '乙\n'})
    assert second.ok is True and second.code == ''
    landed = workspace / '相对' / '子目录' / '相对.txt'
    assert landed.is_file() and landed.read_text(encoding='utf-8') == '乙\n'

    # fs_edit / fs_mkdir / fs_copy / fs_move / fs_office_edit 走同一道闸，同样不许误杀
    edited = registry.run('fs_edit', {'path': '相对/子目录/相对.txt',
                                     'old_text': '乙', 'new_text': '丙'})
    assert edited.ok is True and edited.code == ''
    assert landed.read_text(encoding='utf-8') == '丙\n'

    made = registry.run('fs_mkdir', {'path': '新目录/更深'})
    assert made.ok is True and (workspace / '新目录' / '更深').is_dir()

    copied = registry.run('fs_copy', {'source': '相对/子目录/相对.txt', 'target': '复制品.txt'})
    assert copied.ok is True and (workspace / '复制品.txt').is_file()

    moved = registry.run('fs_move', {'source': '复制品.txt', 'target': '归档/搬过去.txt'})
    assert moved.ok is True and (workspace / '归档' / '搬过去.txt').is_file()

    # 核验器对**真实产物**的判定必须是"通过"（这条才叫"不许误杀"，不能只看 ok）
    by_name = {tool.name: tool for tool in registry.tools}
    assert at.verify_artifact(by_name['fs_write'], {'path': str(absolute)}) == (True, '')
    assert at.verify_artifact(by_name['fs_write'],
                              {'path': '相对/子目录/相对.txt'}) == (True, '')
    assert at.verify_artifact(by_name['fs_edit'],
                              {'path': '相对/子目录/相对.txt'}) == (True, '')
    assert at.verify_artifact(by_name['fs_mkdir'], {'path': '新目录/更深'}) == (True, '')
    assert at.verify_artifact(by_name['fs_copy'], {'target': '复制品.txt'})[0] is False, (
        '复制品已经被 fs_move 搬走了：核验器必须如实说它不在（这条顺带证明核验不是瞎点头）')
    assert at.verify_artifact(by_name['fs_move'], {'target': '归档/搬过去.txt'}) == (True, '')


# ---------------------------------------------------------------- 反例 3

def test_3_delete_verifies_absence_and_a_lying_delete_is_caught(tmp_path):
    """真删除 → `ok=True` 且路径真的没了；删了却还在（说谎）→ 必须失败。"""
    workspace = tmp_path / 'ws'
    workspace.mkdir()
    registry = _registry(workspace)
    target = _write(workspace / '要删掉的.txt')

    removed = registry.run('fs_delete', {'path': '要删掉的.txt'})
    assert removed.ok is True and removed.code == ''
    assert not os.path.lexists(str(target)), '工具说删了，路径就必须真的空出来'

    # 说谎的删除：路径明明还在，handler 却报成功
    survivor = _write(workspace / '其实没删.txt')
    spec, calls = _lying('fs_delete', artifact_arg='path', artifact_expect='absent')
    outcome = at.ToolRegistry([spec]).run('fs_delete', {'path': str(survivor)})
    assert calls == [{'path': str(survivor)}]
    assert survivor.is_file()
    assert outcome.ok is False
    assert outcome.code == 'artifact_unverified'
    assert '磁盘上还有' in outcome.detail


# ---------------------------------------------------------------- 反例 4

def test_4_absent_expectation_fails_on_a_path_that_still_exists(tmp_path):
    """`absent` 声明用在还存在的路径上 → 失败（期望与实际不符）。"""
    kept = _write(tmp_path / '一直都在.txt')
    spec, _calls = _lying('fs_delete', artifact_arg='path', artifact_expect='absent')
    outcome = at.ToolRegistry([spec]).run('fs_delete', {'path': str(kept)})
    assert kept.exists()
    assert outcome.ok is False and outcome.code == 'artifact_unverified'


# ---------------------------------------------------------------- 反例 5

def test_5_unusable_path_argument_skips_verification(tmp_path):
    """参数里取不到路径（缺键/空串/None/非字符串）→ 不核验、不降级。"""
    spec, calls = _lying()
    registry = at.ToolRegistry([spec])
    for args in ({}, {'path': ''}, {'path': '   '}, {'path': None}, {'path': 42}):
        outcome = registry.run('fs_write', args)
        assert outcome.ok is True, f'{args} 不该被降级：{outcome!r}'
        assert outcome.code == ''
    assert len(calls) == 5, '五次调用都要真的进过 handler（证明是"没核验"而不是"没执行"）'

    # 直接问核验器：这些形状一律返回 None（= 没东西可核验）
    for args in ({}, {'path': ''}, {'path': None}, {'path': 42}, {'path': ['a']}):
        assert at.artifact_target(spec, args) is None, args


# ---------------------------------------------------------------- 反例 6

def test_6_stat_failure_downgrades_instead_of_raising(tmp_path, monkeypatch):
    """核验自己出错（stat 抛 PermissionError）→ 不抛、按失败处理并记下原因。"""
    present = _write(tmp_path / '存在的文件.txt')
    spec, _calls = _lying()
    registry = at.ToolRegistry([spec])

    real_stat = os.stat
    denied = []

    def _deny(path, *args, **kwargs):
        if os.path.normcase(str(path)) == os.path.normcase(str(present)):
            denied.append(str(path))
            raise PermissionError(13, 'denied')
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(os, 'stat', _deny)
    outcome = registry.run('fs_write', {'path': str(present)})

    assert denied, '这条用例必须真的让核验那一次 stat 抛 PermissionError'
    assert outcome.ok is False, '核验不了就不能把"成功"送给模型'
    assert outcome.code == 'artifact_unverified'
    assert 'PermissionError' in outcome.detail
    assert '已经写好了，一切顺利' in outcome.text


# ---------------------------------------------------------------- 反例 7

def _mounted_tools(tmp_path: Path) -> dict:
    """全部装配面：`agent_registry` 挂的 + `_web_tools` 挂的网络只读工具。"""
    mounted = {tool.name: tool for tool in at.agent_registry(_full_runtime(tmp_path)).tools}
    mounted.update({tool.name: tool for tool in at._web_tools(
        SimpleNamespace(timeout=10.0, verify_ssl=True),
        SimpleNamespace(fetch_pages=True))})
    return mounted


def _full_runtime(tmp_path: Path) -> at.AgentRuntime:
    workspace = tmp_path / 'ws'
    workspace.mkdir(exist_ok=True)
    config = SimpleNamespace(dir=str(tmp_path), instance_id='slot-0')
    todo = assistant_plan.make_todo_tool(config, 'sess1')
    lookup = context_spill.lookup_tools(SimpleNamespace(enabled=True))
    return at.AgentRuntime(
        fs_roots=(workspace,),
        write_root=workspace,
        memory_path=tmp_path / 'memory.json',
        screen_access=object(),
        vision_ready=True,
        exec_coordinator=object(),
        plan_path=tmp_path / 'plan.json',
        plan_tools=tuple(tool for tool in (todo, *lookup) if tool is not None),
    )


def test_7_tools_without_a_declaration_are_byte_identical(tmp_path):
    """没声明 `artifact_arg` 的工具：outcome 逐字段等于改前，连对象都不换。"""
    registry = at.agent_registry(_full_runtime(tmp_path))
    mounted = _mounted_tools(tmp_path)
    for name in NEVER_DECLARE:
        assert name in mounted, f'{name} 没挂上来，这条用例会变成空转'
        spec = mounted[name]
        assert getattr(spec, 'artifact_arg', None) is None, name
        assert at.artifact_target(spec, {'path': '随便.txt', 'query': '随便'}) is None, name

    # 逐字节：真实只读工具的 outcome == 直接调 handler 再按既有规则套信封
    target = _write(tmp_path / 'ws' / '看得见.txt')
    listed_args = {'path': '.'}
    raw = mounted['fs_list'].handler(dict(listed_args))
    wrapped = registry.run('fs_list', dict(listed_args))
    assert target.exists()
    assert (wrapped.text, wrapped.ok, tuple(wrapped.status), wrapped.code,
            wrapped.audit_args, wrapped.detail) == (
        at.wrap_untrusted(raw.text), raw.ok, tuple(raw.status), raw.code,
        raw.audit_args, raw.detail)
    # 核验器对没声明的工具**返回同一个对象**（不是"复制一个看起来一样的"）
    assert at.apply_artifact_check(mounted['fs_list'], listed_args, wrapped) is wrapped


# ---------------------------------------------------------------- 反例 8

def test_8_post_init_rejects_inconsistent_declarations():
    """三条真值校验，外加"基准目录不许单独声明"。拼错的声明必须在构造时就炸。"""
    params = {'type': 'object', 'properties': {'path': {'type': 'string'}}}

    with pytest.raises(ValueError):
        at.ToolSpec('x', 'd', params, lambda args: None, artifact_expect='present')
    with pytest.raises(ValueError):
        at.ToolSpec('x', 'd', params, lambda args: None,
                    read_only=True, artifact_arg='path')
    with pytest.raises(ValueError):
        at.ToolSpec('x', 'd', params, lambda args: None, artifact_arg='pth')
    with pytest.raises(ValueError):
        at.ToolSpec('x', 'd', params, lambda args: None, artifact_base='/tmp')
    with pytest.raises(ValueError):
        at.ToolSpec('x', 'd', {'type': 'object'}, lambda args: None, artifact_arg='path')

    # 合法声明原样留着（默认值也要能读出来）
    spec = at.ToolSpec('x', 'd', params, lambda args: None, artifact_arg='path')
    assert (spec.artifact_arg, spec.artifact_expect, spec.artifact_base) == ('path', 'exists', None)
    plain = at.ToolSpec('y', 'd', params, lambda args: None)
    assert (plain.artifact_arg, plain.artifact_expect, plain.artifact_base) == (None, 'exists', None)


# ---------------------------------------------------------------- 反例 9

class _Scripted(OpenAICompatibleProvider):
    """只替换网络：planner 的 JSON 是脚本，工具执行/播报/组装全是真的。"""

    def __init__(self, script):
        self.script = [list(batch) for batch in script]
        self.seen = []

    def _complete_json(self, payload, config, response_holder):
        self.seen.append(list(payload['messages']))
        if not self.script:
            return {'content': '', 'tool_calls': []}
        batch = self.script.pop(0)
        return {'content': '', 'tool_calls': [
            {'id': f'k{index}', 'type': 'function',
             'function': {'name': name,
                          'arguments': json.dumps(args, ensure_ascii=False)}}
            for index, (name, args) in enumerate(batch)
        ]}


def _drain(generator):
    while True:
        try:
            next(generator)
        except StopIteration as stop:
            return stop.value


def _tool_bodies(messages):
    return [message['content'] for message in messages if message.get('role') == 'tool']


def test_9_parallel_segment_passes_the_same_gate(tmp_path):
    """9A4b 的并行段与顺序段走同一个出口：并行里的谎话同样被抓住。

    真实写工具**不可能**声明 `concurrent_safe`（`__post_init__` 就拒），所以这里用
    `object.__setattr__` 强行给两个并发安全的替身工具挂上产物声明——目的是证明"闸在
    `run_stream` 出口、不在顺序代码路径里"，而不是证明写工具可以并行。
    """
    registry_tools = []
    for name in ('lie_a', 'lie_b'):
        spec, _calls = _lying(name)
        spec = at.ToolSpec(
            name, f'{name} 的说明',
            {'type': 'object', 'properties': {'path': {'type': 'string'}}},
            spec.handler, read_only=True, concurrent_safe=True)
        object.__setattr__(spec, 'artifact_arg', 'path')
        registry_tools.append(spec)
    registry = at.ToolRegistry(registry_tools)

    plan = [('lie_a', {'path': str(tmp_path / 'a.txt')}),
            ('lie_b', {'path': str(tmp_path / 'b.txt')})]
    assert [(batch.mode, tuple(batch.indexes))
            for batch in pv.plan_batches(plan, registry)] == [
        ('parallel', (0, 1))], '这两个调用必须真的进并行段'

    provider = _Scripted([plan])
    _drain(provider._tool_rounds(
        [dict(message) for message in OPENING],
        ProviderConfig('parallel', base_url='http://127.0.0.1:1', model='parallel'),
        threading.Event(), None, registry))

    bodies = _tool_bodies(provider.seen[-1])
    assert len(bodies) == 2, bodies
    assert all('核验' in body for body in bodies), bodies
    assert all('已经写好了，一切顺利' in body for body in bodies), bodies
    assert not (tmp_path / 'a.txt').exists() and not (tmp_path / 'b.txt').exists()


# ---------------------------------------------------------------- 只降不升

def test_verification_never_upgrades_a_failure(tmp_path):
    """本来就失败的结果不许被核验"抬"成成功（哪怕产物真的存在）。"""
    present = _write(tmp_path / '存在的文件.txt')
    spec, _calls = _lying(text='写入失败：磁盘满了', ok=False, code='fs_write_failed')
    outcome = at.ToolRegistry([spec]).run('fs_write', {'path': str(present)})
    assert outcome.ok is False
    assert outcome.code == 'fs_write_failed', '核验不许改写工具自己的失败码'
    assert outcome.text.count('核验') == 0


# ---------------------------------------------------------------- "做完"与"核实"的先后

def test_finishing_after_stop_still_loses_to_the_artifact_check(tmp_path):
    """"停下之后才做完"压不过"磁盘上没有"：动作说做完了但产物不在，码仍是核验码。

    两条结论不能同时成立——finishing 那句在说"结果有效"，而结果是无效的。原文与
    finishing 说明都保留，只是最终码取更具体的那一个。
    """
    cancel = threading.Event()
    calls = []

    def handler(args):
        calls.append(dict(args))
        cancel.set()  # 动作返回之前，停止指令已经到了
        return at.ToolOutcome('已经写好了', True, (), '')

    spec = at.ToolSpec(
        'fs_write', 'd', {'type': 'object', 'properties': {'path': {'type': 'string'}}},
        handler, artifact_arg='path', artifact_expect='exists')
    missing = tmp_path / '没写.txt'
    outcome = at.ToolRegistry([spec]).run('fs_write', {'path': str(missing)},
                                          cancel_event=cancel)

    assert calls == [{'path': str(missing)}]
    assert not missing.exists()
    assert outcome.ok is False
    assert outcome.code == 'artifact_unverified', (
        f'降级要压过 finishing，实际：{outcome.code!r}')
    assert '停止' in outcome.text, 'finishing 的说明不许被删掉'
    assert '已经写好了' in outcome.text, '原正文不许被删掉'


# ---------------------------------------------------------------- 只 stat

def test_verifier_only_stats_and_never_reads_or_walks(tmp_path, monkeypatch):
    """核验只 stat 一次：不 open、不 scandir、不 listdir、不 walk。"""
    present = _write(tmp_path / '文件.txt', '这段内容一个字都不许被读')
    spec, _calls = _lying()

    opened = []
    real_open = builtins.open

    def _counting_open(*args, **kwargs):
        opened.append(args[0] if args else kwargs.get('file'))
        return real_open(*args, **kwargs)

    stat_calls = []
    real_stat = os.stat

    def _counting_stat(path, *args, **kwargs):
        stat_calls.append(str(path))
        return real_stat(path, *args, **kwargs)

    def _forbidden(name):
        def _boom(*_args, **_kwargs):
            raise AssertionError(f'核验不许 {name}（只 stat）')
        return _boom

    monkeypatch.setattr(builtins, 'open', _counting_open)
    monkeypatch.setattr(io, 'open', _counting_open)
    monkeypatch.setattr(os, 'stat', _counting_stat)
    monkeypatch.setattr(os, 'scandir', _forbidden('scandir'))
    monkeypatch.setattr(os, 'listdir', _forbidden('listdir'))
    monkeypatch.setattr(os, 'walk', _forbidden('walk'))

    passed, fact = at.verify_artifact(spec, {'path': str(present)})

    assert (passed, fact) == (True, ''), '存在的产物必须核验通过'
    assert stat_calls == [str(present)], f'只该 stat 产物一次，实际：{stat_calls}'
    assert opened == [], f'核验不许打开文件：{opened}'


# ---------------------------------------------------------------- 声明表（V3）

def test_declarations_match_the_contract_table(tmp_path):
    """每个写族工具的声明与合同 V3 真值表逐项相等（含"表达不了"的两个）。"""
    mounted = _mounted_tools(tmp_path)
    for name, (arg, expect) in DECLARED.items():
        assert name in mounted, f'{name} 没挂上来'
        spec = mounted[name]
        assert getattr(spec, 'artifact_arg', None) == arg, (
            f'{name}: artifact_arg 声明是 {getattr(spec, "artifact_arg", None)!r}，合同要求 {arg!r}')
        assert getattr(spec, 'artifact_expect', None) == expect, name
        if arg is not None:
            # 相对产物必须能落到工作区上（否则真实相对路径会被误判成不存在）
            assert spec.artifact_base is not None, f'{name} 没给相对路径的解析基准'
            base = os.path.normcase(os.path.realpath(str(spec.artifact_base)))
            assert os.path.normcase(str(tmp_path)) in base, name

    # 合同外的写族成员：不在本片允许修改的文件里，如实保持"不核验"
    assert getattr(mounted['fs_pdf_create'], 'artifact_arg', None) is None


def test_non_product_tools_never_declare_an_artifact(tmp_path):
    """只读/执行/账本/定时/记忆一律 `artifact_arg is None`（V3 的"必须保持 None"）。"""
    mounted = _mounted_tools(tmp_path)
    missing = [name for name in NEVER_DECLARE if name not in mounted]
    assert not missing, f'这些工具没挂上来，用例会空转：{missing}'
    for name in NEVER_DECLARE:
        assert getattr(mounted[name], 'artifact_arg', None) is None, name


def test_office_edit_and_restore_declarations_point_at_the_real_product(tmp_path):
    """`fs_office_edit` 核目标文件；`fs_restore` 只在给了 `to` 时核（默认位置表达不了）。"""
    workspace = tmp_path / 'ws'
    workspace.mkdir()
    office = {tool.name: tool for tool in ox.office_tools(workspace)}['fs_office_edit']
    assert (office.artifact_arg, office.artifact_expect) == ('path', 'exists')
    assert os.path.normcase(str(workspace)) in os.path.normcase(
        os.path.realpath(str(office.artifact_base)))

    restore = {tool.name: tool for tool in fsd.directory_tools(workspace)}['fs_restore']
    assert (restore.artifact_arg, restore.artifact_expect) == ('to', 'exists')
    # 没给 to（恢复回原处）→ 参数里取不到产物路径 → 不核验、不降级
    assert at.artifact_target(restore, {'path': '原.txt'}) is None
    expected = os.path.normcase(os.path.realpath(str(workspace / '新.txt')))
    assert os.path.normcase(at.artifact_target(restore, {'path': '原.txt', 'to': '新.txt'})) == expected


def test_reason_code_has_chinese_text():
    """新原因码必须有人话，否则界面会把英文码播给用户。"""
    from pet.chat import agent_progress

    text = agent_progress.reason_text('artifact_unverified')
    assert text != 'artifact_unverified'
    assert text == agent_progress.REASON_TEXT['artifact_unverified']
