# -*- coding: utf-8 -*-
"""把「拖进来的东西」变成「要附的文件」：文件夹展开与路径拼写归一。

附件链只认路径，所以拖进来的是一个**目录**时，在此之前它会被
`validate_attachment_additions` 的 `if not path.is_file(): continue` 直接吃掉——
用户看到的是「什么也没发生」。本模块补的就是这一段，并且守两条纪律：

1. **绝不静默丢弃**：被拒、被跳过、被截断的每一样东西都换算成一句用户能读的说明
   （一次拖放最多一条汇总，不刷屏）；
2. **添加阶段零解析**：这里只做 `scandir` / `stat`，**不打开任何文件**。正文解析
   仍旧发生在按下发送的那一刻（见 `pet/chat/attachment_tray.py`）。

上限全部写死（报告 §2 有对应实测）：文件数、总大小、递归层数、访问目录数。
没有一条是"看情况"。
"""

from __future__ import annotations

import os
import stat
import unicodedata
from pathlib import Path

from .. import video_input

#: 一次拖放里最多**看**多少个文件（扫描上限：一个 10 万文件的目录不该被枚举完）。
MAX_FOLDER_FILES = 40
#: 递归层数上限（0 = 只看文件夹这一层；4 层覆盖"项目/子模块/资源"的常见深度）。
MAX_FOLDER_DEPTH = 4
#: 一次展开最多进多少个目录（防宽而浅的目录树：每个目录一次 scandir）。
MAX_FOLDER_DIRS = 400
#: 展开出来的文件**总大小**上限（超出不再收，但仍逐个说明）。
MAX_FOLDER_TOTAL_BYTES = 200 * 1024 * 1024

#: 名字是这些的目录不进：它们永远不是用户想发给助手的东西，而一个 node_modules
#: 就能吃掉整个文件数上限（里面的 .js 全是"支持的格式"）。
NOISE_DIRS = frozenset({
    ".git", ".hg", ".svn", ".idea", ".vscode", ".vs", ".tox", ".mypy_cache",
    ".pytest_cache", ".ruff_cache", "__pycache__", "node_modules", "bower_components",
    "site-packages", ".venv", "venv", ".next", ".nuxt", ".gradle", ".cache",
})


def _normalized_variants(name: str) -> list[str]:
    """同一个名字的其它 Unicode 归一化拼写（NFC/NFD 两种正规形优先）。"""
    variants: list[str] = []
    for form in ("NFC", "NFD", "NFKC", "NFKD"):
        try:
            candidate = unicodedata.normalize(form, name)
        except (TypeError, ValueError):
            continue
        if candidate and candidate != name and candidate not in variants:
            variants.append(candidate)
    return variants


def _normalized_sibling(path: Path) -> Path | None:
    """按 NFC/NFD 变体在同一个目录里再找一个（macOS 解压出来的名字就是 NFD）。

    先试「同一个目录 + 换个名字拼法」，再试「目录本身也换拼法」——用户从 Finder
    拖过来、或把路径粘进输入框时，两级都可能差一个组合字符。
    """
    parent = path.parent
    try:
        if not parent.is_dir():
            return None
    except OSError:
        return None
    names = [path.name, *_normalized_variants(path.name)]
    parent_texts = [str(parent), *_normalized_variants(str(parent))]
    for parent_text in parent_texts:
        for name in names:
            probe = Path(parent_text) / name
            try:
                if probe.exists():
                    return probe
            except OSError:
                continue
    return None


def normalize_input_path(raw) -> tuple[Path | None, str]:
    """拖放/粘贴进来的原始路径 → ``(可用路径, 说明)``。

    三种结局：能用的真实路径（``说明`` 为空）；找不到（说明是给用户看的一句话）；
    路径本身读不了（权限/占用，同样给一句话）。**不再有"静默继续"这一档**。
    """
    try:
        path = Path(str(raw)).expanduser()
    except (TypeError, ValueError):
        return None, f"这个路径认不出来：{raw!r}"
    try:
        resolved = path.resolve()
    except OSError as exc:
        return None, f"读不了这个路径：{exc.strerror or exc.__class__.__name__}"
    try:
        if resolved.exists():
            return resolved, ""
    except OSError as exc:
        return None, f"读不了这个路径：{exc.strerror or exc.__class__.__name__}"
    sibling = _normalized_sibling(resolved)
    if sibling is not None:
        return sibling, ""
    display = Path(str(raw)).name or str(raw)
    return None, f"找不到这个文件：{display}"


