# -*- coding: utf-8 -*-
"""`docs/BACKLOG.md`（下一版台账）的格式契约。

为什么需要它：这份台账是「这一版明确不做」的**唯一入库真源**，下一版开工第一步就是
照它排期。一条走样的条目（少一个字段、`现状` 写「还没有」、`关联远端` 没编号）会让
下一个人当场丢掉那次定案的上下文；而台账本身没有任何运行时代码会碰它，所以判据只能
待在这里。

断言对应 `docs/BACKLOG.md` 文件头「字段与索引（机器读法）」那一节，一条不多：

1. 文件存在，条目数 >= ``MIN_ENTRIES``（防「一条都没有也算全部合规」的假绿）；
2. 每个条目（``^## `` 小节，减去 ``NON_ENTRY_SECTIONS`` 白名单）都有**且只有**五个
   字段行，顺序固定为 ``FIELDS``，每段正文非空（续行按缩进算进同一段）；
3. 每个条目的 ``关联远端`` 至少有一个合法 GitHub URL
   （``https://github.com/<owner>/<repo>/(issues|pull)/<数字>``）；
4. 索引表行数 == 条目数（只改半边的台账会红）；
5. `.scratch/BACKLOG.md` 若存在，正文里**不许再有独立条目小节**（只许「指针」+ 它自己的
   「归档」）——这一条挡的是「两份台账各自记一条，然后互相漂移」（2026-11-18 H0-W68：
   两份曾经各自归档过 `#344a`、各自改过 `#245`/`#326`/`#344b` 的状态，`docs/` 那侧因此在
   「已经落地的旧结论」上停了几天）。

改格式先改这里；标题白名单与字段顺序都只有这一处常量。
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BACKLOG = ROOT / "docs" / "BACKLOG.md"

#: 每个条目必须有的五个字段，顺序固定（与文件头的机器读法一字不差）。
FIELDS = ("现状", "为什么不在 4.5", "下一版目标", "可复用资产", "关联远端")

#: 顶层小节里**不是条目**的那几个（维护规则 / 本波复核记录 / 归档）。
NON_ENTRY_SECTIONS = ("维护规则", "本波复核记录", "归档")

#: 条目数下限：低于它说明文件被截断或换成了别的形态，此时「全部合规」没有意义。
MIN_ENTRIES = 10

#: 任何 ``- 名字：`` 形状的行（用来抓「第五个字段之后又多了一个字段」）。
_ANY_FIELD = re.compile(r"^- ([^：\n]{1,40})：")

#: `关联远端` 的合法远端形状：仓库 + issues/pull + 编号。
_GITHUB_URL = re.compile(
    r"https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/(?:issues|pull)/\d+"
)

#: 索引表的行：``| 1 | `PR #383` | … |``。
_INDEX_ROW = re.compile(r"^\|\s*\d+\s*\|", re.MULTILINE)

#: worktree 侧的临时稿；权威表在 `docs/BACKLOG.md`。被 git 忽略，所以它只能是指针。
SCRATCH_BACKLOG = ROOT / ".scratch" / "BACKLOG.md"

#: 它允许保留的顶层小节：指针（临时登记区）+ 它自己的历史归档区。别的一律算分叉。
SCRATCH_ALLOWED_SECTIONS = ("指针", "归档")


def _text() -> str:
    assert BACKLOG.is_file(), f"下一版台账缺失：{BACKLOG}"
    return BACKLOG.read_text(encoding="utf-8")


def _sections(text: str) -> list[tuple[str, list[str]]]:
    """按顶层 ``## `` 标题切小节，返回 ``(标题, 正文行)``；首个标题之前的内容丢弃。"""
    sections: list[tuple[str, list[str]]] = []
    title: str | None = None
    body: list[str] = []
    for line in text.splitlines():
        if line.startswith("## "):
            if title is not None:
                sections.append((title, body))
            title = line[3:].strip()
            body = []
        elif title is not None:
            body.append(line)
    if title is not None:
        sections.append((title, body))
    return sections


