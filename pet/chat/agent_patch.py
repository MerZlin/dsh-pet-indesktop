# -*- coding: utf-8 -*-
"""D11：`fs_patch` —— 把一份统一 diff（unified diff）应用到工作区里的文件上。

为什么要有它（取证：`HARNESS-GAP-2026-10-31.md` §P2-5「只在『改 3 处以上』时才划算」）：
`fs_edit` 一次只能改**一个位置**，模型改 5 处就要 5 次往返、5 次读盘回显；而它手上本来
就有一份「改前 / 改后」的差量。本模块把这个差量一次用掉。

六条边界（读代码前先看）：

1. **要么全成，要么全不改**：整份补丁先做**全部**前置校验（上限 → 解析 → 围栏 →
   每个 hunk 的上下文 → 编码/体积），任何一条不成立就整份拒绝，一个字节都不写；
   写入阶段任一文件失败，已写的文件按各自的 `.feiyu-backup` 副本退回去（回滚本身也
   如实报告成功/失败，不假装）。
2. **上下文必须与磁盘一致**：每个 hunk 按 diff 声明的行号就位，逐行比对；任何一行
   不符就报「第几个文件 / 第几个 hunk / hunk 内哪一行 / 文件里哪一行 / 期望什么 /
   磁盘是什么」。不做模糊定位（fuzz）：那会把"改错地方"变成"改成功了"。
3. **围栏沿用既有实现，不新造**：写侧走 `agent_write.resolve_workspace_path`（realpath
   + 工作区内 + 设备名/保留名 + 备份区），读侧再过一道 `agent_tools.resolve_in_roots`。
   `..` 穿越、工作区外绝对路径、`.feiyu-backup` 里的东西一律拒绝。
4. **有界**：patch 文本 `PATCH_MAX_CHARS`、hunk 数 `PATCH_MAX_HUNKS`、文件数
   `PATCH_MAX_FILES`、正文行数 `PATCH_MAX_LINES`，外加单文件结果 `WRITE_MAX_BYTES`
   与既有 256 KB 同口径。超限给一句能照做的原因（含具体上限数字）。
5. **只改已存在的文件**：新建用 `fs_write`、删除用 `fs_delete`、改名用 `fs_move`；
   Word/表格/幻灯片/PDF 用 `fs_edit` / `fs_office_edit`。补丁里出现 `/dev/null`、
   `new file mode`、`rename from`、`Binary files` 一律明确拒绝（不静默忽略）。
6. **不扩装配面**：`patch_tools` 只被 `agent_tools.agent_registry` 调用，**不进**
   `agent_write.write_tools`——调度器直接调 `write_tools`，定时任务因此不会静默多出
   一个可以一次改多个文件的写入口（与目录/Office/PDF 那几族同一个口径）。

与原文件形态的关系：读写走 `agent_write._read_text_file` / `_encode_for`，所以编码
（UTF-8 / UTF-16 / GB18030）、BOM、换行方式（LF / CRLF）与原文件保持一致；补丁正文里
的 `\\ No newline at end of file` 按统一 diff 的语义处理，不会凭空补一个换行。
"""

from __future__ import annotations

import codecs
import re
from dataclasses import dataclass
from pathlib import Path

from . import tool_execution as tx
from .agent_tools import (
    FS_WRITE_TIMEOUT_S,
    ToolError,
    ToolOutcome,
    ToolSpec,
    resolve_in_roots,
)
from .agent_write import (
    WRITE_MAX_BYTES,
    authorize_write_tools,
    _encode_for,
    _norm,
    _read_text_file,
    _restore_backup,
    _source_token,
    _workspace_root,
    _write_file,
    _write_locks,
    resolve_workspace_path,
)

# ---------------------------------------------------------------- 上限（硬上限）

#: patch 文本的字符上限。一个 3 文件 9 hunk 的真实补丁约 1 KB，这里留两个数量级。
PATCH_MAX_CHARS = 200_000
#: 一次最多改多少个文件（与 `fs_batch` 的 16 项同一口径）。
PATCH_MAX_FILES = 16
#: 整份补丁最多多少个 hunk（= 改动处）。
PATCH_MAX_HUNKS = 64
#: 整份补丁的正文行数上限（含上下文行）：防"字符没超但几十万行单字符行"。
PATCH_MAX_LINES = 4_000
#: 墙钟上限沿用写族（一次同步原子动作，只能执行前检查，不能中途停）。
PATCH_TIMEOUT_S = FS_WRITE_TIMEOUT_S

# ---------------------------------------------------------------- 原因码