def _entry_is_link_like(entry) -> bool:
    """与 `fs_discovery` 同一判据（名字代理 reparse point / 真符号链接）。"""
    from .fs_discovery import _entry_is_link_like as shared

    return shared(entry)


def _is_device_name(path) -> bool:
    from .agent_tools import _is_device_name as shared

    return shared(path)


class _FolderScan:
    """一次文件夹展开的计数（纯数据，用来拼那条唯一的汇总说明）。"""

    __slots__ = ("seen", "files_seen", "added", "total_bytes", "dirs", "depth_pruned",
                 "links", "noise", "unreadable", "oversize", "scan_capped",
                 "unsupported", "videos")

    def __init__(self) -> None:
        self.seen = 0          # 通过"支持面"的文件数
        self.files_seen = 0    # 所有普通文件数（含不支持的，用来区分"空文件夹"）
        self.added = 0
        self.total_bytes = 0
        self.dirs = 0
        self.depth_pruned = 0
        self.links = 0
        self.noise = 0
        self.unreadable = 0
        self.oversize = 0
        self.scan_capped = False
        # 不支持的格式**必须被数出来**：旧实现直接 `continue`，于是"拖一个文件夹、
        # 里面那段视频"在屏上什么痕迹都不留（G6）。视频再单列一个计数，因为它的
        # 理由不是"这一版不收这个格式"，而是"本版 Harness 发不出视频"。
        self.unsupported = 0
        self.videos = 0


def _folder_notice(name: str, scan: _FolderScan) -> str:
    """把计数拼成**一条**给用户看的说明（不刷屏，也不含糊）。"""
    if not scan.added:
        if not scan.files_seen and not scan.noise and not scan.links:
            return f"文件夹「{name}」是空的，没有可发送的文件"
        return (f"文件夹「{name}」里没有可发送的文件"
                f"（看了 {scan.files_seen} 个文件，都不是支持的格式或者都超过了上限）")
    remaining = max(0, scan.seen - scan.added)
    quiet = not (remaining or scan.scan_capped or scan.depth_pruned or scan.links
                 or scan.noise or scan.oversize or scan.unreadable or scan.unsupported)
    if quiet:
        # 全部收下、什么都没跳过：画面上多出来的那几枚芯片本身就是反馈，
        # 不必再顶一句话（拖文件夹不该比拖文件更吵）。
        return ""
    parts = [f"文件夹「{name}」里先加了 {scan.added} 个文件"]
    if remaining:
        parts.append(f"还有 {remaining} 个没有加")
    if scan.scan_capped:
        parts.append(f"只看了前 {MAX_FOLDER_FILES} 个（文件夹太大）")
    if scan.depth_pruned:
        parts.append(
            f"只走到第 {MAX_FOLDER_DEPTH} 层，更深的 {scan.depth_pruned} 个目录没有进")
    if scan.links:
        parts.append(f"跳过了 {scan.links} 个链接/联接目录（不跟进去，免得绕圈）")
    if scan.noise:
        parts.append(f"跳过了 {scan.noise} 个代码/缓存目录（.git、node_modules 这类）")
    if scan.oversize:
        limit_mb = MAX_FOLDER_TOTAL_BYTES // (1024 * 1024)
        parts.append(f"超过 {limit_mb} MB 总大小上限的 {scan.oversize} 个文件没有加")
    if scan.unreadable:
        parts.append(f"{scan.unreadable} 个条目读不了（权限或占用）")
    if scan.unsupported:
        parts.append(f"{scan.unsupported} 个文件是这一版不收的格式，没有加")
    if scan.videos:
        parts.append(f"其中 {scan.videos} 个是视频：这一版执行引擎还不支持把视频发给模型")
    return "，".join(parts)