def _entries(text: str) -> list[tuple[str, list[str]]]:
    return [
        (title, body)
        for title, body in _sections(text)
        if not title.startswith(NON_ENTRY_SECTIONS)
    ]


def _fields(body: list[str]) -> tuple[list[str], dict[str, str]]:
    """抽出一个条目的字段顺序与正文；缩进的续行并进它前面那个字段。"""
    order: list[str] = []
    values: dict[str, str] = {}
    current: str | None = None
    for line in body:
        match = _ANY_FIELD.match(line)
        if match is not None:
            current = match.group(1)
            order.append(current)
            values[current] = line[match.end() :].strip()
        elif current is not None and line[:1] in (" ", "\t") and line.strip():
            values[current] = f"{values[current]}\n{line.strip()}"
    return order, values


def test_backlog_file_exists_with_enough_entries():
    """文件在，且条目数达到下限——否则后三条断言会在空集合上白绿。"""
    entries = _entries(_text())
    assert len(entries) >= MIN_ENTRIES, (
        f"条目太少：{len(entries)} 条 < {MIN_ENTRIES}；"
        f"标题分别是 {[title for title, _ in entries]}"
    )


def test_every_entry_has_exactly_the_five_fields_in_order():
    """五字段齐全、顺序固定、没有第六个字段、每段非空。"""
    problems: list[str] = []
    for title, body in _entries(_text()):
        order, values = _fields(body)
        if tuple(order) != FIELDS:
            problems.append(f"{title}: 字段 {order} != {list(FIELDS)}")
            continue
        for name in FIELDS:
            if not values.get(name, "").strip():
                problems.append(f"{title}: 字段「{name}」是空的")
    assert not problems, "条目格式违规：\n  - " + "\n  - ".join(problems)


def test_every_entry_carries_a_valid_github_url():
    """`关联远端` 必须指到上游的 issue 或 PR —— 没有编号就没有可复核的远端事实。"""
    problems: list[str] = []
    for title, body in _entries(_text()):
        _, values = _fields(body)
        remote = values.get("关联远端", "")
        if _GITHUB_URL.search(remote) is None:
            problems.append(f"{title}: 关联远端里没有合法 GitHub URL → {remote[:120]!r}")
    assert not problems, "远端链接违规：\n  - " + "\n  - ".join(problems)


def test_index_table_row_count_matches_entry_count():
    """索引表与条目必须同步增删；只改半边说明有人漏了一张表。"""
    text = _text()
    rows = len(_INDEX_ROW.findall(text))
    entries = len(_entries(text))
    assert rows == entries, f"索引表 {rows} 行 != 条目 {entries} 条"


def test_scratch_backlog_stays_a_pointer():
    """`.scratch/BACKLOG.md` 只许是**指针**：正文里再冒出一个条目小节就是两份真源又开始分叉。

    它被 `.gitignore:73` 整目录忽略（不进仓库、不进任何提交），所以「权威表写在那份文件里」
    等于把台账写进一个下次 `git clean` 就消失的地方。允许留下的只有两节：「指针」
    （临时登记区，合并在同一个 changeset 内搬走）与「归档」（它自己的历史，留着追溯）
  """
    if not SCRATCH_BACKLOG.is_file():
        return
    text = SCRATCH_BACKLOG.read_text(encoding="utf-8")
    offending = [
        title
        for title, _ in _sections(text)
        if not title.startswith(SCRATCH_ALLOWED_SECTIONS)
    ]
    assert not offending, (
        f".scratch/BACKLOG.md 里又出现了独立条目小节 {offending}——权威表是 docs/BACKLOG.md，"
        "本文件只许留『指针』与『归档』两节；请把内容并进 docs/BACKLOG.md 后再删小节。"
    )
    assert "docs/BACKLOG.md" in text, (
        ".scratch/BACKLOG.md 必须写明权威表在哪：正文里找不到 `docs/BACKLOG.md`，"
        "下一个人会把它当成台账继续往里写。"
    )