#: 没给补丁 / 补丁是空白。与 `fs_edit` 的 `fs_empty_old_text` 同一个口径：明说"缺什么"。
PATCH_EMPTY = 'patch_empty'
#: 超过任一硬上限（文案里带上具体上限数字）。
PATCH_TOO_LARGE = 'patch_too_large'
#: 形状不是统一 diff（缺头、坏 hunk 头、行数与声明不符……）；文案带补丁里的行号。
PATCH_FORMAT = 'patch_format'
#: 形状合法但超出本工具的能力面（新建/删除/改名/二进制/Office/Word）。
PATCH_UNSUPPORTED = 'patch_unsupported'
#: 上下文与磁盘不符（整份拒绝的那一种）。
PATCH_CONTEXT_MISMATCH = 'patch_context_mismatch'
#: 同一个文件在一次补丁里出现两段。
PATCH_DUPLICATE_FILE = 'patch_duplicate_file'

# ---------------------------------------------------------------- 解析

#: hunk 头：`@@ -旧起,旧数 +新起,新数 @@`（省略"数"= 1）。
_HUNK_RE = re.compile(r'^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@')
#: 无尾换行标记（统一 diff 的标准写法）。
_NO_NEWLINE = '\\ No newline at end of file'
#: 这些 git 头对"改哪个文件、改成什么"没有增量：跳过。
_SKIP_PREFIXES = ('diff --git ', 'index ', 'old mode ', 'new mode ',
                  'similarity index ', 'dissimilarity index ')
#: 这些头说明是"新建/删除/改名/复制/二进制"：语义在本工具能力面之外，明确拒绝。
_UNSUPPORTED_PREFIXES = ('new file mode', 'deleted file mode', 'rename from',
                         'rename to', 'copy from', 'copy to', 'Binary files',
                         'GIT binary patch')
#: 统一 diff 的三种正文前缀。
_BODY_TAGS = (' ', '-', '+')


@dataclass(frozen=True)
class HunkLine:
    """hunk 里的一行：`tag` 是 `' '` / `'-'` / `'+'`，`text` 已去掉行尾换行。"""

    tag: str
    text: str
    no_newline: bool = False


@dataclass(frozen=True)
class Hunk:
    old_start: int
    old_len: int
    new_start: int
    new_len: int
    lines: tuple
    #: hunk 头在**补丁文本**里的行号（1 起），只用于报错定位。
    line_no: int

    @property
    def old_lines(self) -> tuple:
        return tuple(line for line in self.lines if line.tag != '+')

    @property
    def new_lines(self) -> tuple:
        return tuple(line for line in self.lines if line.tag != '-')

    @property
    def added(self) -> int:
        return sum(1 for line in self.lines if line.tag == '+')

    @property
    def removed(self) -> int:
        return sum(1 for line in self.lines if line.tag == '-')


@dataclass(frozen=True)
class FilePatch:
    """补丁里的一个文件段。"""

    path_text: str
    hunks: tuple
    #: 这是补丁里的第几个文件（1 起）；报错文案要用。
    section: int


@dataclass(frozen=True)
class FilePlan:
    """一个文件"校验通过、可以写"的全部事实（写入阶段只读它，不再碰磁盘解析）。"""

    path: Path
    label: str
    hunks: int
    added: int
    removed: int
    text_after: str
    data: bytes
    meta: object
    token: object


# ---------------------------------------------------------------- 小工具

def _clip(text: str, limit: int = 120) -> str:
    text = str(text)
    return text if len(text) <= limit else text[:limit] + '…'


def _too_large(message: str) -> ToolError:
    return ToolError(f'{message}。请把补丁拆小（本工具一次只做一份补丁），'
                     '或者改用 fs_edit 逐处改。', code=PATCH_TOO_LARGE)


def _format_error(line_no: int, message: str) -> ToolError:
    where = f'补丁第 {line_no} 行' if line_no else '补丁'
    return ToolError(f'{where}：{message}', code=PATCH_FORMAT)


def _split_lines(text: str) -> list:
    """按 `\\n` 切行并去掉每行尾部的 `\\r`（补丁自身的换行方式不该影响比对）。"""
    return [line[:-1] if line.endswith('\r') else line for line in text.split('\n')]


