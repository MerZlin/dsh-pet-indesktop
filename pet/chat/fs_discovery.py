# -*- coding: utf-8 -*-
"""K4 / F0a：发现类只读工具（`fs_find` / `fs_grep` / `fs_read_many`）。

**为什么单独一个模块**：`agent_tools.py` 已经承担注册表、白名单、审计、web / 记忆 /
进度等职责，`agent_write.py` 承担整个写事务面。发现类（按名字递归找、按内容检索、
批量读）是把已有的只读能力组合起来的一层**新职责**，放进这两个骨架文件只会让它们
继续膨胀（总账 F0a）。这里只做发现与编排，安全的每一道闸仍然复用既有实现：

- 起始路径一律走 `agent_tools.resolve_in_roots`（白名单 + realpath + 设备名 + 不泄露
  存在性），本模块不另写一套路径判定；
- 正文读取一律调用 `agent_tools._fs_read`（同一套 200 KB 上限、二进制/编码判定、
  offset/limit 分页与 next_offset 语义、.docx 正文提取），本模块**没有第二套读取
  逻辑**，也不自己算 total/EOF；
- 工具仍然是 `ToolSpec`，于是参数契约、不可信信封、审计与活动行全部由
  `ToolRegistry` 那一处收口（模型真的能调用，不是只存在于 Python 里的 helper）。

三条硬边界：

1. **有界**：递归深度、访问目录数、命中数、单文件字节、总输出字符全都有硬上限，
   每一个上限都对应一个**明确标记**（见 :data:`PRUNE_*`）——剪枝从不静默。
2. **不跟随链接**：符号链接/目录联接点一个都不进（Windows 的 junction 也是），
   否则一次 `fs_find` 就能把白名单外的目录结构读出来；跳过的链接如实计数。
3. **确定性**：遍历是「广度优先 + 同层按名称排序」，同一棵树两次查询逐字一致；
   不依赖 `os.scandir` 的返回顺序，也不受文件系统哈希影响。
"""

from __future__ import annotations

import fnmatch
import logging
import os
import re
import stat
from collections import deque
from pathlib import Path
from typing import NamedTuple

from . import tool_execution as tx
from .agent_tools import (
    FS_DISCOVERY_TIMEOUT_S,
    FS_READ_PAGE_MAX_CHARS,
    RESULT_BUDGET_FS_FIND,
    RESULT_BUDGET_FS_GREP,
    RESULT_BUDGET_FS_READ_MANY,
    ToolError,
    ToolOutcome,
    ToolSpec,
    _decode_text,
    _fs_read,
    _is_device_name,
    _norm,
    _paging_args,
    _paging_int_arg,
    _within,
    resolve_in_roots,
)

log = logging.getLogger(__name__)

# ---------------------------------------------------------------- 上限

#: 递归层数上限（`max_depth` 的硬顶）。0 = 只看起始目录这一层。
FS_WALK_MAX_DEPTH = 8
#: 默认层数：够覆盖常见的「下载里那个子目录」场景，又不至于一次扫穿整棵家目录。
FS_WALK_DEFAULT_DEPTH = 4
#: 一次发现最多访问的目录数（含起始目录）。撞上就停，并给标记。
FS_WALK_MAX_DIRS = 2000

#: 命中上限（两个工具共用 500 条：进上下文的是一份清单，不是一次全量导出）。
FS_DISCOVERY_MAX_HITS = 500
#: 输出字符上限：500 行 × 每行几十字，留出根标签较长的余量。
FS_FIND_MAX_OUTPUT_CHARS = 20000
FS_GREP_MAX_OUTPUT_CHARS = 24000

#: fs_grep 单文件读取上限（超过就跳过，不做「只 grep 前一半」的假命中）。
FS_GREP_MAX_FILE_BYTES = 512 * 1024
#: 命中行只在结果里给摘要：整行原样塞进上下文会把一份 minified 文件变成一屏。
FS_GREP_MAX_LINE_CHARS = 200
#: 匹配模式长度上限（正则模式串太长既没人读得懂，也放大回溯风险）。
FS_GREP_MAX_PATTERN_CHARS = 300

#: 批量读取：一次最多 16 个路径、单页默认 4000 字、总输出 20000 字。
FS_READ_MANY_MAX_PATHS = 16
FS_READ_MANY_PAGE_CHARS = 4000
FS_READ_MANY_MAX_OUTPUT_CHARS = 20000

#: 固定忽略集（P1）：默认不进这些目录。它们是「发现类工具」的硬边界，**不是**可被
#: 项目 `.gitignore` 里的 `!` 反向放行的白名单（项目文件能撤销的只有它自己的规则）。
#: `ignore=false` 才一起关闭。
FS_IGNORE_NAMES = frozenset({
    '.git', '.venv', 'node_modules', '__pycache__', 'dist', 'build',
})

#: `.gitignore` 的文件读取上限与规则总数上限（防止一个畸形仓库把遍历拖成解析器）。
FS_IGNORE_MAX_BYTES = 256 * 1024
FS_IGNORE_MAX_RULES = 5000

#: 剪枝标记（每一种剪枝都有自己的措辞，测试与报告都按这些字面量核对）。
PRUNE_HIT_CAP = '…（已截断：命中超过 {cap} 条，后面的没有列出）'
PRUNE_DIR_CAP = '…（访问目录数到上限 {cap} 个，剩下的目录没有进去）'
PRUNE_DEPTH = '…（递归深度上限 {depth} 层：有 {count} 个目录没有继续往下）'
PRUNE_LINK = '…（跳过 {count} 个链接：发现类工具不跟随符号链接/联接点）'
PRUNE_OUTPUT = '…（输出长度到上限 {cap} 字，后面的命中没有列出）'
PRUNE_BINARY = '二进制 {count} 个'
PRUNE_SIZE = '超过大小 {count} 个'
PRUNE_DECODE = '编码不支持 {count} 个'
PRUNE_UNREADABLE = '读不了的目录 {count} 个'
PRUNE_GITIGNORE = ('…（按 .gitignore 剪掉 {count} 项：{dirs} 个目录、{files} 个文件；'
                   '可用 ignore=false 关闭）')
