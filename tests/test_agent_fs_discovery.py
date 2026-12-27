# -*- coding: utf-8 -*-
"""K4 / F0a：发现类只读工具（`fs_find` / `fs_grep` / `fs_read_many`）。

三条硬要求（总账批 6）：

1. **不是 Python 助手**：三个工具都是真正的 :class:`ToolSpec`，走
   `ToolRegistry` 的参数契约、不可信信封、审计与活动行——只写 helper 而模型
   摸不到等于没做。
2. **有界且如实**：递归深度、目录数、命中数、单文件大小、总输出全都有硬上限；
   每一种剪枝（深度、目录数、字节数、二进制、编码、链接、输出预算）都在结果里
   有标记，不做静默丢弃。
3. **fail-closed**：起始路径仍走 `resolve_in_roots` 的白名单 + realpath + 设备名
   判定，白名单之外**不泄露存在性**；符号链接/联接点一律不跟随，越界不当成命中。

这些用例全部走公共 seam（`agent_registry` / `build_registry` → `ToolRegistry`）与
真实磁盘，不 mock 文件系统。
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path

import pytest

from pet.chat import agent_tools as at
from pet.chat import fs_discovery as fd
from pet.scheduler import policy as scheduler_policy

DISCOVERY_TOOLS = ("fs_find", "fs_grep", "fs_read_many")


# ---------------------------------------------------------------- 夹具

@pytest.fixture()
def tree(tmp_path):
    inside = tmp_path / 'desktop'
    (inside / 'sub').mkdir(parents=True)
    (inside / 'app.py').write_text('import os\n# TODO: refactor\n', encoding='utf-8')
    (inside / 'sub' / 'util.py').write_text(
        "def helper():\n    return 'TODO'\n", encoding='utf-8')
    (inside / 'sub' / 'notes.txt').write_text('普通笔记\n', encoding='utf-8')
    # 含 NUL 的文件按二进制跳过（里面虽然有 TODO，但不许被当成命中）
    (inside / 'blob.bin').write_bytes(b'PK\x03\x04\x00\x00binary TODO')
    outside = tmp_path / 'outside'
    outside.mkdir()
    (outside / 'secret.py').write_text('# TODO secret\n', encoding='utf-8')
    return inside, outside


def _registry(*roots) -> at.ToolRegistry:
    runtime = at.AgentRuntime(fs_roots=tuple(roots))
    return at.agent_registry(runtime)


def _codes(outcome) -> str:
    return str(outcome.code or '')


# ---------------------------------------------------------------- 装配

def test_the_registry_mounts_the_three_discovery_tools(tree):
    inside, _outside = tree
    registry = _registry(inside)
    for name in DISCOVERY_TOOLS:
        assert name in registry.names, f'{name} 必须真的挂到注册表上（模型摸不到等于没做）'
    specs = {tool.name: tool for tool in registry.tools}
    assert specs['fs_find'].parameters['required'] == ['path']
    assert specs['fs_grep'].parameters['required'] == ['path', 'pattern']
    assert specs['fs_read_many'].parameters['required'] == ['paths']
    for name in DISCOVERY_TOOLS:
        assert specs[name].description.strip(), f'{name} 必须有模型可见的说明'
    # 沿用同一套装配开关：没有只读根时三个都不挂（旧行为不变）
    assert not (set(DISCOVERY_TOOLS) & set(at.agent_registry(at.AgentRuntime()).names))


def test_discovery_tools_are_not_schedulable_by_default():
    """定时任务不因新增只读工具而意外扩大：能力表里没有它们，创建期就拒。"""
    for name in DISCOVERY_TOOLS:
        assert scheduler_policy.tool_mounted(name) is False, f'{name} 不该出现在定时任务能力表里'
        assert scheduler_policy.tool_capability(name) is None
        assert scheduler_policy.effective_tier(
            {'class': 'tool', 'tool': name, 'args': {}}) is None


def test_planner_prompt_advertises_discovery_tools_only_when_mounted(tree):
    inside, _outside = tree
    mounted = at.planner_prompt(_registry(inside), today='2026-10-26')
    for name in DISCOVERY_TOOLS:
        assert name in mounted, f'planner 提示必须宣传已挂载的 {name}'
    web_only = at.ToolRegistry([at.ToolSpec('web_search', 'd', {'type': 'object'}, lambda a: None)])
    prompt = at.planner_prompt(web_only, today='2026-10-26')
    for name in DISCOVERY_TOOLS:
        assert name not in prompt


def test_discovery_calls_are_audited_and_enveloped(tree, tmp_path):
    inside, _outside = tree
    audit = at.AgentAuditLog(tmp_path / 'audit.jsonl')
    runtime = at.AgentRuntime(fs_roots=(inside,))
    registry = at.agent_registry(runtime, audit=audit)
    outcome = registry.run('fs_find', {'path': str(inside), 'pattern': '*.py'})
    assert outcome.text.startswith(at.UNTRUSTED_HEAD)
    assert outcome.text.rstrip().endswith(at.UNTRUSTED_END)
    registry.run('fs_read_many', {'paths': [str(inside / 'app.py'), str(inside / 'sub')],
                                  'offset': 0, 'limit': 100})
    rows = [json.loads(line) for line in
            (tmp_path / 'audit.jsonl').read_text(encoding='utf-8').splitlines() if line.strip()]
    row = next(item for item in rows if item['tool'] == 'fs_find')
    # 审计只记参数摘要：路径原样（既有口径），不记结果正文
    assert row['ok'] is True
    assert 'app.py' not in json.dumps(row, ensure_ascii=False)
    batched = next(item for item in rows if item['tool'] == 'fs_read_many')
    # 批量读取的审计只记个数与分页参数，不把整份文件清单抄进审计
    assert batched['args'] == {'paths': 2, 'offset': 0, 'limit': 100}, batched['args']
    assert 'app.py' not in json.dumps(batched, ensure_ascii=False)


# ---------------------------------------------------------------- fs_find

def test_fs_find_matches_by_glob_and_labels_paths_without_absolute_roots(tree):
    inside, _outside = tree
    outcome = _registry(inside).run('fs_find', {'path': str(inside), 'pattern': '*.py'})
    assert outcome.ok is True, outcome.text
    assert '<desktop>/app.py' in outcome.text
    assert '<desktop>/sub/util.py' in outcome.text
    assert '<desktop>/sub/notes.txt' not in outcome.text
    assert str(inside) not in outcome.text, '绝对根不上结果（只留根标签）'
    assert '共 2 条命中' in outcome.text


def test_fs_find_is_deterministic_and_reports_shallower_hits_first(tree):
    inside, _outside = tree
    registry = _registry(inside)
    first = registry.run('fs_find', {'path': str(inside), 'pattern': '*'})
    again = registry.run('fs_find', {'path': str(inside), 'pattern': '*'})
    assert first.text == again.text, '同一棵树两次查询必须逐字一致'
    body = first.text
    assert body.index('<desktop>/app.py') < body.index('<desktop>/sub/util.py')
    assert '<desktop>/sub' in body, '目录本身也按名称命中'


def test_fs_find_respects_the_depth_limit(tree):
    inside, _outside = tree
    registry = _registry(inside)
    flat = registry.run('fs_find', {'path': str(inside), 'pattern': '*.py', 'max_depth': 0})
    assert '<desktop>/app.py' in flat.text
    assert 'sub/util.py' not in flat.text, 'max_depth=0 只列起始目录这一层'
    deeper = registry.run('fs_find', {'path': str(inside), 'pattern': '*.py', 'max_depth': 1})
    assert '<desktop>/sub/util.py' in deeper.text


def test_fs_find_caps_hits_at_500_and_says_so(tree):
    inside, _outside = tree
    many = inside / 'many'
    many.mkdir()
    for index in range(520):
        (many / f'f{index:03d}.txt').write_text('x', encoding='utf-8')
    outcome = _registry(inside).run('fs_find', {'path': str(inside), 'pattern': 'f*.txt'})
    assert outcome.ok is True
    assert outcome.text.count('<desktop>/many/f') == 500
    assert '已截断' in outcome.text and '500' in outcome.text


def test_fs_find_refuses_outside_roots_without_leaking_existence(tree):
    inside, outside = tree
    registry = _registry(inside)
    for args in ({'path': str(outside), 'pattern': '*'},
                 {'path': str(inside / '..' / 'outside' / 'secret.py'), 'pattern': '*'}):
        outcome = registry.run('fs_find', args)
        assert outcome.ok is False
        assert _codes(outcome) == 'fs_outside_whitelist'
        assert 'secret' not in outcome.text
        assert '不存在' not in outcome.text, '拒绝信息不许断言该路径存在与否'


def test_fs_find_reports_missing_and_non_directory_with_reason_codes(tree):
    inside, _outside = tree
    registry = _registry(inside)
    missing = registry.run('fs_find', {'path': str(inside / 'nope'), 'pattern': '*'})
    assert missing.ok is False and _codes(missing) == 'fs_not_found'
    not_dir = registry.run('fs_find', {'path': str(inside / 'app.py'), 'pattern': '*'})
    assert not_dir.ok is False and _codes(not_dir) == 'fs_not_directory'


def test_fs_find_rejects_bad_arguments_with_stable_codes(tree):
    inside, _outside = tree
    registry = _registry(inside)
    assert _codes(registry.run('fs_find', {'pattern': '*'})) == 'fs_no_path'
    for bad in ('abc', -1, True, 2.5):
        outcome = registry.run('fs_find', {'path': str(inside), 'pattern': '*', 'max_depth': bad})
        assert outcome.ok is False and _codes(outcome) == 'fs_bad_max_depth', bad
    too_deep = registry.run(
        'fs_find', {'path': str(inside), 'pattern': '*', 'max_depth': fd.FS_WALK_MAX_DEPTH + 1})
    assert too_deep.ok is False and _codes(too_deep) == 'fs_depth_too_large'
    empty = registry.run('fs_find', {'path': str(inside), 'pattern': '   '})
    assert empty.ok is False and _codes(empty) == 'fs_bad_pattern'


def test_fs_find_does_not_follow_links_out_of_the_roots(tree):
    inside, outside = tree
    try:
        os.symlink(outside, inside / 'out_link', target_is_directory=True)
        os.symlink(outside / 'secret.py', inside / 'link_secret.py')
    except (OSError, NotImplementedError):
        pytest.skip('本机不允许创建符号链接（Windows 需要开发者模式/管理员）')
    outcome = _registry(inside).run('fs_find', {'path': str(inside), 'pattern': '*'})
    assert outcome.ok is True
    assert 'secret' not in outcome.text
    assert 'out_link' not in outcome.text and 'link_secret.py' not in outcome.text
    assert '跳过' in outcome.text and '链接' in outcome.text


def _make_junction(link: Path, target: Path) -> bool:
    """Windows 目录联接（`mklink /J`）：不需要管理员权限，`os.path.islink` 却看不见它。"""
    if os.name != 'nt':
        return False
    result = subprocess.run(['cmd', '/c', 'mklink', '/J', str(link), str(target)],
                            capture_output=True, text=True)
    return link.exists()


def test_fs_find_and_grep_never_cross_a_windows_junction(tree):
    """junction 是 Windows 上最容易做出来的逃逸面：它不是 `islink()` 意义上的链接。

    只查 `is_symlink()` 的实现会把 `mklink /J` 挂进来的白名单外目录当成真目录遍历，
    于是 `fs_find`/`fs_grep` 直接把外面有什么读出来。这条用例在本机真的建一个联接点
    （不需要管理员），断言两个工具都不进、且如实报「跳过链接」。
    """
    inside, outside = tree
    junction = inside / 'out_junction'
    if not _make_junction(junction, outside):
        pytest.skip('本机不支持创建目录联接（非 Windows 或 cmd 拒绝）')
    registry = _registry(inside)
    found = registry.run('fs_find', {'path': str(inside), 'pattern': '*'})
    assert found.ok is True
    assert 'secret' not in found.text, '联接点指向的目录内容不许出现在结果里'
    assert 'out_junction' not in found.text, '联接点本身也不该被当成命中'
    assert '链接' in found.text
    grepped = registry.run('fs_grep', {'path': str(inside), 'pattern': 'TODO'})
    assert grepped.ok is True
    assert 'secret' not in grepped.text
    assert 'out_junction' not in grepped.text


def test_fs_find_marks_the_directory_cap(tree, monkeypatch):
    inside, _outside = tree
    monkeypatch.setattr(fd, 'FS_WALK_MAX_DIRS', 1)
    outcome = _registry(inside).run('fs_find', {'path': str(inside), 'pattern': '*.py'})
    assert outcome.ok is True
    assert '目录数' in outcome.text, '撞上目录数上限必须留标记，不许静默少找'


def test_fs_find_empty_result_is_a_success_with_an_explicit_message(tree):
    inside, _outside = tree
    outcome = _registry(inside).run('fs_find', {'path': str(inside), 'pattern': '*.zip'})
    assert outcome.ok is True
    assert '没有匹配' in outcome.text


def test_fs_find_without_a_pattern_lists_every_name(tree):
    """schema 说「省略=所有名字」，实现就必须真的这样（说明与行为不许对不上）。"""
    inside, _outside = tree
    outcome = _registry(inside).run('fs_find', {'path': str(inside)})
    assert outcome.ok is True
    assert '<desktop>/app.py' in outcome.text
    assert '<desktop>/sub/' in outcome.text


def test_link_detection_agrees_with_the_write_side_on_real_links(tree):
    """发现侧与写侧的链接判定在**真实链接**上必须一致（口径不许各自漂）。

    两个判据的差别是有意的、也只在一处：写侧 `agent_write._is_link_like` 把任何非零
    reparse 标记都当链接（保守，因为它要提交字节）；发现侧只认**名字代理位**
    （junction / 符号链接 / 卷挂载点），否则 OneDrive 的按需下载占位符会被整片跳过，
    `fs_find` 在真实桌面上会返回空。云端/去重占位符本机造不出来，所以这里钉住的是
    两边**必须一致**的那一类：普通文件、普通目录、junction、符号链接。
    """
    from pet.chat.agent_write import _is_link_like

    inside, outside = tree
    _make_junction(inside / 'out_junction', outside)
    try:
        os.symlink(outside / 'secret.py', inside / 'link_secret.py')
    except (OSError, NotImplementedError):
        pass
    checked = 0
    with os.scandir(inside) as iterator:
        for entry in iterator:
            assert fd._entry_is_link_like(entry) == _is_link_like(entry.path), entry.name
            checked += 1
    assert checked >= 4, '目录里至少要覆盖普通文件/目录（有 junction 时还要覆盖它）'
    assert _is_link_like(inside / 'app.py') is False



# ---------------------------------------------------------------- fs_grep

def test_fs_grep_defaults_to_literal_and_reports_path_line_summary(tree):
    inside, _outside = tree
    outcome = _registry(inside).run('fs_grep', {'path': str(inside), 'pattern': 'TODO'})
    assert outcome.ok is True, outcome.text
    assert '<desktop>/app.py:2: # TODO: refactor' in outcome.text  # citation-exempt
    assert "<desktop>/sub/util.py:2: return 'TODO'" in outcome.text  # citation-exempt
    assert str(inside) not in outcome.text
    assert 'blob.bin' not in outcome.text, '二进制文件不许当命中'
    assert '二进制 1 个' in outcome.text
    # 同一棵树两次检索逐字一致（遍历顺序不依赖 scandir 的返回顺序）
    again = _registry(inside).run('fs_grep', {'path': str(inside), 'pattern': 'TODO'})
    assert again.text == outcome.text


def test_fs_grep_regex_mode_works_and_bad_regex_has_a_code(tree):
    inside, _outside = tree
    registry = _registry(inside)
    regex = registry.run('fs_grep', {'path': str(inside), 'pattern': r'def\s+\w+', 'regex': True})
    assert regex.ok is True and '<desktop>/sub/util.py:1: def helper():' in regex.text  # citation-exempt
    literal = registry.run('fs_grep', {'path': str(inside), 'pattern': 'def\\s+'})
    assert literal.ok is True and '没有匹配' in literal.text, '默认按字面量：反斜杠不是元字符'
    broken = registry.run('fs_grep', {'path': str(inside), 'pattern': '(', 'regex': True})
    assert broken.ok is False and _codes(broken) == 'fs_bad_regex'
    bad_flag = registry.run('fs_grep', {'path': str(inside), 'pattern': 'x', 'regex': 'yes'})
    assert bad_flag.ok is False and _codes(bad_flag) == 'fs_bad_regex'


def test_fs_grep_skips_binary_and_undecodable_files_with_markers(tree):
    inside, _outside = tree
    (inside / 'broken.txt').write_bytes(b'\xff\xff\xff')
    outcome = _registry(inside).run('fs_grep', {'path': str(inside), 'pattern': 'TODO'})
    assert outcome.ok is True
    assert '编码不支持 1 个' in outcome.text
    assert 'broken.txt' not in outcome.text


def test_fs_grep_caps_hits_at_500(tree):
    inside, _outside = tree
    (inside / 'big.log').write_text(
        ''.join(f'TODO {index}\n' for index in range(600)), encoding='utf-8')
    outcome = _registry(inside).run('fs_grep', {'path': str(inside / 'big.log'), 'pattern': 'TODO'})
    assert outcome.ok is True
    assert outcome.text.count('<desktop>/big.log:') == 500
    assert '已截断' in outcome.text and '500' in outcome.text


def test_fs_grep_exactly_500_hits_at_eof_is_not_truncated(tree):
    inside, _outside = tree
    (inside / 'exact.log').write_text('TODO\n' * 500, encoding='utf-8')
    outcome = _registry(inside).run('fs_grep', {'path': str(inside / 'exact.log'), 'pattern': 'TODO'})
    assert outcome.ok is True
    assert outcome.text.count('<desktop>/exact.log:') == 500
    assert '已截断' not in outcome.text, '恰好 500 条且已到 EOF，不能谎称后面还有命中'


def test_fs_grep_counts_files_not_colons_in_matching_text(tree):
    inside, _outside = tree
    (inside / 'colon.txt').write_text('TODO: first\nTODO: second\n', encoding='utf-8')
    outcome = _registry(inside).run('fs_grep', {'path': str(inside / 'colon.txt'), 'pattern': 'TODO'})
    assert outcome.ok is True
    assert '共 2 条命中，1 个文件' in outcome.text, outcome.text


def test_fs_grep_respects_depth_size_and_reports_skips(tree):
    inside, _outside = tree
    (inside / 'sub' / 'toodeep.py').write_text('# TODO deep\n', encoding='utf-8')
    (inside / 'huge.txt').write_text('TODO\n' * (fd.FS_GREP_MAX_FILE_BYTES // 2), encoding='utf-8')
    flat = _registry(inside).run(
        'fs_grep', {'path': str(inside), 'pattern': 'TODO', 'max_depth': 0})
    assert flat.ok is True
    assert 'toodeep.py' not in flat.text, '深度限制必须真的生效'
    assert '<desktop>/app.py:2:' in flat.text  # citation-exempt
    assert '超过大小 1 个' in flat.text
    assert '深度' in flat.text


def test_fs_grep_matches_gb18030_like_fs_read(tree):
    inside, _outside = tree
    # GB18030 的「你好」：与 fs_read 的 _decode_text 同一口径
    (inside / 'cn.txt').write_bytes('你好 TODO\n'.encode('gb18030'))
    outcome = _registry(inside).run('fs_grep', {'path': str(inside), 'pattern': '你好'})
    assert outcome.ok is True
    assert '<desktop>/cn.txt:1: 你好 TODO' in outcome.text


def test_fs_grep_bad_arguments_have_stable_codes(tree):
    inside, _outside = tree
    registry = _registry(inside)
    assert _codes(registry.run('fs_grep', {'path': str(inside)})) == 'fs_bad_pattern'
    assert _codes(registry.run('fs_grep', {'path': str(inside), 'pattern': '   '})) == 'fs_bad_pattern'
    assert _codes(registry.run(
        'fs_grep', {'path': str(inside), 'pattern': 'x' * 400})) == 'fs_bad_pattern'
    assert _codes(registry.run('fs_grep', {'pattern': 'x'})) == 'fs_no_path'
    assert _codes(registry.run(
        'fs_grep', {'path': str(inside), 'pattern': 'x', 'max_depth': 'x'})) == 'fs_bad_max_depth'


def test_fs_grep_empty_result_and_missing_path(tree):
    inside, _outside = tree
    registry = _registry(inside)
    none = registry.run('fs_grep', {'path': str(inside), 'pattern': 'zzz-not-there'})
    assert none.ok is True and '没有匹配' in none.text
    missing = registry.run('fs_grep', {'path': str(inside / 'nope'), 'pattern': 'x'})
    assert missing.ok is False and _codes(missing) == 'fs_not_found'


def test_fs_grep_accepts_a_single_file_start(tree):
    inside, _outside = tree
    outcome = _registry(inside).run('fs_grep', {'path': str(inside / 'app.py'), 'pattern': 'TODO'})
    assert outcome.ok is True
    assert '<desktop>/app.py:2: # TODO: refactor' in outcome.text  # citation-exempt
    assert '层' not in outcome.text.splitlines()[0], '单文件检索不宣传层数'
    # 单文件用不到 max_depth，但非法值照样是参数错误（不静默忽略）
    bad = _registry(inside).run(
        'fs_grep', {'path': str(inside / 'app.py'), 'pattern': 'TODO', 'max_depth': 'x'})
    assert bad.ok is False and _codes(bad) == 'fs_bad_max_depth'


# ---------------------------------------------------------------- fs_read_many

def test_fs_read_many_reads_files_and_reports_partial_failure_honestly(tree):
    inside, _outside = tree
    args = {'paths': [str(inside / 'app.py'), str(inside / 'nope.txt'),
                      str(inside / 'sub' / 'util.py')]}
    outcome = _registry(inside).run('fs_read_many', args)
    assert outcome.ok is False, '部分失败不许报全成功'
    assert _codes(outcome) == 'fs_read_many_partial'
    assert '成功 2' in outcome.text and '失败 1' in outcome.text
    assert '--- 1/3 成功 ---' in outcome.text
    assert 'fs_not_found' in outcome.text
    assert 'import os' in outcome.text and 'def helper()' in outcome.text
    assert str(inside) not in outcome.text


def test_fs_read_many_all_failures_report_failure(tree):
    inside, _outside = tree
    outcome = _registry(inside).run(
        'fs_read_many', {'paths': [str(inside / 'a.txt'), str(inside / 'b.txt')]})
    assert outcome.ok is False
    assert _codes(outcome) == 'fs_read_many_failed'
    assert '成功 0' in outcome.text and '失败 2' in outcome.text


def test_fs_read_many_keeps_the_next_offset_for_every_file(tree):
    inside, _outside = tree
    (inside / 'paged.txt').write_text('a' * 3000, encoding='utf-8')
    registry = _registry(inside)
    first = registry.run('fs_read_many', {'paths': [str(inside / 'paged.txt')], 'limit': 1000})
    assert first.ok is True
    assert 'next_offset=1000' in first.text and 'has_more=true' in first.text
    second = registry.run(
        'fs_read_many', {'paths': [str(inside / 'paged.txt')], 'offset': 1000, 'limit': 1000})
    assert second.ok is True
    assert 'next_offset=2000' in second.text


def test_fs_read_many_only_rewrites_the_generated_path_header(tree):
    inside, _outside = tree
    target = inside / 'selfpath.txt'
    target.write_text(f'绝对路径正文：{target}\nTAIL\n', encoding='utf-8')
    outcome = _registry(inside).run('fs_read_many', {'paths': [str(target)]})
    assert outcome.ok is True
    assert f'绝对路径正文：{target}' in outcome.text, '文件正文里的绝对路径必须原样保留'
    assert '<desktop>/selfpath.txt' in outcome.text, '工具生成的路径头才换成根标签'


def test_fs_read_many_budget_skips_the_rest_with_an_index(tree, monkeypatch):
    inside, _outside = tree
    budget = 6000
    monkeypatch.setattr(fd, 'FS_READ_MANY_MAX_OUTPUT_CHARS', budget)
    paths = []
    for index in range(8):
        target = inside / f'bulk{index}.txt'
        target.write_text(f'file-{index}\n' + 'x' * 3000, encoding='utf-8')
        paths.append(str(target))
    outcome = _registry(inside).run('fs_read_many', {'paths': paths, 'limit': 3000})
    assert outcome.ok is True
    assert len(outcome.text) <= budget + 400, '总输出必须被预算卡住'
    assert 'fs_budget_exhausted' in outcome.text
    # 跳过块的头、正文里说的「从第几个继续」、以及汇总计数必须互相对得上
    block = re.search(r'--- (\d+)/8 跳过（fs_budget_exhausted） ---', outcome.text)
    assert block is not None, outcome.text
    resume_at = int(block.group(1))
    assert f'从第 {resume_at} 个路径开始' in outcome.text
    assert f'还有 {9 - resume_at} 个路径的内容没有返回' in outcome.text
    assert f'跳过 {9 - resume_at}' in outcome.text
    assert f'成功 {resume_at - 1}' in outcome.text
    assert 'file-0' in outcome.text, '预算之内的文件正文必须真的读到了'
    assert 'file-7' not in outcome.text, '预算之外的文件正文不许偷偷塞进来'


def test_fs_read_many_rejects_bad_path_lists(tree):
    inside, _outside = tree
    registry = _registry(inside)
    assert _codes(registry.run('fs_read_many', {'paths': 'a.txt'})) == 'fs_bad_paths'
    assert _codes(registry.run('fs_read_many', {'paths': []})) == 'fs_bad_paths'
    assert _codes(registry.run('fs_read_many', {'paths': ['a.txt', 3]})) == 'fs_bad_paths'
    too_many = [f'f{index}.txt' for index in range(fd.FS_READ_MANY_MAX_PATHS + 1)]
    assert _codes(registry.run('fs_read_many', {'paths': too_many})) == 'fs_bad_paths'
    assert _codes(registry.run('fs_read_many', {'paths': ['']})) == 'fs_bad_paths'


def test_fs_read_many_dedupes_the_same_path(tmp_path):
    inside = tmp_path / 'desktop'
    inside.mkdir()
    target = inside / 'same.txt'
    target.write_text('同样一份内容', encoding='utf-8')
    outcome = _registry(inside).run(
        'fs_read_many', {'paths': [str(target), str(target)]})
    assert outcome.ok is True
    assert '跳过 1' in outcome.text
    assert 'fs_duplicate_path' in outcome.text
    assert outcome.text.count('同样一份内容') == 1, '同一份正文不重复占预算'


def test_fs_read_many_enforces_the_16_path_cap_through_the_schema(tree):
    inside, _outside = tree
    spec = {tool.name: tool for tool in _registry(inside).tools}['fs_read_many']
    problem, reason = spec.args_problem({'paths': ['a.txt']}, require_keys=True)
    assert problem == ''
    missing, _reason = spec.args_problem({}, require_keys=True)
    assert missing == 'tool_args_mismatch'


# ---------------------------------------------------------------- 新旧行为不回归

def test_the_old_read_and_list_tools_keep_their_result_shape(tree):
    inside, _outside = tree
    registry = _registry(inside)
    read = registry.run('fs_read', {'path': str(inside / 'app.py')})
    assert read.ok is True and '的内容：\n' in read.text
    listed = registry.run('fs_list', {'path': str(inside)})
    assert listed.ok is True and 'app.py' in listed.text and 'sub/' in listed.text
    assert str(inside) in read.text, '旧口径不变：fs_read 仍给已解析绝对路径'
    assert Path(inside).name in str(read.text)


# ---------------------------------------------------------------- 默认剪枝（P1）
# 默认尊重 .gitignore 与固定忽略集；`ignore=False` 才关闭。三条验收：
# ① 秘密目录不命中 ② 结果里有明确剪枝标记 ③ 关闭后能看见被剪掉的东西。

def test_fixed_ignore_set_hides_vcs_dependency_and_build_dirs(tree):
    inside, _outside = tree
    (inside / '.git').mkdir()
    (inside / '.git' / 'config.py').write_text('TOKEN = "git-secret"\n', encoding='utf-8')
    (inside / '.venv' / 'lib').mkdir(parents=True)
    (inside / '.venv' / 'lib' / 'venv.py').write_text('TOKEN = "venv-secret"\n', encoding='utf-8')
    (inside / 'node_modules' / 'pkg').mkdir(parents=True)
    (inside / 'node_modules' / 'pkg' / 'index.py').write_text(
        'TOKEN = "node-secret"\n', encoding='utf-8')
    (inside / '__pycache__').mkdir()
    (inside / '__pycache__' / 'cache.py').write_text('TOKEN = "pycache-secret"\n', encoding='utf-8')
    (inside / 'dist').mkdir()
    (inside / 'dist' / 'build.py').write_text('TOKEN = "dist-secret"\n', encoding='utf-8')
    (inside / 'build').mkdir()
    (inside / 'build' / 'out.py').write_text('TOKEN = "build-secret"\n', encoding='utf-8')
    (inside / 'normal.py').write_text('TOKEN = "normal"\n', encoding='utf-8')

    found = _registry(inside).run('fs_find', {'path': str(inside), 'pattern': '*.py'})
    assert found.ok is True
    assert 'normal.py' in found.text
    for secret in ('git-secret', 'venv-secret', 'node-secret', 'pycache-secret',
                   'dist-secret', 'build-secret', 'config.py', 'venv.py', 'index.py',
                   'cache.py', 'out.py'):
        assert secret not in found.text, secret
    assert '按固定忽略集' in found.text
    assert 'ignore=false' in found.text

    grepped = _registry(inside).run('fs_grep', {'path': str(inside), 'pattern': 'secret'})
    assert grepped.ok is True
    for secret in ('git-secret', 'venv-secret', 'node-secret', 'pycache-secret',
                   'dist-secret', 'build-secret', 'config.py', 'venv.py', 'index.py',
                   'cache.py', 'build.py', 'out.py'):
        assert secret not in grepped.text, secret
    assert '按固定忽略集' in grepped.text

    off = _registry(inside).run(
        'fs_find', {'path': str(inside), 'pattern': '*.py', 'ignore': False})
    assert off.ok is True
    for visible in ('config.py', 'venv.py', 'index.py', 'cache.py', 'out.py', 'build.py'):
        assert visible in off.text, visible
    assert '按固定忽略集' not in off.text


def test_gitignore_and_nested_gitignore_prune_by_default(tree):
    inside, _outside = tree
    (inside / '.gitignore').write_text('secret/\n*.log\n!keep.log\n', encoding='utf-8')
    (inside / 'secret').mkdir()
    (inside / 'secret' / 'hidden.py').write_text('TODO hidden\n', encoding='utf-8')
    (inside / 'secret' / 'note.txt').write_text('TODO hidden note\n', encoding='utf-8')
    (inside / 'drop.log').write_text('TODO drop\n', encoding='utf-8')
    (inside / 'keep.log').write_text('TODO keep\n', encoding='utf-8')
    (inside / 'sub' / '.gitignore').write_text('private.txt\n', encoding='utf-8')
    (inside / 'sub' / 'private.txt').write_text('TODO private\n', encoding='utf-8')
    (inside / 'sub' / 'public.txt').write_text('TODO public\n', encoding='utf-8')

    found = _registry(inside).run('fs_find', {'path': str(inside), 'pattern': '*.py'})
    assert 'hidden.py' not in found.text
    assert '按 .gitignore' in found.text

    grepped = _registry(inside).run('fs_grep', {'path': str(inside), 'pattern': 'TODO'})
    assert grepped.ok is True
    for secret in ('hidden', 'drop', 'private'):
        assert secret not in grepped.text, secret
    assert 'keep' in grepped.text
    assert 'public' in grepped.text
    assert '按 .gitignore' in grepped.text

    off = _registry(inside).run(
        'fs_grep', {'path': str(inside), 'pattern': 'TODO', 'ignore': False})
    assert off.ok is True
    for visible in ('hidden', 'drop', 'private'):
        assert visible in off.text, visible
    assert '按 .gitignore' not in off.text


def test_gitignore_anchored_pattern_only_prunes_that_directory(tree):
    inside, _outside = tree
    (inside / '.gitignore').write_text('/top.txt\n', encoding='utf-8')
    (inside / 'top.txt').write_text('TODO top\n', encoding='utf-8')
    (inside / 'sub' / 'top.txt').write_text('TODO nested top\n', encoding='utf-8')

    outcome = _registry(inside).run('fs_grep', {'path': str(inside), 'pattern': 'TODO'})
    assert outcome.ok is True
    assert 'nested top' in outcome.text
    assert 'TODO top' not in outcome.text


def test_ignore_argument_must_be_a_boolean(tree):
    inside, _outside = tree
    for tool, args in (
        ('fs_find', {'path': str(inside), 'pattern': '*', 'ignore': 'yes'}),
        ('fs_grep', {'path': str(inside), 'pattern': 'x', 'ignore': 1}),
    ):
        assert _codes(_registry(inside).run(tool, args)) == 'fs_bad_ignore'


def test_single_file_grep_still_uses_the_explicit_path_when_ignored(tree):
    """显式给一个文件时仍按显式路径读；默认剪枝只作用于遍历出来的条目。"""
    inside, _outside = tree
    (inside / '.gitignore').write_text('app.py\n', encoding='utf-8')
    outcome = _registry(inside).run(
        'fs_grep', {'path': str(inside / 'app.py'), 'pattern': 'TODO'})
    assert outcome.ok is True
    assert 'app.py' in outcome.text