def _header_path(raw: str, marker: str, line_no: int) -> str:
    """从 `--- `/`+++ ` 头里取路径：去时间戳、解 git 的引号转义、拒 `/dev/null`。"""
    text = raw[len(marker):].strip()
    # `diff -u` 会在路径后面接一个制表符分隔的时间戳
    text = text.split('\t', 1)[0].strip()
    if not text:
        raise _format_error(line_no, f'{marker.strip()} 头里没有路径')
    if text.startswith('"') and text.endswith('"') and len(text) >= 2:
        title = text[1:-1]
        try:
            raw_bytes = title.encode('latin-1', 'backslashreplace')
            decoded, _consumed = codecs.escape_decode(raw_bytes)
            text = decoded.decode('utf-8')
        except (UnicodeError, ValueError) as exc:
            raise ToolError(
                f'补丁第 {line_no} 行的路径是 git 的引号转义写法，这里解不出来'
                f'（{type(exc).__name__}）：请改用纯路径的 diff，或者用 fs_edit 定点改',
                code=PATCH_UNSUPPORTED) from exc
    if text == '/dev/null':
        raise ToolError(
            '这份补丁要新建或删除文件（路径是 /dev/null），本工具只改**已存在**的文件：'
            '新建用 fs_write、删除用 fs_delete', code=PATCH_UNSUPPORTED)
    # git 式的 a/ b/ 配对前缀去掉（两侧都有且去掉后相同才去，见模块注释）
    return text


def _patch_path(old_path: str, new_path: str) -> str:
    """a/ b/ 配对前缀 → 真路径；不是那种形状就原样用 `+++` 那一侧。"""
    if (old_path.startswith('a/') and new_path.startswith('b/')
            and old_path[2:] == new_path[2:]):
        return new_path[2:]
    return new_path


def _parse_hunk_body(lines: list, index: int, hunk: Hunk) -> tuple:
    """从 `index` 起读 hunk 正文，**读到声明的行数用完为止**。

    为什么以计数而不是"读到下一个 `@@`"为界：补丁文本几乎总以换行结尾（`split('\\n')`
    的末尾会多出一个空元素），而空行在正文里是合法的"空上下文行"——按结构切分会把那个
    空元素吸进正文，于是每一份正常补丁都变成"行数与声明不符"。计数则把正文的边界与
    作者声明的行数对上，多出来的正文行由调用方报"比声明的多"。
    """
    body: list = []
    last_index: int | None = None
    old_left, new_left = hunk.old_len, hunk.new_len
    while index < len(lines) and (old_left > 0 or new_left > 0):
        line = lines[index]
        if line.startswith('@@') or line.startswith('--- '):
            break
        if line.startswith(_SKIP_PREFIXES) or line.startswith(_UNSUPPORTED_PREFIXES):
            break
        if line == _NO_NEWLINE:
            if last_index is None:
                raise _format_error(index + 1,
                                    '「\\ No newline at end of file」前面没有正文行')
            body[last_index] = HunkLine(body[last_index].tag, body[last_index].text,
                                        no_newline=True)
            index += 1
            continue
        if line == '':
            # 空行只可能是"被去掉行尾空格的空上下文行"：统一 diff 里它写作一个空格。
            tag, text = ' ', ''
        elif line[0] in _BODY_TAGS:
            tag, text = line[0], line[1:]
        else:
            raise _format_error(
                index + 1,
                f'hunk 正文的行必须以空格/-/+ 开头，这一行是 {_clip(line)!r}')
        if tag != '+':
            old_left -= 1
        if tag != '-':
            new_left -= 1
        if old_left < 0 or new_left < 0:
            raise _format_error(
                index + 1,
                f'正文比 hunk 头声明的多（声明改 {hunk.old_len} 行 / 加 {hunk.new_len} 行），'
                f'多出来的这一行是 {_clip(line)!r}')
        body.append(HunkLine(tag, text))
        last_index = len(body) - 1
        index += 1
    # 行数用完之后可能还跟着"无尾换行"标记（它属于**最后那一行**，通常在计数满了之后）
    while index < len(lines) and lines[index] == _NO_NEWLINE:
        if last_index is None:
            raise _format_error(index + 1,
                                '「\\ No newline at end of file」前面没有正文行')
        body[last_index] = HunkLine(body[last_index].tag, body[last_index].text,
                                    no_newline=True)
        index += 1
    return tuple(body), index


def _check_hunk_shape(hunk: Hunk, line_no: int) -> None:
    """hunk 声明的行数必须与正文严格相等（截断的粘贴因此是"格式坏"而不是"对不上"）。"""
    old_count = len(hunk.old_lines)
    new_count = len(hunk.new_lines)
    if old_count != hunk.old_len or new_count != hunk.new_len:
        raise _format_error(
            line_no,
            f'hunk 头声明改 {hunk.old_len} 行 / 加 {hunk.new_len} 行，'
            f'正文实际是 {old_count} / {new_count} 行（补丁可能被截断了）')
    for line in hunk.lines:
        if not line.no_newline:
            continue
        side = hunk.old_lines if line.tag != '+' else hunk.new_lines
        if not side or side[-1] is not line:
            raise _format_error(
                line_no,
                '「\\ No newline at end of file」只能跟在它那一侧的最后一行后面')