PRUNE_FIXED_IGNORE = ('…（按固定忽略集剪掉 {count} 项：{dirs} 个目录、{files} 个文件；'
                      '固定集 .git / .venv / node_modules / __pycache__ / dist / build；'
                      '可用 ignore=false 关闭）')
PRUNE_IGNORE_RULES = '…（.gitignore 规则超过上限 {cap} 条，后面的规则没有生效）'


# ---------------------------------------------------------------- 参数

def _pattern_arg(payload: dict, *, required: bool = True) -> str:
    """匹配模式：去空白后必须非空、不超过上限。"""
    raw = payload.get('pattern')
    if raw is None:
        if not required:
            return '*'
        raise ToolError('没有给出要匹配的模式（pattern）', code='fs_bad_pattern')
    if not isinstance(raw, str):
        raise ToolError('pattern 必须是字符串', code='fs_bad_pattern')
    text = raw.strip()
    if not text:
        raise ToolError('匹配模式是空的', code='fs_bad_pattern')
    if len(text) > FS_GREP_MAX_PATTERN_CHARS:
        raise ToolError(
            f'匹配模式太长（超过 {FS_GREP_MAX_PATTERN_CHARS} 字）', code='fs_bad_pattern')
    return text


def _depth_arg(payload: dict) -> int:
    """递归层数：只收整值（`2` / `2.0` / `"2"`），布尔与小数一律拒绝。

    与 `fs_read` 的 offset/limit 同一套整数口径（复用 `_paging_int_arg`）：静默取整
    会让模型以为自己查了很深的一棵树，实际只看了第一层。
    """
    value = _paging_int_arg(payload, 'max_depth')
    if value is None:
        return FS_WALK_DEFAULT_DEPTH
    if value < 0:
        raise ToolError('max_depth 不能是负数（0 = 只看起始目录这一层）',
                        code='fs_bad_max_depth')
    if value > FS_WALK_MAX_DEPTH:
        raise ToolError(
            f'max_depth 超过上限 {FS_WALK_MAX_DEPTH} 层', code='fs_depth_too_large')
    return value


def _regex_flag(payload: dict) -> bool:
    raw = payload.get('regex', False)
    if raw is None:
        return False
    if not isinstance(raw, bool):
        raise ToolError('regex 只能是 true 或 false', code='fs_bad_regex')
    return raw


def _ignore_flag(payload: dict) -> bool:
    """默认 ``True``：尊重 `.gitignore` 与固定忽略集；显式 ``false`` 才全量遍历。"""
    raw = payload.get('ignore', True)
    if raw is None:
        return True
    if not isinstance(raw, bool):
        raise ToolError('ignore 只能是 true 或 false', code='fs_bad_ignore')
    return raw


# ---------------------------------------------------------------- 路径标签

def _resolved_roots(roots) -> tuple:
    """把白名单根解析**一次**：`realpath` 是系统调用，逐文件解析等于给每个命中多打一次。

    返回 ``((真实路径, 根目录名), ...)``；:func:`_label_in` 只吃这个元组。
    """
    resolved: list = []
    for root in roots or ():
        path = Path(os.path.realpath(str(root)))
        resolved.append((path, path.name or str(path)))
    return tuple(resolved)


def _label_in(path, resolved_roots) -> str:
    """已解析路径 → `<根目录名>/相对路径`；不在任何根下时只留最后一段名字。"""
    text = Path(path)
    for root, name in resolved_roots:
        if not _within(text, root):
            continue
        try:
            rel = text.relative_to(root).as_posix()
        except ValueError:
            continue
        # `relative_to` 对「就是根自己」返回 `.`，不是空串：不加这一条根会变成 `<ws>/.`。
        return f'<{name}>/{rel}' if rel and rel != '.' else f'<{name}>'
    return text.name


def _label(path, roots) -> str:
    """便捷版（冷路径）：先解析根再打标签。

    结果会进模型上下文、审计与工作记录：绝对路径既是隐私正文，也会因为换机器而失效。
    根标签与 `work_record` 的 `<Desktop>/notes.txt` 同一形态。
    """
    return _label_in(path, _resolved_roots(roots))


def _status_target(raw, roots) -> str:
    """进度行目标：**只给最后一段名字**（进度行会落盘进会话的 activity 行）。"""
    text = str(raw or '').strip()
    if not text:
        return ''
    try:
        resolved = resolve_in_roots(text, roots)
    except ToolError:
        return Path(text.replace('\\', '/')).name
    return _label(resolved, roots)


# ---------------------------------------------------------------- 遍历

class _Walk:
    """一次目录遍历的计数与剪枝状态（纯数据，供结果末尾如实汇总）。"""

    __slots__ = (
        'dirs', 'depth_pruned', 'dir_capped', 'links', 'unreadable',
        'gitignore_dirs', 'gitignore_files', 'fixed_dirs', 'fixed_files',
        'ignore_rules_truncated',
    )

    def __init__(self) -> None:
        self.dirs = 0
        self.depth_pruned = 0
        self.dir_capped = False
        self.links = 0
        self.unreadable = 0
        #: P1：按 `.gitignore` / 固定忽略集剪掉的目录与文件（分开计数，标记里如实说）。
        self.gitignore_dirs = 0
        self.gitignore_files = 0
        self.fixed_dirs = 0
        self.fixed_files = 0
        self.ignore_rules_truncated = False

    def note_ignored(self, reason: str, is_dir: bool) -> None:
        """记一项被忽略的条目；原因只有 ``fixed`` / ``gitignore`` 两种。"""
        if reason == 'fixed':
            if is_dir:
                self.fixed_dirs += 1
            else:
                self.fixed_files += 1
        elif reason == 'gitignore':
            if is_dir:
                self.gitignore_dirs += 1
            else:
                self.gitignore_files += 1


class _Entry(NamedTuple):
    """遍历出来的一个条目。``size`` 来自 scandir 的缓存属性，调用方不必再 stat 一次。"""

    path: Path
    name: str
    is_dir: bool
    size: int


