#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""代码引用体检门：注释里写的 ``xxx.py:1234`` 是否还指向它说的那段代码（示例形态，citation-exempt）。

为什么需要这道门：注释里的行号引用是**唯一会自动腐烂的文档**——只要有人在那行
上方插入几行，引用就指向别处，而且错得很安静（读者看到的是别人的一行代码，不是
一片空白）。审计抽样里 100+ 处 ``file.py:1234``（示例形态，citation-exempt）已经漂了（F12），这条线的教训是
「行号引用会随搬家一起漂移」，所以判据不能只是「这行非空」。

两种引用形态，两种判据：

``path.py:N`` / ``path.py:N-M``（示例形态，citation-exempt）
    *行号形态*。要求：目标文件存在、行号在范围内、**指向的行非空**，并且
    「引用所在那行注释里的标识符」与「目标行里的标识符」至少有一个交集。
    最后这条是关键：行号还落在范围内、又没漂到空行的引用占多数，只有内容对不上
    才抓得住。注释里没有任何英文标识符（纯中文说明）时退化成只能验存在性，
    记为 ``unverifiable`` 而不是判红——判据宁可漏，不许冤。

``path.py::symbol`` / ``path.py::Class.method``（示例形态，citation-exempt）
    *符号形态*。要求目标文件 AST 里真有这个定义。**漂不动**，所以判红之后首选
    改法就是换成这个形态：行的位置会变，名字相对稳定。

``--check`` 下任何 ``drift`` 都让退出码为 1；``unverifiable`` 只统计、不判红。
个别引用确实没法机器验证（例如指向生成产物、或刻意记历史形态）时，在那一行写
``citation-exempt`` 显式豁免——豁免要写在这行里，看得见，不会悄悄生效。

用法::

    python scripts/check_citations.py --check         # 默认扫 pet/ tests/ scripts/
    python scripts/check_citations.py --check pet/    # 指定扫描根
    python scripts/check_citations.py --report pet/   # 只报表，不改退出码

**扫描面的边界**：默认根 = ``pet/`` + ``tests/`` + ``scripts/``——三处都是「有人会
照着引用去找代码」的面：产品注释、回归用例的取证注释、脚本的工具注释。
``tests/`` 与 ``scripts/`` 里的引用大量指向 ``pet/`` 的实现，因此它们的漂移和产品
注释的漂移是同一类缺陷（读者按引用会看到别人的一行代码）。三个根一起是 ``--check``
的验收基数；夹具里的合成引用（``tests/test_reference_citations.py`` 的临时树）用
行尾 ``citation-exempt`` 显式豁免，别为了让它绿就把默认面缩回去。