def parse_patch(text: str) -> tuple:
    """把统一 diff 文本解析成 `(FilePatch, ...)`；形状不对抛 `PATCH_FORMAT`。"""
    if not isinstance(text, str):
        raise ToolError('patch 必须是文本', code='fs_invalid_argument')
    if not text.strip():
        raise ToolError('没有给出补丁：patch 是一份统一 diff 的正文（--- / +++ / @@ 那三段）',
                        code=PATCH_EMPTY)
    if len(text) > PATCH_MAX_CHARS:
        raise _too_large(f'补丁有 {len(text)} 个字符，超过一次 {PATCH_MAX_CHARS} 字符的上限')

    lines = _split_lines(text)
    files: list = []
    total_hunks = 0
    total_body = 0
    index = 0
    while index < len(lines):
        line = lines[index]
        if not line.strip():
            index += 1
            continue
        if line.startswith(_UNSUPPORTED_PREFIXES):
            raise ToolError(
                f'补丁第 {index + 1} 行说明这是新建/删除/改名/复制/二进制改动'
                f'（{_clip(line.split()[0])}），本工具只改**已存在文本文件的内容**：'
                '新建用 fs_write、删除用 fs_delete、改名用 fs_move、'
                '表格/幻灯片/Word/PDF 用 fs_office_edit', code=PATCH_UNSUPPORTED)
        if line.startswith(_SKIP_PREFIXES):
            index += 1
            continue
        if not line.startswith('--- '):
            raise _format_error(
                index + 1,
                f'这里应该是文件头 `--- <路径>`，实际是 {_clip(line)!r}'
                '（一份统一 diff 从 `---` / `+++` / `@@` 三段开始）')
        old_raw = line
        if index + 1 >= len(lines) or not lines[index + 1].startswith('+++ '):
            raise _format_error(index + 2, '`---` 头的下一行必须是 `+++ <路径>`')
        new_raw = lines[index + 1]
        old_path = _header_path(old_raw, '--- ', index + 1)
        new_path = _header_path(new_raw, '+++ ', index + 2)
        path_text = _patch_path(old_path, new_path)
        index += 2
        hunks: list = []
        while index < len(lines):
            current = lines[index]
            if current.startswith('--- '):
                break
            if not current.strip():
                # 文件段之间的空行：跳过后继续找 hunk 或下一个文件头
                index += 1
                continue
            if not current.startswith('@@'):
                if current.startswith(_UNSUPPORTED_PREFIXES) or current.startswith(_SKIP_PREFIXES):
                    break
                if current[:1] in _BODY_TAGS or current == _NO_NEWLINE:
                    raise _format_error(
                        index + 1,
                        f'这一行多出来了：上一个 hunk 头声明的行数已经用完了，'
                        f'可正文还在继续（{_clip(current)!r}）')
                raise _format_error(
                    index + 1,
                    f'这里应该是 hunk 头 `@@ -旧起,旧数 +新起,新数 @@`，'
                    f'实际是 {_clip(current)!r}')
            match = _HUNK_RE.match(current)
            if match is None:
                raise _format_error(
                    index + 1,
                    f'hunk 头写坏了（要 `@@ -旧起,旧数 +新起,新数 @@`）：{_clip(current)!r}')
            old_start = int(match.group(1))
            old_len = int(match.group(2)) if match.group(2) is not None else 1
            new_start = int(match.group(3))
            new_len = int(match.group(4)) if match.group(4) is not None else 1
            hunk_line_no = index + 1
            declared = Hunk(old_start, old_len, new_start, new_len, (), hunk_line_no)
            body, index = _parse_hunk_body(lines, index + 1, declared)
            hunk = Hunk(old_start, old_len, new_start, new_len, body, hunk_line_no)
            _check_hunk_shape(hunk, hunk_line_no)
            total_body += len(body)
            total_hunks += 1
            if total_hunks > PATCH_MAX_HUNKS:
                raise _too_large(
                    f'补丁有 {total_hunks} 处改动（hunk），超过一次 {PATCH_MAX_HUNKS} 处的上限')
            if total_body > PATCH_MAX_LINES:
                raise _too_large(
                    f'补丁正文有 {total_body} 行，超过一次 {PATCH_MAX_LINES} 行的上限')
            hunks.append(hunk)
        if not hunks:
            raise _format_error(index, f'{_clip(path_text)!r} 这一段没有 hunk（没有任何改动）')
        files.append(FilePatch(path_text, tuple(hunks), len(files) + 1))
        if len(files) > PATCH_MAX_FILES:
            raise _too_large(
                f'补丁涉及 {len(files)} 个文件，超过一次 {PATCH_MAX_FILES} 个文件的上限')
    if not files:
        raise ToolError('补丁里没有任何文件段（没有 `---` / `+++` / `@@`）', code=PATCH_FORMAT)
    return tuple(files)