#: 名字代理位（Windows 文档里的 `IsReparseTagNameSurrogate`）：置位表示这个 reparse
#: point 是「另一个东西的别名」——junction（`IO_REPARSE_TAG_MOUNT_POINT`）、符号链接
#: （`IO_REPARSE_TAG_SYMLINK`）、卷挂载点。走不走进去只看这一位。
#:
#: 为什么不直接照抄写侧的 `agent_write._is_link_like`（任何非零 reparse 标记都算）：
#: 写侧判的是"我要不要往这个路径提交字节"，宁可保守；发现侧判的是"这棵目录树里还有
#: 什么"，而 OneDrive 的文件按需下载占位符（`IO_REPARSE_TAG_CLOUD_*`）**不是**代理位，
#: 它们是普通文件。把整片 OneDrive 桌面当链接跳过，`fs_find` 在真实机器上会直接返回
#: 空清单——那是比漏判更糟的失败方向。两个判据的差异在
#: `tests/test_agent_fs_discovery.py` 里有对照用例写明。
_NAME_SURROGATE_BIT = 0x20000000


def _entry_is_link_like(entry) -> bool:
    """`DirEntry` 版的链接判定：用 scandir 已给出的属性，不为每个条目多打一次 `lstat`。

    只认「名字代理」这一类 reparse point（junction / 符号链接 / 卷挂载点）与真正的
    `S_ISLNK`。云端占位符、去重占位符照常遍历。
    """
    try:
        info = entry.stat(follow_symlinks=False)
    except OSError:
        # 认不出身份：不当链接，外层 `is_dir`/`is_file` 会把它记成"读不了的目录/条目"。
        return False
    if stat.S_ISLNK(info.st_mode):
        return True
    return bool(getattr(info, 'st_reparse_tag', 0) & _NAME_SURROGATE_BIT)


# ---------------------------------------------------------------- 忽略规则（P1）
# 目标：默认尊重项目自己的 `.gitignore` 与固定忽略集，同时不引入 `pathspec` 之类
# 新依赖。实现的是 gitignore 的常用子集：注释、`!` 取反、前导 `/` 锚定、尾随 `/`
# 只匹配目录、`*` / `?` / `[]` / `**`。规则按「后出现者胜」求值（git 的语义）。
#
# **已知取舍**：父目录被忽略后不再下降，所以 `!` 不能在"已被忽略的目录里面"把某个
# 子项重新捞回来（git 本身也要求先重新包含父目录）。这条取舍对秘密目录是更安全的
# 方向：宁可少看见，不可漏剪。

def _is_escaped(text: str, index: int) -> bool:
    """``text[index]`` 前面是否有奇数个反斜杠（用于"尾随空格是否被转义"）。"""
    count = 0
    cursor = index - 1
    while cursor >= 0 and text[cursor] == '\\':
        count += 1
        cursor -= 1
    return count % 2 == 1


def _strip_trailing_spaces(text: str) -> str:
    while text.endswith(' ') and not _is_escaped(text, len(text) - 1):
        text = text[:-1]
    return text


def _glob_to_regex(pattern: str) -> re.Pattern:
    """gitignore glob → 编译后的正则（大小写不敏感；路径分隔符固定为 ``/``）。"""
    out: list[str] = []
    index = 0
    length = len(pattern)
    while index < length:
        char = pattern[index]
        if char == '\\':
            index += 1
            if index < length:
                out.append(re.escape(pattern[index]))
                index += 1
            else:
                out.append(re.escape('\\'))
        elif char == '*':
            if index + 1 < length and pattern[index + 1] == '*':
                cursor = index
                while cursor < length and pattern[cursor] == '*':
                    cursor += 1
                if cursor < length and pattern[cursor] == '/':
                    out.append('(?:.*/)?')
                    cursor += 1
                else:
                    out.append('.*')
                index = cursor
            else:
                out.append('[^/]*')
                index += 1
        elif char == '?':
            out.append('[^/]')
            index += 1
        elif char == '[':
            cursor = index + 1
            if cursor < length and pattern[cursor] in '!^':
                cursor += 1
            if cursor < length and pattern[cursor] == ']':
                cursor += 1
            while cursor < length and pattern[cursor] != ']':
                cursor += 1
            if cursor >= length:
                out.append(re.escape('['))
                index += 1
                continue
            content = pattern[index + 1:cursor]
            if content.startswith('!'):
                content = '^' + content[1:]
            elif content.startswith('^'):
                content = '\\' + content
            content = content.replace('\\', '\\\\')
            out.append('[' + content + ']')
            index = cursor + 1
        else:
            out.append(re.escape(char))
            index += 1
    return re.compile(''.join(out), re.IGNORECASE)


class _IgnoreRule(NamedTuple):
    """一条已编译的 gitignore 规则（``base`` 是它所在目录）。"""

    base: Path
    regex: re.Pattern
    negated: bool
    dir_only: bool
    anchored: bool
    has_slash: bool

    def matches(self, path: Path, name: str, is_dir: bool) -> bool:
        if self.dir_only and not is_dir:
            return False
        try:
            relative = path.relative_to(self.base).as_posix()
        except ValueError:
            return False
        target = relative if (self.has_slash or self.anchored) else name
        return self.regex.fullmatch(target) is not None


def _parse_ignore_line(line: str, base: Path) -> _IgnoreRule | None:
    """一行 `.gitignore` → 规则；注释/空行/坏行返回 ``None``。"""
    text = _strip_trailing_spaces(str(line or '').rstrip('\r\n'))
    if not text or text.startswith('#'):
        return None
    negated = False
    if text.startswith('!'):
        negated = True
        text = text[1:]
    elif text.startswith('\\!'):
        text = text[1:]  # 字面量 `!`，不是取反
    if text.startswith('\\#'):
        text = text[1:]  # 字面量 `#`，不是注释
    if not text:
        return None
    anchored = False
    if text.startswith('/'):
        anchored = True
        text = text[1:]
    dir_only = False
    if text.endswith('/'):
        dir_only = True
        text = text[:-1]
    if not text:
        return None
    return _IgnoreRule(
        base=base,
        regex=_glob_to_regex(text),
        negated=negated,
        dir_only=dir_only,
        anchored=anchored,
        has_slash='/' in text,
    )