实现约束：纯 stdlib；只读文件，不改代码（改法是人的判断，脚本只负责判红）。
"""

from __future__ import annotations

import argparse
import ast
import re
import sys
from dataclasses import dataclass
from pathlib import Path

#: 扫描默认根（相对仓库根）：产品注释面 + 回归用例与脚本的取证注释。
#: 三处都是「有人会照着引用去找代码」的面，``--check`` 的验收基数是它们之和。
DEFAULT_ROOTS: tuple[str, ...] = ("pet", "tests", "scripts")

#: 永远不扫的目录：构建产物、缓存、工作区 scratch。扫进去只会让门噪声化。
#: 历史报告与归档目录（``docs/``、``exports/``）不在任何默认根下：那里的行号记的是
#: 当时那一版，本来就不该跟着现在的源码漂——把它们拉进来只会逼人改写历史记录。
SKIP_DIRS = frozenset({
    ".git", ".hg", ".venv", "venv", "__pycache__", "node_modules",
    ".scratch", ".pytest_cache", ".ruff_cache", ".mypy_cache",
    "build", "build-onedir", "dist", "dist-onedir", "out", "target",
})

#: 引用形态：``路径.py:N`` / ``路径.py:N-M``（行号形态）与 ``路径.py::符号``（符号形态）。示例是占位形态，citation-exempt。
#: 路径段允许点号/连字符/下划线；``..`` 这类相对上跳也照收（解析时会归一）。
#: 单冒号的 ``路径.py:符号`` 也认出来，但判它红：行号形态与符号形态用同一个冒号写，
#: 读者分不清 ``window.py:458``（行）和 ``window.py:_on_frame``（名）是巧合还是约定（占位示例，citation-exempt）
#: ——双冒号才是符号形态，这条只是把存量写法暴露出来。
_REFERENCE_RE = re.compile(
    r"(?P<path>(?:[\w.\-]+/)*[\w.\-]+\.py)"
    r"(?:"
    r"::(?P<symbol>(?P<symbol_head>[A-Za-z_][\w]*)(?:\.[A-Za-z_][\w]*)?)"
    r"|"
    r":(?P<start>\d+)(?:-(?P<end>\d+))?"
    r"|"
    r":(?P<bare_symbol>[A-Za-z_][\w]*(?:\.[A-Za-z_][\w]*)?)"
    r")"
)

#: 同一行里的**简写续引**：``window.py:458-480`` + ``:740``（示例形态，citation-exempt）。第二个 ``:740`` 继承
#: 前一条引用的文件名——这正是最爱漂的写法（读者根本不知道 ``:740`` 属于哪个文件），
#: 所以要按同一条引用判定并计入总数。
_SHORTHAND_RE = re.compile(r"(?<![\w.]):(?P<start>\d+)(?:-(?P<end>\d+))?")

#: 注释里算「标识符」的最小形态：3 字符起，否则 ``py``/``id`` 这类碎片满地命中。
_IDENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{2,}")

#: 关键字比对时丢掉的通用词：它们在目标行里几乎必然出现，留着等于恒真。
_STOPWORDS = frozenset({
    "self", "cls", "none", "true", "false", "and", "not", "for", "the", "with",
    "def", "class", "return", "import", "from", "get", "set", "add", "call",
    "str", "int", "dict", "list", "bool", "float", "tuple", "object",
    "args", "kwargs", "todo", "fixme", "note", "see", "check", "line",
})

#: 行内豁免标记：写在这一行就等于「这个引用不参与判定」。刻意**不借用** lint 的
#: noqa 前缀——ruff 会把「不是 lint 码」的 noqa 判成非法指令，每跑一次打一行
#: warning；本门的默认面扩到 tests/ 与 scripts/ 后豁免条数上去了，那条噪声会盖住
#: 真正的 lint 输出。新记号 lint 不认，但一样醒目、一样 grep 得到。
_EXEMPT_MARKER = "citation-exempt"

#: 引用判定的三种结果。``unverifiable`` 不判红（见模块头：宁可漏不许冤）。
STATUS_OK = "ok"
STATUS_UNVERIFIABLE = "unverifiable"
STATUS_DRIFT = "drift"
STATUS_EXEMPT = "exempt"


@dataclass(frozen=True)
class Finding:
    """一条引用的体检结论。"""

    source: str          # 引用所在文件（仓库相对路径，posix）
    lineno: int          # 引用所在行（1-based）
    raw: str             # 引用原文，如 ``window.py:3356``（示例形态，citation-exempt）
    status: str
    reason: str          # 判红/豁免的原因；ok 时为空串
    resolved: str        # 解析到的目标文件（仓库相对路径）；解析失败为空串

    @property
    def is_drift(self) -> bool:
        return self.status == STATUS_DRIFT


# ---------------------------------------------------------------- 解析与定位
def repo_root_of(path: Path) -> Path:
    """找仓库根：向上第一个含 ``pet/`` 或 ``.git`` 的目录（脚本可在任意 cwd 跑）。"""
    for candidate in (path, *path.parents):
        if (candidate / "pet").is_dir() or (candidate / ".git").exists():
            return candidate
    return path


def split_code_comment(text: str) -> tuple[str, str | None]:
    """一行的 ``(代码, 注释)``；没有注释时第二部分为 ``None``（引号内的 ``#`` 不算）。

    两半各有一个用处：**扫描**看整行（引用可能写在注释里，也可能写在字符串文案
    里）；**关键字比对**只看注释那一半——把代码算进去的话，
    ``raise ValueError("见 window.py:12")`` 这种行会自己证明自己（占位示例，citation-exempt）。
    """
    quote: str | None = None
    escaped = False
    for index, char in enumerate(text):
        if quote:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == quote:
                quote = None
            continue
        if char in "\"'":
            quote = char
        elif char == "#":
            return text[:index], text[index:]
    return text, None


def iter_sources(root: Path, targets: list[Path]) -> list[Path]:
    """扫描目标：文件照收，目录递归收 ``*.py``，跳过 :data:`SKIP_DIRS`。"""
    found: dict[Path, None] = {}
    for target in targets:
        if target.is_file():
            found[target] = None
            continue
        for path in sorted(target.rglob("*.py")):
            if SKIP_DIRS & set(path.relative_to(root).parts):
                continue
            found[path] = None
    return list(found)


class TargetIndex:
    """按文件名建索引：注释里常写 ``registry.py``（同包）而不是完整路径。

    只在「相对引用方所在目录」和「仓库根」两个候选都落空时才用索引，且要求
    文件名唯一——同名文件有多个就直接判红（写清楚原因），不许猜一个最像的。
    """

    def __init__(self, root: Path) -> None:
        self.root = root
        self._by_name: dict[str, list[Path]] = {}
        for path in sorted(root.rglob("*.py")):
            relative = path.relative_to(root)
            if SKIP_DIRS & set(relative.parts):
                continue
            self._by_name.setdefault(path.name, []).append(path)

    def resolve(self, source: Path, raw_path: str) -> tuple[Path | None, str]:
        """把注释里的路径解析成真实文件；解析不了返回 ``(None, 原因)``。

        候选顺序 = 引用方所在目录（同包简写）→ 仓库根（全路径）→ 包根 ``pet/``
        （``context_menus/registry.py`` 这种相对包根的写法）→ 全仓唯一同名文件。
        """
        candidates = [
            Path(raw_path),
            source.parent / raw_path,
            self.root / raw_path,
            self.root / "pet" / raw_path,
            (source.parent / raw_path).resolve(),
        ]
        for candidate in candidates:
            try:
                if candidate.is_file():
                    return candidate.resolve(), ""
            except OSError:
                continue
        matches = self._by_name.get(Path(raw_path).name, [])
        if len(matches) == 1:
            return matches[0].resolve(), ""
        if len(matches) > 1:
            names = ", ".join(str(match.relative_to(self.root)) for match in matches[:4])
            return None, f"文件名 {Path(raw_path).name} 在仓库里有 {len(matches)} 份（{names}…），注释该写清路径"
        return None, f"目标文件不存在：{raw_path}"


def _line_texts(root: Path, path: Path) -> list[str]:
    """读目标文件的行（按 ``\\n`` 切，容错 CRLF 与解码失败）。"""
    try:
        return path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []


# ---------------------------------------------------------------- 判定
def _keywords(comment: str, reference: str, raw_path: str) -> set[str]:
    """注释里可用于比对目标行的标识符（去掉引用本身与通用词）。"""
    text = comment.replace(reference, " ")
    # 路径自己（含目录段与文件名主干）不是关键字：``window.py:3356`` 这种引用里（示例形态，citation-exempt），
    # ``window`` 出现在目标文件的每一行都可能，拿它比对等于没比。
    for segment in raw_path.replace(".py", "").split("/"):
        text = text.replace(segment, " ")
    return {
        token for token in _IDENT_RE.findall(text)
        if token.lower() not in _STOPWORDS
    }


def _symbol_definitions(tree: ast.Module) -> tuple[set[str], set[str]]:
    """目标文件里可被 ``::symbol`` 引用的名字：``(全部限定名, 唯一的裸名)``。

    两级：模块级定义按原名收（``_squash_geometry``），类里的方法收成
    ``Class.method``。裸方法名（``::_on_look_screen``）也放行——**前提是全文件唯一**：
    引用只要求「这个名字在目标文件里指得出来」，多义才算错（写 ``PetWindow.x`` 由
    调用方自己决定要不要更精确）。
    """
    qualified: set[str] = set()
    bare_counts: dict[str, int] = {}

    def note(name: str) -> None:
        bare_counts[name] = bare_counts.get(name, 0) + 1

    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            qualified.add(node.name)
            note(node.name)
            if isinstance(node, ast.ClassDef):
                for child in node.body:
                    if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        qualified.add(f"{node.name}.{child.name}")
                        note(child.name)
                    elif isinstance(child, (ast.Assign, ast.AnnAssign)):
                        targets = child.targets if isinstance(child, ast.Assign) else [child.target]
                        for target in targets:
                            if isinstance(target, ast.Name):
                                qualified.add(f"{node.name}.{target.id}")
                                note(target.id)
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                if isinstance(target, ast.Name):
                    qualified.add(target.id)
                    note(target.id)
    unique_bare = {name for name, count in bare_counts.items() if count == 1}
    return qualified, unique_bare


def _check_symbol(root: Path, target: Path, symbol: str) -> str:
    """符号形态的判定：目标文件 AST 里有没有这个定义。返回原因（空 = 通过）。"""
    try:
        tree = ast.parse(target.read_text(encoding="utf-8", errors="replace"))
    except (OSError, SyntaxError) as exc:
        return f"目标文件解析不了（{exc.__class__.__name__}），无法验证符号 {symbol}"
    qualified, unique_bare = _symbol_definitions(tree)
    if symbol in qualified:
        return ""
    if "." not in symbol and symbol in unique_bare:
        return ""
    return f"{target.relative_to(root).as_posix()} 里没有 {symbol} 这个定义"


def _check_lines(
    root: Path, target: Path, start: int, end: int, keywords: set[str]
) -> tuple[str, str]:
    """行号形态的判定：范围、非空、关键字交集。返回 ``(status, reason)``。"""
    lines = _line_texts(root, target)
    if not lines:
        return STATUS_DRIFT, "目标文件读不出内容"
    last = max(start, end)
    if start < 1 or last > len(lines):
        return STATUS_DRIFT, f"行号 {start}-{last} 超出文件范围（共 {len(lines)} 行）"
    block = lines[start - 1:last]
    if not any(line.strip() for line in block):
        return STATUS_DRIFT, f"第 {start}-{last} 行是空的（引用漂到了空白处）"
    if not keywords:
        return STATUS_UNVERIFIABLE, ""
    haystack = "\n".join(block)
    if any(word in haystack for word in keywords):
        return STATUS_OK, ""
    hint = "、".join(sorted(keywords)[:4])
    return (
        STATUS_DRIFT,
        f"第 {start}-{last} 行与注释对不上（注释里的 {hint} 一个都不在目标行里）",
    )


def reference_sites(line: str) -> list[tuple[int, str, str, str | None, int, int, bool]]:
    """一行里的全部引用站点：``(起点, 路径, 原文, 符号名, 起行, 止行, 单冒号)``。

    两轮：先认带路径的主引用，再把主引用之间出现的 ``:740`` 这种简写续引挂到
    前一条主引用的文件名上（简写不继承路径就是拼不回来的那种漂移）。
    """
    primaries = list(_REFERENCE_RE.finditer(line))
    sites: list[tuple[int, str, str, str | None, int, int, bool]] = []
    for index, match in enumerate(primaries):
        symbol = match.group("symbol")
        bare_symbol = match.group("bare_symbol")
        start = int(match.group("start") or 0)
        end = int(match.group("end") or start)
        sites.append(
            (match.start(), match.group("path"), match.group(0),
             symbol or bare_symbol, start, end, bare_symbol is not None)
        )
        segment_end = primaries[index + 1].start() if index + 1 < len(primaries) else len(line)
        for short in _SHORTHAND_RE.finditer(line, match.end(), segment_end):
            short_start = int(short.group("start"))
            short_end = int(short.group("end") or short_start)
            sites.append(
                (short.start(), match.group("path"), short.group(0), None,
                 short_start, short_end, False)
            )
    sites.sort(key=lambda site: site[0])
    return sites


def check_line(
    index: TargetIndex, source: Path, lineno: int, line: str, context: str
) -> list[Finding]:
    """一行里可能有多条引用：逐条判定，返回全部结论。

    ``line`` 是扫描面（整行，含字符串里的引用）；``context`` 是关键字取证面
    （注释那一半，没有注释时就是整行）。
    """
    findings: list[Finding] = []
    source_rel = _relative(index.root, source)
    exempt = _EXEMPT_MARKER in context
    for _offset, raw_path, raw, symbol, start, end, single_colon in reference_sites(line):
        target, reason = index.resolve(source, raw_path)
        if exempt:
            findings.append(Finding(source_rel, lineno, raw, STATUS_EXEMPT, "", ""))
            continue
        if target is None:
            findings.append(Finding(source_rel, lineno, raw, STATUS_DRIFT, reason, ""))
            continue
        resolved = _relative(index.root, target)
        if symbol:
            if single_colon:
                findings.append(Finding(
                    source_rel, lineno, raw, STATUS_DRIFT,
                    "符号引用要写 path.py::symbol（双冒号）；单冒号是行号形态的写法", resolved,  # citation-exempt
                ))
                continue
            reason = _check_symbol(index.root, target, symbol)
            status = STATUS_DRIFT if reason else STATUS_OK
            findings.append(Finding(source_rel, lineno, raw, status, reason, resolved))
            continue
        keywords = _keywords(context, raw, raw_path)
        status, reason = _check_lines(index.root, target, start, end, keywords)
        findings.append(Finding(source_rel, lineno, raw, status, reason, resolved))
    return findings


def _relative(root: Path, path: Path) -> str:
    try:
        return path.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return path.as_posix()


def scan(root: Path, targets: list[Path]) -> list[Finding]:
    """扫描全部目标文件，返回逐条引用结论（顺序 = 文件序 + 行序）。"""
    index = TargetIndex(root)
    findings: list[Finding] = []
    for source in iter_sources(root, targets):
        try:
            lines = source.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        for number, text in enumerate(lines, start=1):
            if ".py:" not in text:
                continue
            _code, comment = split_code_comment(text)
            findings.extend(
                check_line(index, source, number, text, comment if comment is not None else text)
            )
    return findings


# ---------------------------------------------------------------- 报表
def summarize(findings: list[Finding]) -> dict[str, int]:
    """三个基数：总数 / 判红 / 不可验证（``ok`` 与 ``exempt`` 各自也要数）。"""
    counts = {STATUS_OK: 0, STATUS_DRIFT: 0, STATUS_UNVERIFIABLE: 0, STATUS_EXEMPT: 0}
    for finding in findings:
        counts[finding.status] = counts.get(finding.status, 0) + 1
    counts["total"] = len(findings)
    return counts


def render(findings: list[Finding], *, verbose: bool) -> str:
    """人读报表：判红逐条列，其余按类别只给计数。"""
    counts = summarize(findings)
    lines: list[str] = []
    for finding in findings:
        if finding.is_drift:
            lines.append(
                f"DRIFT {finding.source}:{finding.lineno}  {finding.raw}  →  {finding.reason}"
            )
        elif verbose and finding.status == STATUS_UNVERIFIABLE:
            lines.append(
                f"UNVERIFIABLE {finding.source}:{finding.lineno}  {finding.raw}"
                "  （注释里没有可比对的标识符，只能验存在性）"
            )
        elif verbose and finding.status == STATUS_EXEMPT:
            lines.append(f"EXEMPT {finding.source}:{finding.lineno}  {finding.raw}")
    lines.append(
        f"引用体检：共 {counts['total']} 条 — 通过 {counts[STATUS_OK]}、"
        f"判红 {counts[STATUS_DRIFT]}、不可验证 {counts[STATUS_UNVERIFIABLE]}、"
        f"豁免 {counts[STATUS_EXEMPT]}"
    )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="检查注释里的 file.py:N / file.py::symbol 引用是否还成立",  # citation-exempt
    )
    parser.add_argument("paths", nargs="*", help=f"扫描根或文件（默认 {DEFAULT_ROOTS}）")
    parser.add_argument("--root", type=Path, default=None,
                        help="仓库根（默认从当前目录向上找含 pet/ 的那层）")
    parser.add_argument("--check", action="store_true",
                        help="判红即退出码 1（CI/门禁用）；不加只报表")
    parser.add_argument("--report", action="store_true",
                        help="强制只报表（给 --check 叠加时以 --report 为准）")
    parser.add_argument("--verbose", action="store_true", help="连不可验证/豁免也逐条列出")
    args = parser.parse_args(argv)

    root = repo_root_of((args.root or Path.cwd()).resolve())
    targets = [root / name for name in DEFAULT_ROOTS] if not args.paths else [
        Path(name) if Path(name).is_absolute() else root / name for name in args.paths
    ]
    missing = [str(target) for target in targets if not target.exists()]
    if missing:
        parser.error(f"扫描目标不存在：{missing}")

    findings = scan(root, targets)
    print(render(findings, verbose=args.verbose))
    counts = summarize(findings)
    if args.check and not args.report and counts[STATUS_DRIFT]:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