# ---------------------------------------------------------------- 围栏

def _resolve_target(raw_path: str, workspace: Path, read_roots: tuple) -> Path:
    """写根围栏 + 读根围栏：两道都走**既有**实现，这里不新造路径检查。

    写侧 `resolve_workspace_path` 是 `fs_write` / `fs_edit` / `fs_pdf_create` 用的
    同一道门（realpath + 工作区内 + 设备名/保留名 + `.feiyu-backup` 拒写）；读侧再过
    一遍 `resolve_in_roots`（`fs_read` 那道白名单门）。装配点已经把写工作区追加进
    可读根，所以同一个已解析路径在两道门下都成立——任一道不认就整份拒绝。
    """
    target = resolve_workspace_path(raw_path, workspace)
    resolve_in_roots(str(target), read_roots)
    return target


def _label(path: Path, workspace: Path) -> str:
    try:
        return path.relative_to(workspace).as_posix()
    except ValueError:
        return path.name


# ---------------------------------------------------------------- 应用（内存）

def _split_file_text(text: str) -> tuple:
    """文件正文 → `([[内容, 行尾], ...], 默认行尾)`；内容不含行尾字符。

    逐行保留**各自**的行尾（CRLF / LF 甚至空串=末行无换行），回到写回时一行都不改；
    只有被 hunk 替换掉的行用默认行尾（CRLF 文件就还是 CRLF）。
    """
    chunks = text.split('\n')
    tail_newline = bool(chunks) and chunks[-1] == ''
    if tail_newline:
        chunks = chunks[:-1]
    rows: list = []
    for chunk in chunks:
        if chunk.endswith('\r'):
            rows.append([chunk[:-1], '\r\n'])
        else:
            rows.append([chunk, '\n'])
    if not tail_newline:
        if rows:
            rows[-1][1] = ''
        # 空文件：rows 为空，行尾无从谈起
    default_term = '\r\n' if any(row[1] == '\r\n' for row in rows) else '\n'
    return rows, default_term


def _join_file_text(rows: list) -> str:
    return ''.join(content + term for content, term in rows)


def _mismatch(file_section: int, file_label: str, hunk_index: int, hunk: Hunk,
              offset_in_hunk: int, file_line: int, expected: str, actual: str,
              files: tuple) -> ToolError:
    listing = '、'.join(item.path_text for item in files)
    return ToolError(
        f'第 {file_section} 个文件（{file_label}）的第 {hunk_index} 个 hunk 对不上：'
        f'hunk 内第 {offset_in_hunk} 行（文件第 {file_line} 行）\n'
        f'  补丁里的上下文：{_clip(expected)!r}\n'
        f'  磁盘上是：      {_clip(actual)!r}\n'
        f'这份补丁涉及 {len(files)} 个文件：{_clip(listing, 200)}\n'
        '一个字节都没写。请用 fs_read 重新读一遍这个文件（内容可能已经被别人改过），'
        '再按现在的内容重新生成补丁。',
        code=PATCH_CONTEXT_MISMATCH)