def _load_gitignore(directory: Path) -> tuple[list[_IgnoreRule], bool]:
    """读一个目录的 `.gitignore`；返回 ``(规则, 是否截断)``，坏文件按空处理。"""
    path = directory / '.gitignore'
    try:
        if path.is_symlink():
            return [], False  # 说明文件本身是链接：不跟（与发现类工具同一条纪律）
        if not path.is_file():
            return [], False
        with path.open('rb') as handle:
            raw = handle.read(FS_IGNORE_MAX_BYTES + 1)
    except OSError:
        return [], False
    truncated = len(raw) > FS_IGNORE_MAX_BYTES
    raw = raw[:FS_IGNORE_MAX_BYTES]
    text = raw.decode('utf-8', 'replace')
    rules: list[_IgnoreRule] = []
    for line in text.splitlines():
        rule = _parse_ignore_line(line, directory)
        if rule is not None:
            rules.append(rule)
            if len(rules) >= FS_IGNORE_MAX_RULES:
                truncated = True
                break
    return rules, truncated


class _IgnorePolicy:
    """一条遍历分支的忽略规则链（不可变；子目录在父链上追加自己的规则）。"""

    __slots__ = ('enabled', 'rules', 'truncated')

    def __init__(self, *, enabled: bool = True, rules=(), truncated: bool = False) -> None:
        self.enabled = bool(enabled)
        self.rules = tuple(rules)
        self.truncated = bool(truncated)

    def with_gitignore(self, directory: Path) -> '_IgnorePolicy':
        if not self.enabled:
            return self
        rules, truncated = _load_gitignore(directory)
        if not rules and not truncated:
            return self
        combined = self.rules + tuple(rules)
        truncated = self.truncated or truncated or len(combined) > FS_IGNORE_MAX_RULES
        if len(combined) > FS_IGNORE_MAX_RULES:
            combined = combined[:FS_IGNORE_MAX_RULES]
        return _IgnorePolicy(enabled=True, rules=combined, truncated=truncated)

    def ignored(self, path: Path, name: str, is_dir: bool) -> str:
        """→ ``'fixed'`` / ``'gitignore'`` / ``''``（最后一条匹配规则说了算）。"""
        if not self.enabled:
            return ''
        if name.casefold() in FS_IGNORE_NAMES:
            return 'fixed'  # 固定集是安全底线，项目 `.gitignore` 不能反向放行
        matched: _IgnoreRule | None = None
        for rule in self.rules:
            if rule.matches(path, name, is_dir):
                matched = rule
        if matched is None or matched.negated:
            return ''
        return 'gitignore'


def _initial_ignore_policy(start: Path, roots, enabled: bool) -> _IgnorePolicy:
    """把起始目录**祖先链**上的 `.gitignore` 先装进口袋（根规则也要生效）。

    只沿允许根之内向上走：没有根信息时只读起始目录自己的 `.gitignore`，不越界去
    翻家目录。
    """
    if not enabled:
        return _IgnorePolicy(enabled=False)
    policy = _IgnorePolicy(enabled=True)
    containing = [
        root for root, _name in _resolved_roots(roots) if _within(start, root)
    ]
    if not containing:
        return policy
    root_path = min(containing, key=lambda item: len(item.parts))
    chain = []
    current = start
    while True:
        chain.append(current)
        if current == root_path:
            break
        parent = current.parent
        if parent == current:
            break
        current = parent
        if len(chain) > 256:  # 畸形深路径的保险丝
            break
    for directory in list(reversed(chain))[:-1]:
        policy = policy.with_gitignore(directory)
    return policy


def _walk(start: Path, *, max_depth: int, limits: _Walk,
          policy: _IgnorePolicy | None = None):
    """从 ``start`` 起的确定性遍历：**不跟随链接**，撞上任何上限就收工。

    产出 ``(path, name, is_dir)``，顺序是「广度优先 + 同层按名称排序」：
    - 广度优先让「根目录里的同名文件」先于深处的命中出现，模型读起来更省；
    - 同层排序让同一棵树的两次查询逐字一致（不依赖 scandir 的返回顺序）。

    链接一个都不进（符号链接**与 Windows junction**）：junction 在 `islink()` 眼里
    不是链接，只查 islink 会整类漏掉，而普通用户用 `mklink /J` 就能把白名单外的目录
    挂进来。判据见 :func:`_entry_is_link_like`。
    """
    if policy is None:
        policy = _IgnorePolicy(enabled=False)
    queue: deque = deque([(start, 0, policy)])
    while queue:
        # K5：每个目录一次检查点——遍历一棵大目录树是这里最长的循环，
        # 用户按停之后不该再走完剩下的目录。
        tx.checkpoint('遍历目录时')
        directory, depth, directory_policy = queue.popleft()
        if limits.dirs >= FS_WALK_MAX_DIRS:
            limits.dir_capped = True
            return
        limits.dirs += 1
        # 进入目录时才读它的 `.gitignore`：子目录规则因此天然只在父规则之后追加。
        directory_policy = directory_policy.with_gitignore(directory)
        if directory_policy.truncated:
            limits.ignore_rules_truncated = True
        try:
            with os.scandir(directory) as iterator:
                entries = sorted(
                    iterator, key=lambda item: (item.name.casefold(), item.name))
        except OSError:
            limits.unreadable += 1
            continue
        subdirs = []
        for entry in entries:
            try:
                if _entry_is_link_like(entry):
                    limits.links += 1
                    continue
                if _is_device_name(Path(entry.name)):
                    continue
                info = entry.stat(follow_symlinks=False)
                is_dir = stat.S_ISDIR(info.st_mode)
                is_file = stat.S_ISREG(info.st_mode)
            except OSError:
                limits.unreadable += 1
                continue
            if not is_dir and not is_file:
                continue
            path = Path(entry.path)
            reason = directory_policy.ignored(path, entry.name, is_dir)
            if reason:
                limits.note_ignored(reason, is_dir)
                continue
            yield _Entry(path, entry.name, is_dir, 0 if is_dir else int(info.st_size))
            if is_dir:
                if depth < max_depth:
                    subdirs.append((path, depth + 1, directory_policy))
                else:
                    limits.depth_pruned += 1
        queue.extend(subdirs)


