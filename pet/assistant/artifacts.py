# -*- coding: utf-8 -*-
"""回合的产物：从 durable 事实读出"这一轮写了哪些文件"，并把它真的打开。

W58 / T13 实机（`evidence/45/H0-W56`）的缺口：面板只给「写文件 stub-note.txt」这一行
和「读取这一步的完整输出」，**没有可点开的产物控件**——用户拿不到那一份产出的入口。
本模块只做两件事：

1. :func:`facts_for` —— 一次调用 → 产物清单，来源**只有** durable 事实，两处：

   * `payloadToolResult.artifacts`（`pet-tool-artifacts-v1` 的 ``added`` + ``modified``）。
     `exec.run` 这类"写什么由子进程决定"的工具靠它得到归属；``removed`` **不算**产物
     ——检查都不能拿一个已经不在的文件站住，界面更不该给一个打不开的入口。
   * 写类工具那次调用自己的 ``target.normalizedTarget``（``effectClass=write`` +
     ``targetKind=file`` + ``outcome=succeeded``）。`fs.write` / `fs.edit` /
     `doc.replace` 的结果本来就不带那个块（Rust 侧刻意如此：它只写一个具名路径，
     路径由 prepare 观察、已归一化、已在工作区内）。

   **不扫工作区**：这里没有一次 `listdir` / `walk` / `glob` 用来"发现"文件。
   认不出的块版本、失败的写、非文件的 target 一律不贡献产物——于是界面不会长出
   一个点了没反应的死按钮。

2. :func:`open_artifact` —— 真的打开它。Windows 上是"打开所在目录并**选中**这个文件"
   （``explorer /select,<path>``）；其它平台退化成打开所在目录（``QDesktopServices``，
   与 `pet/assistant/agent_pages.py` 那条既有做法同一招）。打不开要说清原因，
   **不许静默**：面板会把这句话挂到那一行上。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path

from .. import platform_facts

log = logging.getLogger(__name__)

#: `payloadToolResult.artifacts.version` 的唯一取值（与 Rust `TOOL_ARTIFACTS_VERSION`
#: 逐字相同）。别的版本**一条都不贡献**：认不出就当作"没有归属"，不许猜一半。
TOOL_ARTIFACTS_VERSION = "pet-tool-artifacts-v1"

#: 写类工具的 effect class（契约枚举：read / write / delete / network / execute / desktop）。
#: `delete` **不**在此列：删掉的东西不是产物。
WRITE_EFFECT_CLASS = "write"
#: 只有"文件"这个 target 才能当产物（目录/远端/进程/桌面都不给打开入口）。
FILE_TARGET_KIND = "file"
#: 只有真落地的结果才算（失败与"结果未知"都不算）。
SUCCEEDED_OUTCOME = "succeeded"

#: 一条产物从哪来（界面与明细都按它说"这是这一轮写下的还是改过的"）。
SOURCE_ADDED = "added"
SOURCE_MODIFIED = "modified"
SOURCE_WRITE_TARGET = "write"

_SOURCE_LABELS = {
    SOURCE_ADDED: "这一轮新建",
    SOURCE_MODIFIED: "这一轮改过",
    SOURCE_WRITE_TARGET: "这次写入",
}


@dataclass(frozen=True)
class ArtifactFact:
    """一份产物：路径 + 大小 + 摘要 + 它是新建/改过/这次写入的。"""

    path: str
    bytes: int = 0
    digest: str = ""
    source: str = SOURCE_ADDED

    @property
    def name(self) -> str:
        """文件名（行内显示用；长路径不塞进那一行）。"""
        text = str(self.path or "")
        return text.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1] or text

    @property
    def source_label(self) -> str:
        return _SOURCE_LABELS.get(str(self.source or ""), "")

    def as_dict(self) -> dict:
        return {"path": self.path, "bytes": self.bytes, "digest": self.digest,
                "source": self.source, "name": self.name}

    def line(self) -> str:
        """明细里那一行：文件名 + 来源 + 字节（没有大小就不编一个）。"""
        parts = [self.name or self.path]
        if self.source_label:
            parts.append(self.source_label)
        if self.bytes:
            parts.append(f"{self.bytes} 字节")
        return " · ".join(parts)


def facts_from_block(block) -> tuple[ArtifactFact, ...]:
    """`payloadToolResult.artifacts` 一块 → 产物清单（``added`` 在前，``modified`` 在后）。"""
    if not isinstance(block, dict):
        return ()
    if str(block.get("version") or "") != TOOL_ARTIFACTS_VERSION:
        # 认不出的版本：一条都不贡献（"拿到半份"比"没有"更坏）。
        return ()
    facts: list[ArtifactFact] = []
    for source, key in ((SOURCE_ADDED, "added"), (SOURCE_MODIFIED, "modified")):
        entries = block.get(key)
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            path = str(entry.get("path") or "").strip()
            if not path:
                continue
            size = entry.get("bytes")
            facts.append(ArtifactFact(
                path=path,
                bytes=size if isinstance(size, int) and not isinstance(size, bool) else 0,
                digest=str(entry.get("sha256") or ""),
                source=source,
            ))
    return tuple(facts)


def facts_for(*, block=None, effect_class="", target_kind="", outcome="",
              target="") -> tuple[ArtifactFact, ...]:
    """一次调用的 durable 事实 → 产物清单（块优先，其次写类工具自己的 target）。"""
    from_block = facts_from_block(block)
    if from_block:
        return from_block
    if str(effect_class or "") != WRITE_EFFECT_CLASS:
        return ()
    if str(target_kind or "") != FILE_TARGET_KIND:
        return ()
    if str(outcome or "") != SUCCEEDED_OUTCOME:
        return ()
    path = str(target or "").strip()
    if not path:
        return ()
    return (ArtifactFact(path=path, source=SOURCE_WRITE_TARGET),)


def facts_from_cell(cell) -> tuple[ArtifactFact, ...]:
    """界面手里的一行（`ToolRow` 或 `as_dict()` 那一份）→ 产物清单。

    已经算好的那一栏优先（投影是唯一算它的地方）；没有那一栏就返回空——**不**在这里
    拿 `target` 再猜一遍（第二套判定就是两个答案）。
    """
    value = cell.get("artifacts") if isinstance(cell, dict) else getattr(
        cell, "artifacts", None)
    facts: list[ArtifactFact] = []
    for item in value or ():
        if isinstance(item, ArtifactFact):
            facts.append(item)
        elif isinstance(item, dict) and item.get("path"):
            size = item.get("bytes")
            facts.append(ArtifactFact(
                path=str(item["path"]),
                bytes=size if isinstance(size, int) and not isinstance(size, bool) else 0,
                digest=str(item.get("sha256") or item.get("digest") or ""),
                source=str(item.get("source") or SOURCE_ADDED),
            ))
    return tuple(facts)


# ---------------------------------------------------------------- 打开
#: 平台判据（测试替身会换掉它：`explorer` 只在 Windows 上有意义）。


def _spawn(argv) -> tuple[bool, str]:
    """起一个外部程序（**唯一的** OS 出口：测试就换这一个函数）。"""
    argv = [str(item) for item in argv]
    if not argv:
        return False, "没有可执行的命令"
    try:
        from PySide6.QtCore import QProcess

        started = QProcess.startDetached(argv[0], argv[1:])
    except Exception as exc:  # noqa: BLE001 - 起不来就是打不开，原因要带出去
        log.info("打开产物失败（起不了 %s）", argv[0], exc_info=True)
        return False, str(exc)
    return (True, "") if started else (False, f"系统没有接受这次打开请求（{argv[0]}）")


def select_argv(path) -> tuple[str, str]:
    """Windows 的"打开所在目录并选中这个文件"：`explorer /select,<绝对路径>`。"""
    return ("explorer.exe", f"/select,{Path(str(path))}")


def open_artifact(path) -> str:
    """打开一份产物：**空串 = 打开了**，非空 = 打不开的人话原因。

    Windows：文件在就"打开目录并选中它"；文件不在了但目录还在就打开目录（用户可能
    还要找同名的下一版）；两个都不在就如实说哪一份不见了。
    """
    raw = str(path or "").strip()
    if not raw:
        return "这一行没有可打开的产物路径"
    target = Path(raw)
    folder = target.parent
    if platform_facts.is_windows():
        if target.exists():
            ok, why = _spawn(select_argv(target))
            return "" if ok else f"打不开这份产物：{why}"
        if folder.is_dir():
            ok, why = _spawn(("explorer.exe", str(folder)))
            return "" if ok else f"打不开这个目录：{why}"
        return f"这份产物和它所在的目录都不在了：{target.name}（{folder}）"
    # 其它平台没有跨平台的"选中"：打开所在目录（沿用 `agent_pages` 那条 QDesktopServices）。
    if not folder.is_dir():
        return f"这份产物和它所在的目录都不在了：{target.name}（{folder}）"
    try:
        from PySide6.QtCore import QUrl
        from PySide6.QtGui import QDesktopServices

        opened = bool(QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder))))
    except Exception as exc:  # noqa: BLE001 - 打不开要带原因，不许静默
        return f"打不开这个目录：{exc}"
    return "" if opened else f"打不开这个目录：{folder}"