def _apply_hunks(rows: list, default_term: str, fp: FilePatch, label: str,
                 files: tuple) -> list:
    """把 `fp` 的 hunk 依次套到 `rows` 上；对不上抛 `PATCH_CONTEXT_MISMATCH`。

    `delta` 是"已应用的 hunk 让行数变了多少"：后续 hunk 的行号是按**原文件**写的，
    所以每处的落点要带上前面累计的位移（这与统一 diff 的标准套用方式一致）。
    """
    delta = 0
    for hunk_index, hunk in enumerate(fp.hunks, 1):
        old_lines = hunk.old_lines
        # 纯插入（old_len == 0）时统一 diff 的行号是"插在第几行之后"，0 = 最前面
        base = hunk.old_start if not hunk.old_len else hunk.old_start - 1
        position = base + delta
        if position < 0 or position + len(old_lines) > len(rows):
            raise ToolError(
                f'第 {fp.section} 个文件（{label}）的第 {hunk_index} 个 hunk 指到文件外面了：'
                f'补丁说从第 {hunk.old_start} 行开始，可文件只有 {len(rows)} 行。\n'
                '一个字节都没写。',
                code=PATCH_CONTEXT_MISMATCH)
        for offset, line in enumerate(old_lines):
            actual, _term = rows[position + offset]
            if actual != line.text:
                raise _mismatch(fp.section, label, hunk_index, hunk, offset + 1,
                                position + offset + 1, line.text, actual, files)
        # 这一侧的末尾正好是文件末尾时，`\ No newline` 标记才有事实含义：核对一次
        reaches_end = bool(old_lines) and position + len(old_lines) == len(rows)
        if reaches_end:
            on_disk_has_newline = rows[-1][1] != ''
            declared_has_newline = not old_lines[-1].no_newline
            if bool(on_disk_has_newline) != bool(declared_has_newline):
                raise _mismatch(fp.section, label, hunk_index, hunk, len(old_lines),
                                len(rows), '（文件末尾的换行）',
                                '有换行' if on_disk_has_newline else '没有换行', files)
        replacement = [[line.text, default_term] for line in hunk.new_lines]
        if not old_lines and replacement and position == len(rows) and rows[-1][1] == '':
            # 往"末行没有换行"的文件尾巴追加：先给原来那一行补上换行，否则新行会和它
            # 粘成一行。真实的 `diff -u` 不会产生这个形状（它会连末行一起重写），
            # 手写的补丁会——这里的取法是唯一说得通的那一个。
            rows[-1][1] = default_term
        if replacement and (reaches_end or position + len(old_lines) == len(rows)):
            # 新内容的末行落到文件末尾：它的行尾由 `\ No newline` 标记决定
            replacement[-1][1] = '' if hunk.new_lines[-1].no_newline else default_term
        rows[position:position + len(old_lines)] = replacement
        delta += len(hunk.new_lines) - len(old_lines)
    return rows


# ---------------------------------------------------------------- 校验 + 计划

def _refuse_non_text(target: Path) -> None:
    """Word / 表格 / 幻灯片 / PDF 的字节不是"一段文本"：在这里明确拒绝。"""
    from . import docx_edit
    from . import ooxml_edit as ox
    from . import pdf_document as pdf

    if docx_edit.is_docx_path(target):
        raise ToolError(
            f'{target.name} 是 Word 文档：补丁改的是纯文本的行，改不了 .docx 的内部结构。'
            'Word 请用 fs_edit（只改正文文字，样式/图片/表格结构原样保留）',
            code=PATCH_UNSUPPORTED)
    if pdf.is_pdf_path(target) or ox.suffix_kind(target) in ('xlsx', 'pptx'):
        raise ToolError(
            f'{target.name} 不是纯文本：表格用 fs_office_edit（按单元格/幻灯片定点改）、'
            'PDF 不能原地编辑（改内容请编辑源文件再重新导出）',
            code=PATCH_UNSUPPORTED)


def plan_patch(patch_text: str, workspace, read_roots=()) -> tuple:
    """整份补丁 → `(FilePlan, ...)`；任何一条校验不成立都抛 `ToolError`（整份拒绝）。"""
    workspace = _workspace_root(workspace)
    read_roots = tuple(read_roots or ()) or (workspace,)
    files = parse_patch(patch_text)

    # 围栏先过一遍全部文件：路径穿越要在"读盘之前"就被拒
    targets: list = []
    seen: dict = {}
    for fp in files:
        try:
            target = _resolve_target(fp.path_text, workspace, read_roots)
        except ToolError as exc:
            raise ToolError(
                f'第 {fp.section} 个文件（{_clip(fp.path_text, 80)}）：{exc}\n'
                '一个字节都没写。', code=exc.code) from exc
        key = _norm(target)
        if key in seen:
            raise ToolError(
                f'第 {fp.section} 个文件（{fp.path_text}）与第 {seen[key]} 个文件是同一个路径：'
                '一次补丁里同一个文件只能有一段（否则"第二个 hunk 该对上第一个的结果"'
                '这种事没人说得清）。请把它的 hunk 合并到同一段里。',
                code=PATCH_DUPLICATE_FILE)
        seen[key] = fp.section
        targets.append(target)

    plans: list = []
    for fp, target in zip(files, targets):
        label = _label(target, workspace)
        _refuse_non_text(target)
        if not target.exists():
            raise ToolError(
                f'第 {fp.section} 个文件（{label}）不存在：补丁只改**已存在**的文件。\n'
                '要新建文件请用 fs_write（把完整内容写进去）。一个字节都没写。',
                code='fs_not_found')
        if target.is_dir():
            raise ToolError(f'第 {fp.section} 个文件（{label}）是一个目录，不是文件',
                            code='fs_is_directory')
        token = _source_token(target)
        text_before, meta = _read_text_file(target)
        rows, default_term = _split_file_text(text_before)
        _apply_hunks(rows, default_term, fp, label, files)
        text_after = _join_file_text(rows)
        if '\x00' in text_after:
            raise ToolError(f'{label}：补丁拼出来的内容含二进制字符，没有写入',
                            code='fs_binary')
        data = _encode_for(target, text_after, meta)
        if len(data) > WRITE_MAX_BYTES:
            raise _too_large(
                f'{label}：改完之后是 {len(data)} 字节，超过单文件 '
                f'{WRITE_MAX_BYTES // 1024} 千字节的上限')
        plans.append(FilePlan(
            path=target, label=label, hunks=len(fp.hunks),
            added=sum(hunk.added for hunk in fp.hunks),
            removed=sum(hunk.removed for hunk in fp.hunks),
            text_after=text_after, data=data, meta=meta, token=token,
        ))
    return tuple(plans)