def _check_start(raw, roots, alias_roots=None) -> Path:
    """起始路径：先过白名单（不泄露存在性），再判存在与类型。"""
    target = resolve_in_roots(raw, roots, alias_roots=alias_roots)
    try:
        if not target.exists():
            raise ToolError('路径不存在', code='fs_not_found')
    except OSError as exc:
        raise ToolError(f'访问失败（{type(exc).__name__}）') from exc
    return target


# ---------------------------------------------------------------- fs_find

def _fs_find(args: dict, roots, alias_roots=None) -> ToolOutcome:
    payload = args if isinstance(args, dict) else {}
    status = (f'🔍 正在查找文件：{_status_target(payload.get("path"), roots)}',)
    start = _check_start(payload.get('path'), roots, alias_roots)
    pattern = _pattern_arg(payload, required=False)
    depth = _depth_arg(payload)
    ignore = _ignore_flag(payload)
    if not _is_dir(start):
        raise ToolError('这不是目录，请用 fs_read 读文件', code='fs_not_directory')

    labels = _resolved_roots(roots)
    header = _find_header(start, pattern, depth, labels)
    want = pattern.casefold()
    hits: list[str] = []
    truncated = False
    output_capped = False
    used = len(header)
    limits = _Walk()
    policy = _initial_ignore_policy(start, roots, ignore)
    for entry in _walk(start, max_depth=depth, limits=limits, policy=policy):
        if not fnmatch.fnmatchcase(entry.name.casefold(), want):
            continue
        label = _label_in(entry.path, labels) + ('/' if entry.is_dir else '')
        if len(hits) >= FS_DISCOVERY_MAX_HITS:
            truncated = True
            break
        if used + len(label) + 1 > FS_FIND_MAX_OUTPUT_CHARS:
            output_capped = True
            break
        hits.append(label)
        used += len(label) + 1

    lines = [header]
    if hits:
        lines.extend(hits)
    else:
        lines.append('（没有匹配的文件）')
    lines.extend(_prune_lines(limits, truncated, output_capped, FS_FIND_MAX_OUTPUT_CHARS,
                              depth_asked=depth))
    lines.append(f'（共 {len(hits)} 条命中'
                 + ('，已按上限截断' if truncated or output_capped else '') + '）')
    detail = f'找到 {len(hits)} 条' if hits else '没有匹配的文件'
    return ToolOutcome('\n'.join(lines), True, status, detail=detail)


def _find_header(start: Path, pattern: str, depth: int, labels) -> str:
    return f'在 {_label_in(start, labels)} 下查找（模式 {pattern} · 最多 {depth} 层）：'


def _prune_lines(limits: _Walk, truncated: bool, output_capped: bool, cap: int, *,
                 depth_asked: int) -> list[str]:
    """把遍历过程中的每一种剪枝翻成一行标记（没有发生的不写）。"""
    lines: list[str] = []
    if truncated:
        lines.append(PRUNE_HIT_CAP.format(cap=FS_DISCOVERY_MAX_HITS))
    if output_capped:
        lines.append(PRUNE_OUTPUT.format(cap=cap))
    if limits.dir_capped:
        lines.append(PRUNE_DIR_CAP.format(cap=FS_WALK_MAX_DIRS))
    if limits.depth_pruned:
        lines.append(PRUNE_DEPTH.format(count=limits.depth_pruned, depth=depth_asked))
    if limits.links:
        lines.append(PRUNE_LINK.format(count=limits.links))
    if limits.unreadable:
        lines.append(PRUNE_UNREADABLE.format(count=limits.unreadable))
    if limits.fixed_dirs or limits.fixed_files:
        lines.append(PRUNE_FIXED_IGNORE.format(
            count=limits.fixed_dirs + limits.fixed_files,
            dirs=limits.fixed_dirs, files=limits.fixed_files))
    if limits.gitignore_dirs or limits.gitignore_files:
        lines.append(PRUNE_GITIGNORE.format(
            count=limits.gitignore_dirs + limits.gitignore_files,
            dirs=limits.gitignore_dirs, files=limits.gitignore_files))
    if limits.ignore_rules_truncated:
        lines.append(PRUNE_IGNORE_RULES.format(cap=FS_IGNORE_MAX_RULES))
    return lines


# ---------------------------------------------------------------- fs_grep

def _fs_grep(args: dict, roots, alias_roots=None) -> ToolOutcome:
    payload = args if isinstance(args, dict) else {}
    status = (f'🔍 正在检索内容：{_status_target(payload.get("path"), roots)}',)
    start = _check_start(payload.get('path'), roots, alias_roots)
    pattern = _pattern_arg(payload)
    use_regex = _regex_flag(payload)
    matcher = _matcher(pattern, use_regex)
    # 参数先校验再判形态：单文件检索用不到 max_depth/ignore，但给它们一个非法值同样是
    # 参数错误，静默忽略会让模型以为自己限了层数或真的关掉了剪枝。
    requested_depth = _depth_arg(payload)
    ignore = _ignore_flag(payload)
    single_file = _is_dir(start) is False
    depth = 0 if single_file else requested_depth
    if single_file:
        try:
            if not start.is_file():
                raise ToolError('这不是普通文件，请用 fs_find 查找', code='fs_not_directory')
        except OSError as exc:
            raise ToolError(f'访问失败（{type(exc).__name__}）') from exc

    skips = {'binary': 0, 'size': 0, 'decode': 0}
    limits = _Walk()
    labels = _resolved_roots(roots)
    hits: list[str] = []
    truncated = False
    output_capped = False
    files_seen = 0
    files_hit = set()
    used = len(_grep_header(start, pattern, use_regex, depth, single_file, labels))
    if single_file:
        candidates = [_Entry(start, start.name, False, -1)]
    else:
        policy = _initial_ignore_policy(start, roots, ignore)
        candidates = _walk(start, max_depth=depth, limits=limits, policy=policy)
    for entry in candidates:
        if entry.is_dir:
            continue
        files_seen += 1
        # 多探一条：恰好 500 条且已到 EOF 不算截断，只有第 501 条真实存在才标记。
        found, skip = _scan_file(entry, matcher, labels,
                                 remaining=FS_DISCOVERY_MAX_HITS - len(hits) + 1)
        if skip:
            skips[skip] = skips.get(skip, 0) + 1
            continue
        if found:
            files_hit.add(entry.path)
        for line in found:
            if len(hits) >= FS_DISCOVERY_MAX_HITS:
                truncated = True
                break
            if used + len(line) + 1 > FS_GREP_MAX_OUTPUT_CHARS:
                output_capped = True
                break
            hits.append(line)
            used += len(line) + 1
        if output_capped or truncated:
            break

    lines = [_grep_header(start, pattern, use_regex, depth, single_file, labels)]
    if hits:
        lines.extend(hits)
        lines.append(f'（共 {len(hits)} 条命中，{len(files_hit)} 个文件）')
    else:
        lines.append('（没有匹配的内容）')
    lines.extend(_prune_lines(limits, truncated, output_capped, FS_GREP_MAX_OUTPUT_CHARS,
                              depth_asked=depth))
    lines.append(_skip_line(skips, files_seen))
    detail = f'{len(hits)} 条命中' if hits else '没有匹配的内容'
    return ToolOutcome('\n'.join(lines), True, status, detail=detail)