def expand_folder(folder: Path, *, slots: int, is_supported) -> tuple[list[Path], str]:
    """递归列出 ``folder`` 里可发送的文件 → ``(文件, 一条汇总说明)``。

    ``slots`` 是这次拖放**还剩几个名额**（`MAX_ATTACHMENTS` 减已有附件数）；吃满就停，
    但把"还有多少没加"如实说出来。返回的顺序是「广度优先 + 同层按名称排序」——
    根目录里的文件先出现，同一棵树两次展开逐字一致（不依赖 scandir 的返回顺序）。
    """
    wanted = max(0, int(slots))
    if wanted <= 0:
        # 名额已经被现有附件用光：**说"没展开"而不是"里面没文件"**（后者是谎话）。
        return [], f"文件夹「{folder.name}」没有展开：这次的名额已经用完了，先去掉几个附件再试"
    scan = _FolderScan()
    added: list[Path] = []
    queue: list[tuple[Path, int]] = [(folder, 0)]
    while queue and len(added) < wanted:
        directory, depth = queue.pop(0)
        if scan.dirs >= MAX_FOLDER_DIRS:
            scan.scan_capped = True
            break
        scan.dirs += 1
        try:
            with os.scandir(directory) as iterator:
                entries = sorted(iterator, key=lambda item: (item.name.casefold(), item.name))
        except OSError:
            scan.unreadable += 1
            continue
        subdirs: list[tuple[Path, int]] = []
        for entry in entries:
            try:
                if _entry_is_link_like(entry):
                    scan.links += 1
                    continue
                info = entry.stat(follow_symlinks=False)
            except OSError:
                scan.unreadable += 1
                continue
            if stat.S_ISDIR(info.st_mode):
                if entry.name.strip().lower() in NOISE_DIRS or _is_device_name(
                        Path(entry.name)):
                    scan.noise += 1
                elif depth < MAX_FOLDER_DEPTH:
                    subdirs.append((Path(entry.path), depth + 1))
                else:
                    scan.depth_pruned += 1
                continue
            if not stat.S_ISREG(info.st_mode):
                continue
            scan.files_seen += 1
            path = Path(entry.path)
            if not is_supported(path):
                scan.unsupported += 1
                if video_input.attachment_is_video(path):
                    scan.videos += 1
                continue
            scan.seen += 1
            if scan.seen > MAX_FOLDER_FILES:
                scan.scan_capped = True
                continue
            if len(added) >= wanted:
                continue
            size = int(info.st_size)
            if scan.total_bytes + size > MAX_FOLDER_TOTAL_BYTES:
                scan.oversize += 1
                continue
            scan.total_bytes += size
            added.append(path)
        queue.extend(subdirs)
    scan.added = len(added)
    return added, _folder_notice(folder.name, scan)


def expand_sources(candidates, *, slots: int, is_supported) -> tuple[list[Path], list[str]]:
    """原始候选路径 → ``(要交给校验的文件, 说明列表)``。

    文件原样放过（交给后面的逐项校验），目录展开成文件，找不到的给一句话。
    ``slots`` 在多个目录之间共用（名额被前一个文件夹用掉，后一个就少）。
    """
    files: list[Path] = []
    notices: list[str] = []
    remaining = max(0, int(slots))
    for value in candidates or []:
        path, problem = normalize_input_path(value)
        if path is None:
            if problem:
                notices.append(problem)
            continue
        try:
            is_dir = path.is_dir()
        except OSError:
            is_dir = False
        if not is_dir:
            files.append(path)
            continue
        expanded, notice = expand_folder(
            path, slots=remaining, is_supported=is_supported)
        if notice:
            notices.append(notice)
        files.extend(expanded)
        remaining = max(0, remaining - len(expanded))
    return files, notices