# ---------------------------------------------------------------- 落盘（可回滚）

def _rollback(written: list, workspace: Path) -> str:
    """把已经写下去的文件按各自的备份退回去，**如实**报告成功/失败。"""
    restored: list = []
    failed: list = []
    for target, backup in reversed(written):
        if backup is None:  # 补丁只改已存在的文件，理论上不会发生
            failed.append(f'{_label(target, workspace)}（没有备份）')
            continue
        try:
            _restore_backup(target, backup, workspace)
        except (ToolError, OSError) as exc:
            failed.append(f'{_label(target, workspace)}（{_clip(str(exc), 60)}）')
        else:
            restored.append(_label(target, workspace))
    if not restored and not failed:
        return '没有文件被改过。'
    parts = []
    if restored:
        parts.append('已经退回去（回滚成功）：' + '、'.join(restored))
    if failed:
        parts.append('回滚失败，请手动核对：' + '、'.join(failed))
    return '。'.join(parts) + '。'


def _commit(plans: tuple, workspace: Path) -> list:
    """按顺序写；任一文件失败就把已写的退回去（要么全成，要么全不改）。"""
    written: list = []
    with _write_locks(*[plan.path for plan in plans]):
        try:
            for plan in plans:
                written.append((plan.path, _write_file(
                    plan.path, plan.data, workspace, expected=plan.token)))
        except Exception as exc:  # noqa: BLE001 - 取消/超时/失败都要先回滚再上抛
            note = _rollback(written, workspace)
            if isinstance(exc, ToolError):
                raise ToolError(f'{exc}\n{note}', code=exc.code) from exc
            raise
    return written


# ---------------------------------------------------------------- 工具

def _summary(plans: tuple, *, dry: bool, header: str) -> str:
    files = len(plans)
    hunks = sum(plan.hunks for plan in plans)
    added = sum(plan.added for plan in plans)
    removed = sum(plan.removed for plan in plans)
    lines = [f'{header}：{files} 个文件、{hunks} 处，+{added} −{removed} 行。']
    for plan in plans:
        lines.append(f'- {plan.label}：{plan.hunks} 处，+{plan.added} −{plan.removed} 行')
    if dry:
        lines.append('确认无误后把 dry_run 去掉再调一次（那一次才会真的写盘）。')
    else:
        lines.append('每个文件的原内容都在 .feiyu-backup 里留了一份，'
                     '对哪个文件不满意就用 fs_undo 单独撤回它（一次一个文件）。')
    return '\n'.join(lines)


def fs_patch(args: dict, root=None, roots=()) -> ToolOutcome:
    """把一份统一 diff 应用到工作区的文件上（`dry_run` 只校验不写盘）。"""
    workspace = _workspace_root(root)
    read_roots = tuple(roots or ()) or (workspace,)
    patch_text = args.get('patch')
    dry_run = _truthy(args.get('dry_run'))
    status = ('🧩 正在核对补丁…',) if dry_run else ('🧩 正在应用补丁…',)

    if dry_run:
        try:
            plans = plan_patch(patch_text, workspace, read_roots)
        except ToolError as exc:
            raise ToolError(
                f'干跑（没有写盘）：补丁有冲突，整份都不会应用。\n{exc}',
                code=exc.code) from exc
        return ToolOutcome(_summary(plans, dry=True, header='干跑（没有写盘）：补丁可以应用，没有冲突。将改'),
                           True, status)

    plans = plan_patch(patch_text, workspace, read_roots)
    _commit(plans, workspace)
    return ToolOutcome(_summary(plans, dry=False, header='补丁已应用'),
                       True, status)