def _grep_header(start: Path, pattern: str, use_regex: bool, depth: int,
                 single_file: bool, labels) -> str:
    kind = '正则' if use_regex else '字面量'
    scope = '' if single_file else f' · 最多 {depth} 层'
    return f'在 {_label_in(start, labels)} 里检索（"{pattern}" · {kind}{scope}）：'


def _skip_line(skips: dict, files_seen: int) -> str:
    """跳过汇总：每一个被剪掉的文件都有归属，不用「看了 N 个」盖过去。"""
    parts: list[str] = [f'查看 {files_seen} 个文件']
    pruned: list[str] = []
    if skips.get('size'):
        pruned.append(PRUNE_SIZE.format(count=skips['size']))
    if skips.get('binary'):
        pruned.append(PRUNE_BINARY.format(count=skips['binary']))
    if skips.get('decode'):
        pruned.append(PRUNE_DECODE.format(count=skips['decode']))
    if pruned:
        parts.append('跳过：' + '、'.join(pruned))
    return '（' + '；'.join(parts) + '）'


def _matcher(pattern: str, use_regex: bool):
    """→ ``line -> bool``。正则模式先编译：编不过就是确定的原因码，不留到扫描里炸。"""
    if not use_regex:
        return lambda line: pattern in line
    try:
        compiled = re.compile(pattern)
    except re.error as exc:
        raise ToolError(f'正则表达式不成立（{exc.msg}）', code='fs_bad_regex') from None
    return lambda line: compiled.search(line) is not None


def _scan_file(entry: _Entry, matcher, labels, *, remaining: int) -> tuple[list[str], str]:
    """单个文件的命中行；``(命中, 跳过原因)``，两者只有一个非空。

    跳过原因是稳定短码（``binary`` / ``size`` / ``decode``），由调用方汇总成一行；
    这里不做「部分读取」——半个文件里的命中会被当成全文命中，那是假证据。
    ``entry.size`` 来自 scandir 缓存（``-1`` = 单文件入口，自己 stat 一次）。
    """
    size = entry.size
    if size < 0:
        try:
            size = entry.path.stat().st_size
        except OSError:
            return [], 'decode'
    if size > FS_GREP_MAX_FILE_BYTES:
        return [], 'size'
    try:
        with open(entry.path, 'rb') as handle:
            data = handle.read(FS_GREP_MAX_FILE_BYTES + 1)
    except OSError:
        return [], 'decode'
    if len(data) > FS_GREP_MAX_FILE_BYTES:
        return [], 'size'
    if b'\x00' in data:
        return [], 'binary'
    text = _decode_text(data)
    if text is None:
        return [], 'decode'
    label = _label_in(entry.path, labels)
    hits: list[str] = []
    for number, line in enumerate(text.splitlines(), start=1):
        if number % 512 == 1:
            # 单个大文件的正则/字面量扫描也可能跑很久：按块查一次取消/预算。
            tx.checkpoint('检索文件内容时')
        if not matcher(line):
            continue
        summary = line.strip()
        if len(summary) > FS_GREP_MAX_LINE_CHARS:
            summary = summary[:FS_GREP_MAX_LINE_CHARS] + '…'
        hits.append(f'{label}:{number}: {summary}')
        if len(hits) >= max(1, remaining):
            break
    return hits, ''


# ---------------------------------------------------------------- fs_read_many

def _paths_arg(payload: dict) -> list[str]:
    """路径列表：必须是 1..16 个非空字符串（越界明确拒绝，不静默截一半）。"""
    raw = payload.get('paths')
    if not isinstance(raw, list):
        raise ToolError('paths 必须是一个路径列表（1 到 16 个）', code='fs_bad_paths')
    if not raw:
        raise ToolError('paths 是空的：至少给一个路径', code='fs_bad_paths')
    if len(raw) > FS_READ_MANY_MAX_PATHS:
        raise ToolError(
            f'一次最多读 {FS_READ_MANY_MAX_PATHS} 个路径（这次给了 {len(raw)} 个）：'
            '先挑最要紧的几个，剩下的下一批再读', code='fs_bad_paths')
    paths: list[str] = []
    for index, item in enumerate(raw, start=1):
        if not isinstance(item, str) or not item.strip():
            raise ToolError(f'第 {index} 个路径不是非空字符串', code='fs_bad_paths')
        paths.append(item.strip())
    return paths


def _path_key(raw: str, roots) -> str:
    """去重键：先按白名单解析成真实路径；解析不了就用原文（失败块本身已说明原因）。"""
    try:
        return _norm(resolve_in_roots(raw, roots))
    except ToolError:
        return _norm(raw)


def _fs_read_many(args: dict, roots, alias_roots=None) -> ToolOutcome:
    payload = args if isinstance(args, dict) else {}
    paths = _paths_arg(payload)
    offset, limit = _paging_args(payload)
    actual_offset = 0 if offset is None else offset
    page_limit = FS_READ_MANY_PAGE_CHARS if limit is None else limit
    page_limit = min(page_limit, FS_READ_PAGE_MAX_CHARS)

    blocks: list[str] = []
    succeeded = failed = skipped = 0
    seen: dict[str, int] = {}
    used = 0
    total = len(paths)
    for index, raw in enumerate(paths, start=1):
        # K5：取消/超时之后**不再读下一个文件**。这里直接上抛：整批的结果就是
        # "停下了"，不把已经读过几份的正文当成一次成功（读到的内容由工作记录与下一次
        # 调用负责，别让一个半成品在这里冒充「批量读取成功」）。
        tx.checkpoint('批量读取下一个文件之前')
        key = _path_key(raw, roots)
        if key in seen:
            blocks.append(_block_header(index, total, '跳过', 'fs_duplicate_path')
                          + f'\n这个路径和第 {seen[key]} 个重复，没有重复读取')
            skipped += 1
            continue
        seen[key] = index
        body, code = _read_one(raw, roots, actual_offset, page_limit, alias_roots)
        block = _block_header(index, total, '失败' if code else '成功', code) + '\n' + body
        # 预算判断在读取之后：一个块多大只有读完才知道（不预先是猜）。代价是撞上预算
        # 的那一个文件多读了一次（有界：单文件仍受 200 KB / 单页 limit 约束），换来的是
        # 不用「估算块大小」这种迟早算错的逻辑。
        if used and used + len(block) + 1 > FS_READ_MANY_MAX_OUTPUT_CHARS:
            remaining = total - index + 1
            skipped += remaining
            blocks.append(
                _block_header(index, total, '跳过', 'fs_budget_exhausted')
                + f'\n总输出预算（{FS_READ_MANY_MAX_OUTPUT_CHARS} 字）已用尽：'
                f'这一批还有 {remaining} 个路径的内容没有返回；'
                f'要读剩下的请从这里重新发起（从第 {index} 个路径开始），'
                '或者先把这一批拆小')
            break
        blocks.append(block)
        used += len(block) + 1
        if code:
            failed += 1
        else:
            succeeded += 1

    header = _many_header(total, succeeded, failed, skipped, actual_offset, page_limit)
    text = '\n'.join([header, *blocks])
    if failed and succeeded:
        return ToolOutcome(text, False, code='fs_read_many_partial',
                           detail=f'读取 {succeeded} 个 · 失败 {failed} 个')
    if failed:
        return ToolOutcome(text, False, code='fs_read_many_failed',
                           detail=f'都没读成（{failed} 个失败）')
    detail = (f'读取 {succeeded} 个文件' if not skipped
              else f'读取 {succeeded} 个 · 跳过 {skipped} 个')
    return ToolOutcome(text, True, code='', detail=detail)


def _many_header(total: int, succeeded: int, failed: int, skipped: int,
                 offset: int, limit: int) -> str:
    return (f'批量读取（共 {total} 个路径：成功 {succeeded} · 失败 {failed} · 跳过 {skipped}；'
            f'offset={offset} · limit={limit}）：')


def _block_header(index: int, total: int, state: str, code: str = '') -> str:
    tail = f'（{code}）' if code else ''
    return f'--- {index}/{total} {state}{tail} ---'


def _read_one(raw: str, roots, offset: int, limit: int,
              alias_roots=None) -> tuple[str, str]:
    """读一个文件：**直接调既有 `fs_read` 的正文路径**，只把绝对路径换成根标签。

    返回 ``(已脱去绝对路径的正文, 原因码)``；成功时原因码为空串。没有第二套读取
    逻辑，所以 200 KB 上限、二进制/编码判定、.docx 提取与 next_offset 语义都只有
    一处实现——两处实现迟早会分叉成「fs_read 说 A、批量说 B」。
    """
    try:
        target = resolve_in_roots(raw, roots, alias_roots=alias_roots)
        outcome = _fs_read({'path': str(target), 'offset': offset, 'limit': limit}, roots)
    except ToolError as exc:
        return str(exc), str(exc.code or 'fs_read_failed')
    except tx.ExecutionStop:
        raise  # 取消/超时不是"这个文件读失败"：整批停下，别伪装成一项的失败
    except Exception as exc:  # noqa: BLE001 - 单个文件的异常不许毁掉整批
        log.warning('批量读取的单个文件失败：%s', type(exc).__name__)
        return f'读取失败（{type(exc).__name__}）', 'tool_exception'
    body = outcome.text
    label = _label(target, roots)
    # 只改工具生成的路径头；正文（包括文件自己写下的绝对路径）必须原样保留，
    # 否则 total/next_offset 会按被替换前的字符位置计算，正文也被静默改写。
    for prefix in (
        f'文件 {target} 的内容：',
        f'Word 文件 {target} 的正文',
    ):
        if body.startswith(prefix):
            return body.replace(str(target), label, 1), ''
    return body, ''


# ---------------------------------------------------------------- 工具面

def _depth_schema(default_note: str) -> dict:
    return {
        'type': 'integer',
        'description': (f'可选，最多往下几层（0 = 只看起始目录这一层，'
                        f'上限 {FS_WALK_MAX_DEPTH}）；{default_note}'),
    }