def _truthy(value) -> bool:
    """`dry_run` 的宽松读法：模型常把布尔写成字符串或 0/1。"""
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    if isinstance(value, (int, float)):
        return bool(value)
    return str(value).strip().lower() in ('1', 'true', 'yes', 'y', 'on', '是')


#: 工具描述里的分工（模型唯一能读到的说明书）。**改它要同时改 D11 报告 §一**。
_WHEN = (
    '什么时候用：要**一次改多处**（同一个文件里 2 处以上，或者一次改好几个文件）时，'
    '把「改前 / 改后」的差量写成统一 diff 交进来，一次就到；只改一处、或要整份重写'
    '一个文件时不划算（实测单点补丁比 fs_edit 还慢 10%）——单点改同 fs_edit'
    '（old_text 必须唯一）、整份写用 fs_write。'
)
_RULES = (
    '规则（读一遍再写补丁）：① 每个 hunk 的上下文必须与磁盘**当下**的内容逐字一致，'
    '任何一行不符就整份拒绝、一个字节都不写（不做模糊定位）；② 要么全成、要么全不改——'
    '多个文件里任一个失败，已经写的会回滚；③ 只改**已存在**的文本文件：新建用 fs_write、'
    '删除用 fs_delete、改名用 fs_move、Word 用 fs_edit、表格/幻灯片用 fs_office_edit；'
    '④ 先给 dry_run=true 跑一遍看「将改哪些文件、几处、有没有冲突」，确认后再真改；'
    f'⑤ 有界：补丁 ≤ {PATCH_MAX_CHARS} 字符、≤ {PATCH_MAX_FILES} 个文件、'
    f'≤ {PATCH_MAX_HUNKS} 处（hunk）、正文 ≤ {PATCH_MAX_LINES} 行；'
    '⑥ 原文件在 .feiyu-backup 里留一份备份，fs_undo 能逐个撤回。'
)


def patch_tools(root, roots=(), *, trust=None, confirmer=None, record_dir="") -> list:
    """装配 `fs_patch`；`root` 是唯一工作区根，`roots` 是可读白名单（读侧围栏）。

    **不进 `agent_write.write_tools`**：调度器直接调那个工厂，一次能改多个文件的写入口
    不该因此静默出现在定时任务里（与目录/Office/PDF 那几族同一个口径）。

    ``trust`` / ``confirmer`` / ``record_dir`` 与 `agent_write.write_tools` 是同一份
    写授权的三个注入面（`agent_tools.write_authorization(config)` 的返回值）：
    需要确认的那一次在这里被拒（`no_surface`），而 `dry_run` 不过这一层（它不可能改盘，
    `agent_write._kind_fs_patch` 对 `dry_run` 返回"没有危险类"）。
    """
    workspace = _workspace_root(root)
    read_roots = tuple(roots or ()) or (workspace,)
    rule = f'只能改工作区目录里的文件：{workspace}。'
    tools = [
        ToolSpec(
            'fs_patch',
            f'{_WHEN}{_RULES}{rule}',
            {
                'type': 'object',
                'properties': {
                    'patch': {
                        'type': 'string',
                        'description': '统一 diff 正文（`--- a/路径` / `+++ b/路径` / `@@ … @@` 三段；'
                                       '一次可以有多段，每段一个文件）',
                    },
                    'dry_run': {
                        'type': 'boolean',
                        'description': '可选，true = 只校验不写盘（返回将改哪些文件、几处、有没有冲突）',
                    },
                },
                'required': ['patch'],
            },
            lambda args: fs_patch(args, workspace, read_roots),
            cancel=tx.CANCEL_PRECHECK, timeout_s=PATCH_TIMEOUT_S,
            # 覆盖已有文件的内容 = 按影响半径算破坏性（与 fs_edit 同口径：有备份、
            # 可 fs_undo，但那要走另一条路）。
            read_only=False, destructive=True,
            # 不声明 artifact_arg：一次改多个文件，`ToolSpec` 的产物声明是"一个键 + 一个
            # 期望"的一对，表达不了；每个文件的落盘事实由结果正文逐个报。
        ),
    ]
    return authorize_write_tools(tools, workspace=workspace, trust=trust,
                                 confirmer=confirmer, record_dir=record_dir)