def discovery_tools(roots, *, alias_roots=None) -> list:
    """→ `fs_find` / `fs_grep` / `fs_read_many` 三个只读工具（沿用同一份只读根）。

    ``alias_roots``（K4D-FIX）：单段短名只在这些根里匹配（见
    `agent_tools.resolve_in_roots`）；``None`` = 旧行为。
    """
    roots = tuple(roots)
    roots_text = '、'.join(str(root) for root in roots)
    common = ('路径规则同 fs_read：' + roots_text +
              '。绝对路径，或相对某个根目录的路径；白名单之外一律拒绝。')

    def find(args: dict) -> ToolOutcome:
        return _fs_find(args, roots, alias_roots)

    def grep(args: dict) -> ToolOutcome:
        return _fs_grep(args, roots, alias_roots)

    def read_many(args: dict) -> ToolOutcome:
        return _fs_read_many(args, roots, alias_roots)

    return [
        ToolSpec(
            'fs_find',
            '按文件名在目录里递归查找（只读）。' + common +
            f' pattern 是通配符（* 和 ?，例如 *.py、报告*.docx），不区分大小写；'
            f'max_depth 是往下几层（默认 {FS_WALK_DEFAULT_DEPTH}，上限 {FS_WALK_MAX_DEPTH}，'
            f'0 = 只看起始目录）。结果是按层序（浅的在前）的 <根目录>/相对路径清单，'
            f'最多 {FS_DISCOVERY_MAX_HITS} 条，超了会明确标「已截断」。'
            '不跟随符号链接/联接点；找不到时如实说没有匹配。'
            '不知道文件在哪、或要按名字挑文件（「项目里所有 .py」「下载里那个报告」）时用它，'
            '不要靠 fs_list 一层层试。',
            {'type': 'object', 'properties': {
                'path': {'type': 'string', 'description': '从哪个目录开始找（会用它的绝对或相对路径）'},
                'pattern': {'type': 'string',
                            'description': '文件名通配符，如 *.py / 报告*.docx；省略=所有名字'},
                'max_depth': _depth_schema(f'默认 {FS_WALK_DEFAULT_DEPTH}'),
                'ignore': {'type': 'boolean',
                           'description': '可选，默认 true：遍历时尊重 .gitignore 与固定忽略集；false 关闭'},
            },
             'required': ['path']},
            find,
            cancel=tx.CANCEL_COOPERATIVE, timeout_s=FS_DISCOVERY_TIMEOUT_S,
            idempotent=True,
            read_only=True, concurrent_safe=True, result_budget=RESULT_BUDGET_FS_FIND,
        ),
        ToolSpec(
            'fs_grep',
            '在文件内容里检索（只读，递归）。' + common +
            ' 默认按**字面量**匹配（pattern 里的 . * ( ) 都当普通字符）；regex=true 时才按'
            '正则（编不过会明确报错）。命中按「<根目录>/相对路径:行号: 摘要」逐行给出，'
            f'单行摘要最多 {FS_GREP_MAX_LINE_CHARS} 字，命中最多 {FS_DISCOVERY_MAX_HITS} 条。'
            f'跳过的东西会如实计数：二进制文件、编码不支持的文件、超过 '
            f'{FS_GREP_MAX_FILE_BYTES // 1024} KB 的文件、超过深度的目录。'
            '找「哪个文件里有这段代码/这个说法」时用它，比逐个 fs_read 快得多；'
            'path 也可以直接是**一个文件**。',
            {'type': 'object', 'properties': {
                'path': {'type': 'string', 'description': '要检索的目录或单个文件'},
                'pattern': {'type': 'string', 'description': '要找的内容（默认按字面量）'},
                'regex': {'type': 'boolean',
                          'description': '可选，true = pattern 按正则解释；默认 false（字面量）'},
                'max_depth': _depth_schema(f'默认 {FS_WALK_DEFAULT_DEPTH}'),
                'ignore': {'type': 'boolean',
                           'description': '可选，默认 true：遍历时尊重 .gitignore 与固定忽略集；false 关闭'},
            },
             'required': ['path', 'pattern']},
            grep,
            cancel=tx.CANCEL_COOPERATIVE, timeout_s=FS_DISCOVERY_TIMEOUT_S,
            idempotent=True,
            read_only=True, concurrent_safe=True, result_budget=RESULT_BUDGET_FS_GREP,
        ),
        ToolSpec(
            'fs_read_many',
            f'一次读取多个文件（只读，最多 {FS_READ_MANY_MAX_PATHS} 个路径），用来一次看清'
            '几个相关文件，省掉多轮往返。' + common +
            f' 每个文件单独报成功/失败/跳过（第几个、什么原因），**部分失败不会报成全部成功**；'
            f'offset/limit 与 fs_read 同义（按字符），每个文件的正文后都带自己的 '
            'next_offset/has_more，可以只对某个文件接着读下一页。'
            f'单页默认 {FS_READ_MANY_PAGE_CHARS} 字，总输出最多 '
            f'{FS_READ_MANY_MAX_OUTPUT_CHARS} 字：预算用尽时会明说从第几个路径继续。',
            {'type': 'object', 'properties': {
                'paths': {'type': 'array',
                          'items': {'type': 'string'},
                          'description': f'要读的路径列表（1–{FS_READ_MANY_MAX_PATHS} 个）'},
                'offset': {'type': 'integer',
                           'description': '可选，按字符计的起始位置（对每个文件都一样，从 0 开始）'},
                'limit': {'type': 'integer',
                          'description': (f'可选，每个文件本页最多字符数（1–{FS_READ_PAGE_MAX_CHARS}）；'
                                          f'省略={FS_READ_MANY_PAGE_CHARS}')},
            },
             'required': ['paths']},
            read_many,
            cancel=tx.CANCEL_COOPERATIVE, timeout_s=FS_DISCOVERY_TIMEOUT_S,
            idempotent=True,
            read_only=True, concurrent_safe=True,
            result_budget=RESULT_BUDGET_FS_READ_MANY,
        ),
    ]


def _is_dir(path) -> bool:
    try:
        return Path(path).is_dir()
    except OSError:
        return False


__all__ = [
    'FS_DISCOVERY_MAX_HITS',
    'FS_FIND_MAX_OUTPUT_CHARS',
    'FS_GREP_MAX_FILE_BYTES',
    'FS_GREP_MAX_LINE_CHARS',
    'FS_GREP_MAX_OUTPUT_CHARS',
    'FS_GREP_MAX_PATTERN_CHARS',
    'FS_READ_MANY_MAX_OUTPUT_CHARS',
    'FS_READ_MANY_MAX_PATHS',
    'FS_READ_MANY_PAGE_CHARS',
    'FS_WALK_DEFAULT_DEPTH',
    'FS_WALK_MAX_DEPTH',
    'FS_WALK_MAX_DIRS',
    'discovery_tools',
]
