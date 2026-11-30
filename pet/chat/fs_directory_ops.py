# -*- coding: utf-8 -*-
"""K4B / F3：目录操作（新建目录 / 复制 / 受控删除 / 安全恢复 / 有界批量）。

**为什么单独一个模块**：`agent_write.py` 已经是 1700 行的写事务面（写/编辑/撤销/
移动），`agent_tools.py` 承担注册表、白名单、审计、装配。目录级操作（mkdir / 目录
复制 / 移入删除区 / 按 journal 恢复 / 批量编排）是一族**新职责**，按总账 F0a 放进
聚焦模块：`agent_write.py` 只保留既有写装配（本模块一行都不往那里加）。

安全链一个字都没有重写，全部复用既有实现：

- 路径围栏、设备名/保留名、realpath、备份区判定：``agent_write`` 的同一批函数；
- 排他提交（硬链接 / ``O_EXCL`` 占位）、发布凭据 ``(dev, ino, size, mtime_ns)``、
  「删目标」的唯一判据 ``_drop_published_target``：也是 ``agent_write`` 的；
- 进程内按路径分锁 ``_write_locks``：同样是那几把（可重入、按锁键排序，不会 ABBA）。

六条硬边界：

1. **只在开关打开时装配**：只有 ``write_root`` 非空（``chat_agent_write_enabled``）时
   ``agent_registry`` 才挂这五个工具；关掉之后一个都不出现，行为与没有本模块一致。
2. **不覆盖**：复制目标、恢复目标、删除区落点全部「已存在就失败/换名」。目录发布走
   ``os.rename``（同卷原子），发布前后都核对 inode：目标名字一出现就是完整内容，且
   名字上的东西必须是本事务发布的。
3. **不跟随链接**：符号链接与 Windows 目录联接（junction）一律拒绝（``fs_link_escape``）。
   复制遇到源树里的链接整批拒绝——静默跳过会把一份不完整的东西说成复制成功。
4. **staging + 校验 + 原子发布**（目录）：先在同目录 ``.tmp`` 里复制整棵树，再按
   「文件数 / 目录数 / 每个文件字节数」逐项校验，最后 ``os.rename`` 发布。任何一步失败
   都删掉 staging：目标位置不会出现半成品。
5. **删除不是永久删除**：文件/目录 ``os.rename`` 进 ``<工作区>/.feiyu-backup/_deleted``，
   并写 ``_deletes/<目标哈希>/delete-<时间戳>.json`` journal。工作区根本身、系统保护区、
   备份区（含删除区）内部、链接目标一律拒绝。**用户内容没有永久删除路径**：唯一真正
   消失的时机是用户自己清理 ``.feiyu-backup``。
6. **批量不是事务**：``fs_batch`` 逐项执行、逐项如实报成功/失败/跳过；不做整批回滚
   （前面成功的留在盘上，这是显式语义），但每一项内部仍然是原子的。每项带
   ``operation_id``，日志在 ``.feiyu-backup/_ops/ledger.json``：**成功过的 id 重试只跳过、
   不再执行**；失败过的 id 允许重试（那一次什么都没做成）。

回合回退（`/undo`）在这一族里的挂点，以及**为什么 fs_restore 不挂**：

- ``fs_mkdir`` 把边界包在**最外层新建的那一级**（``mkdir(parents=True)`` 建的是一整条
  链，只拍目标那一级会让中间几层留在盘上）；``fs_copy`` 的目录分支在
  ``_publish_directory`` 的 rename 两侧；``fs_delete`` 在「搬走 + 核对 + 回滚」整段
  外面——核对失败又搬回来时，账本上这一项如实记成"等于没动过"。
- ``fs_restore`` **故意不挂**：它把删除区里的那一份 rename 回目的地，而改前目的地是
  "不存在"。照"这一轮新建了它"记下来的话，`/undo` 撤这一步就是**删掉那份内容**，可
  删除区里已经没有了（rename 搬走了），那是唯一的一份。撤一次"恢复"的正确做法是把它
  搬回删除区，那需要同时给删除区那份拍快照（磁盘双倍），本批不做：**不记**比记错安全
  （`/undo` 因此不碰这一轮的恢复）。`fs_restore` 自己仍然可以再用 `fs_delete` 撤销。

备份保留策略（恢复链的完整定义，读代码前先看这一段）：
- ``fs_delete`` 之后，内容**只有一份**，就在 ``.feiyu-backup/_deleted/`` 里，附一条
  ``state=deleted`` 的 journal（原路径、删除区落点、``(dev, ino, size, mtime_ns)``、
  文件/目录/字节数）。
- ``fs_restore`` 把那一份搬回目的地：目录走一次 ``os.rename``；文件走「复制到 staging →
  排他提交到目的地 → 再删掉删除区那份」，任何时刻磁盘上都有一份完整内容。搬完后
  journal 标记 ``restored_at`` / ``restored_to``，**它作为审计记录保留**（不删日志），
  所以同一次删除不能恢复两次（``fs_delete_already_restored``）。删除区那份删不掉时
  如实留 ``backup_leftover`` 并在结果里说清楚。
- 本模块**没有**保留期清理/定时清理/容量淘汰：``_deleted`` 与 ``_deletes`` 只增不减，
  要腾空间由用户自己清理 ``.feiyu-backup``（与既有 ``.bak``/``_moved`` 备份同一策略）。

失败一律抛 :class:`ToolError`（带稳定原因码），由 ``ToolRegistry`` 统一翻成失败结果、
不可信信封、审计与活动行。本模块不 import Qt、不起线程、不 import 新依赖。
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import stat
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from . import tool_execution as tx
from .agent_tools import (
    FS_DIRECTORY_TIMEOUT_S,
    ToolError,
    ToolOutcome,
    ToolSpec,
)
from .agent_write import (
    _BACKUP_STAMP_FORMAT,
    BACKUP_DIR_NAME,
    authorize_write_tools,
    _atomic_write_bytes,
    _check_parts,
    _commit_new_file,
    _device_in_path,
    _device_name,
    _drop_published_target,
    _ensure_backup_root,
    _ensure_parent,
    _ensure_under,
    _identity,
    _invalid_absolute_path,
    _is_dir,
    _is_link_like,
    _is_protected,
    _norm,
    _outside_message,
    _quiet_unlink,
    _real,
    _rewind_boundary,
    _same_path,
    _token_matches,
    _within,
    _workspace_root,
    _write_lock_for,
    _write_locks,
    resolve_move_source,
)

log = logging.getLogger(__name__)

# ---------------------------------------------------------------- 上限与命名

#: 删除专用区（`.feiyu-backup/_deleted`）与它的 journal（`.feiyu-backup/_deletes`）。
#: 与写/移动的 `.bak` 链、`_moved` 原样备份、`_moves` 日志同级互不干扰。
DELETE_ZONE_DIR_NAME = "_deleted"
DELETE_JOURNAL_DIR_NAME = "_deletes"
#: 批量的 `operation_id` 账本（去重/重试的唯一依据）。
BATCH_LEDGER_DIR_NAME = "_ops"
BATCH_LEDGER_FILE_NAME = "ledger.json"
BATCH_LEDGER_VERSION = 1
#: 账本有界：只留最近这么多条（老的先丢，`operation_id` 用完即弃）。
BATCH_LEDGER_MAX_RECORDS = 400

#: 一次复制最多多少文件 / 目录 / 字节 / 多深。超限就**整批失败**（不复制一半）。
FS_COPY_MAX_FILES = 2000
FS_COPY_MAX_DIRS = 500
FS_COPY_MAX_BYTES = 256 * 1024 * 1024
FS_COPY_MAX_DEPTH = 24
#: 删除前的统计上限：只影响「报多少个」，不影响删除本身（移动目录与统计无关）。
FS_DELETE_SCAN_MAX_ENTRIES = 20000
FS_DELETE_SCAN_MAX_DEPTH = 64
#: 批量：一次最多 16 项（与 `fs_read_many` 的 16 个路径同一口径）。
FS_BATCH_MAX_OPS = 16
#: 批量里支持的四种操作（`operation_id` 之外唯一的动作字段）。
BATCH_OPS = ("mkdir", "copy", "delete", "restore")
#: 每种操作的必填键（与真实 handler 读的键一致；缺键在**执行前**整体拒绝）。
BATCH_REQUIRED_KEYS = {
    "mkdir": ("path",),
    "copy": ("source", "target"),
    "delete": ("path",),
    "restore": ("path",),
}

#: `operation_id` 的字符集：它是账本键，也是审计字段，绝不允许路径分隔符/`..`。
_OP_ID_RE = re.compile(r"^[A-Za-z0-9_.:\-]{1,64}$")

#: 摘要/文案里单个路径的最大字符数（不把整条长路径塞进一行）。
_SUMMARY_PATH_CHARS = 80


def _stamp() -> str:
    """UTC 时间戳（备份/日志/删除区命名共用一种格式）。测试按它钉「同名不覆盖」。"""
    return datetime.now(timezone.utc).strftime(_BACKUP_STAMP_FORMAT)


# ---------------------------------------------------------------- 路径解析

def _link_below(raw_target: Path, workspace: Path) -> Path | None:
    """从目标往工作区根走，返回第一个**存在且是链接**的组件（含 junction）。

    只走工作区根以下：``workspace`` 本身已经是 realpath（``_workspace_root``），它和
    它上面的目录是什么形态不归这里管。往上一路查到工作区根就停，所以正常路径不会因为
    「用户桌面是 OneDrive 联接」而整族操作被拒。

    这条判定必须发生在 realpath **之前**：链接一旦被解析，「路径上有链接」这个事实
    就消失了（指回工作区内部的链接尤其看不出来），而删除/复制跟随链接意味着动的不是
    用户点名的那个名字。
    """
    current = Path(os.path.abspath(str(raw_target)))
    for _step in range(64):
        if os.path.lexists(str(current)) and _is_link_like(current):
            return current
        if _norm(current) == _norm(workspace):
            return None
        parent = current.parent
        if parent == current:
            return None
        current = parent
    return None


def _resolve_inside(raw, workspace: Path) -> Path:
    """把模型给的路径解析成工作区内路径（**允许尚不存在**）。

    逐条拒绝（都是明确原因码，不做静默降级）：没给路径 / 非法文件名 / 设备名 /
    链接（符号链接与联接点）/ 工作区根本身 / 越界 / 备份区 / 系统保护区。
    """
    text = str(raw if raw is not None else "").strip().strip("\"'")
    if not text:
        raise ToolError("没有给出路径", code="fs_no_path")
    candidate = Path(os.path.expandvars(text)).expanduser()
    if candidate.is_absolute():
        _check_parts(candidate.parts[1:])
        raw_target = candidate
    else:
        _check_parts(candidate.parts)
        raw_target = workspace / candidate
    link = _link_below(raw_target, workspace)
    if link is not None:
        raise ToolError(
            f"路径上有链接（符号链接/目录联接）：{link.name}，这里不跟随链接",
            code="fs_link_escape",
        )
    target = _real(raw_target)
    if _device_name(target) or _device_in_path(target):
        raise ToolError("Windows 设备名不能当文件路径", code="fs_outside_workspace")
    if _invalid_absolute_path(target):
        raise ToolError("文件名/目录名不合法（尾点、尾空格或非法字符）", code="fs_invalid_name")
    if _norm(target) == _norm(workspace):
        raise ToolError("这是工作区目录本身，不能新建/删除/覆盖", code="fs_is_root")
    if not _within(target, workspace):
        raise ToolError(_outside_message(workspace), code="fs_outside_workspace")
    if _within(target, _real(workspace / BACKUP_DIR_NAME)):
        raise ToolError(
            "备份区（含删除区）不能直接操作：那里是恢复用的，不是工作区内容",
            code="fs_outside_workspace",
        )
    if _is_protected(target):
        raise ToolError("这是系统目录里的位置，不能操作", code="fs_outside_workspace")
    return target


def _require_absent(target: Path, message: str) -> None:
    """目标位置已有任何东西（含悬空链接）就失败：所有创建类操作的共同前置。"""
    if os.path.lexists(str(target)):
        raise ToolError(message, code="fs_target_exists")


# ---------------------------------------------------------------- 目录树扫描

@dataclass(frozen=True)
class _Scan:
    """一棵树的清单：文件 ``(相对路径, 字节数, mtime_ns)``、目录相对路径、链接数。"""

    files: tuple[tuple[str, int, int], ...] = ()
    dirs: tuple[str, ...] = ()
    links: int = 0
    size: int = 0
    truncated: bool = False


def _entry_link_like(info) -> bool:
    """一个 stat 结果是不是链接：POSIX 符号链接 + Windows 重解析点（junction）。"""
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_reparse_tag", 0))


def _scan_tree(root: Path, *, label: str, refuse_links: bool,
               max_files: int, max_dirs: int, max_bytes: int, max_depth: int,
               code_too_many: str, code_too_large: str, code_too_deep: str,
               code_failed: str, truncate_at_limit: bool = False) -> _Scan:
    """遍历一棵树（**不跟随链接**）；超限、读不了、特殊文件都抛明确原因码。

    链接的处理只有两种，都由 ``refuse_links`` 决定：复制拒绝整批（静默跳过会把不完整
    的副本说成成功），删除只计不跟（移动目录不需要读里面的东西，链接也就带不走）。

    排序固定为「广度优先 + 同层按名称」，所以同一棵树两次扫描逐字一致（与 K4 的
    ``fs_discovery`` 同一口径），不依赖文件系统的返回顺序。

    ``truncate_at_limit`` 是**删除**那一侧用的：复制撞上限必须整批失败（否则会交出
    一份不完整的副本），而删除只是"报多少个"，撞上限时停下来并置 ``truncated``，
    由调用方如实说"统计到上限"。删不掉一份 2 万条目的目录是可用性事故，不是安全边界。
    """
    files: list[tuple[str, int, int]] = []
    dirs: list[str] = []
    links = 0
    total = 0
    stack: list[tuple[Path, str, int]] = [(root, "", 0)]

    def _capped() -> _Scan:
        return _Scan(files=tuple(files), dirs=tuple(dirs), links=links,
                     size=total, truncated=True)

    while stack:
        # K5：遍历一棵大目录树是这里最长的循环之一，按目录查一次取消/预算。
        tx.checkpoint(f'扫描{label}时')
        path, rel, depth = stack.pop(0)
        try:
            with os.scandir(path) as iterator:
                entries = []
                for entry in iterator:
                    try:
                        info = entry.stat(follow_symlinks=False)
                    except OSError as exc:
                        raise ToolError(
                            f"读取{label}失败（{type(exc).__name__}）："
                            f"{f'{rel}/{entry.name}' if rel else entry.name}",
                            code=code_failed,
                        ) from exc
                    entries.append((entry.name, info))
        except OSError as exc:
            raise ToolError(
                f"读取{label}失败（{type(exc).__name__}）：{rel or path.name}",
                code=code_failed,
            ) from exc
        entries.sort(key=lambda item: item[0].lower())
        for name, info in entries:
            child_rel = f"{rel}/{name}" if rel else name
            if _entry_link_like(info):
                if refuse_links:
                    raise ToolError(
                        f"{label}里有链接（符号链接/目录联接）：{child_rel}，不跟随链接",
                        code="fs_link_escape",
                    )
                links += 1
                continue
            if stat.S_ISDIR(info.st_mode):
                if depth + 1 > max_depth:
                    if truncate_at_limit:
                        return _capped()
                    raise ToolError(
                        f"{label}太深（超过 {max_depth} 层）：{child_rel}", code=code_too_deep)
                if len(dirs) >= max_dirs:
                    if truncate_at_limit:
                        return _capped()
                    raise ToolError(
                        f"{label}里的目录超过 {max_dirs} 个上限", code=code_too_many)
                dirs.append(child_rel)
                stack.append((path / name, child_rel, depth + 1))
                continue
            if not stat.S_ISREG(info.st_mode):
                if truncate_at_limit:
                    continue  # 删除只需要"大概多少个"，特殊文件不参与统计
                raise ToolError(
                    f"{label}里有不是普通文件/目录的东西：{child_rel}", code=code_failed)
            if len(files) >= max_files:
                if truncate_at_limit:
                    return _capped()
                raise ToolError(
                    f"{label}里的文件超过 {max_files} 个上限", code=code_too_many)
            total += int(info.st_size)
            if total > max_bytes:
                if truncate_at_limit:
                    return _capped()
                raise ToolError(
                    f"{label}总字节超过 {max_bytes // (1024 * 1024) or 1} MB 上限",
                    code=code_too_large,
                )
            files.append((child_rel, int(info.st_size), int(info.st_mtime_ns)))
    return _Scan(files=tuple(files), dirs=tuple(dirs), links=links, size=total)


# ---------------------------------------------------------------- 复制原语

def _copy_file_bytes(source: Path, destination: Path) -> None:
    """流式复制一个文件（1 MB 缓冲，大文件不整份进内存）。

    刻意**不** fsync：目录复制是「staging 里写完 → 校验 → rename 发布」，正确性由
    校验与原子发布保证；逐文件 fsync 会让 100 个小文件的复制多付 100 次磁盘同步。
    """
    with open(source, "rb") as src, open(destination, "wb") as dst:
        shutil.copyfileobj(src, dst, 1024 * 1024)
        dst.flush()


def _stage_file(source: Path, dest_dir: Path, name: str) -> Path:
    """把 ``source`` 复制到 ``dest_dir`` 下的临时文件；失败清理临时文件。"""
    dest_dir.mkdir(parents=True, exist_ok=True)
    handle, temp_name = tempfile.mkstemp(prefix=f".{name}.", suffix=".tmp", dir=str(dest_dir))
    os.close(handle)
    staged = Path(temp_name)
    try:
        _copy_file_bytes(source, staged)
    except BaseException:
        _quiet_unlink(staged)
        raise
    return staged


def _copy_tree(source_root: Path, staging_root: Path, scan: _Scan) -> None:
    """按清单把 ``source_root`` 复制进 ``staging_root``，每个文件复制前后各核一次源身份。

    逐文件复核源的原因：扫描→复制之间源被改写时，复制出来的东西既不是旧内容也不是
    新内容的一部分。宁可整批回滚并如实说「复制期间源变了」，也不给出一个混合版本。
    """
    for rel in scan.dirs:
        try:
            (staging_root / rel).mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise ToolError(f"复制时建目录失败（{type(exc).__name__}）：{rel}",
                            code="fs_copy_failed") from exc
    for rel, size, mtime_ns in scan.files:
        # K5：取消/超时之后不再复制下一个文件（staging 会被整批丢掉，不会留下半成品）。
        tx.checkpoint('复制下一个文件之前')
        source = source_root / rel if rel else source_root
        destination = staging_root / rel if rel else staging_root
        try:
            before = os.lstat(str(source))
        except OSError as exc:
            raise ToolError(f"复制时源文件不见了（{type(exc).__name__}）：{rel}",
                            code="fs_copy_source_changed") from exc
        if (int(before.st_size), int(before.st_mtime_ns)) != (size, mtime_ns):
            raise ToolError(
                f"复制期间源文件被改动过（{rel or source.name}），已撤销这次复制",
                code="fs_copy_source_changed")
        try:
            _copy_file_bytes(source, destination)
        except OSError as exc:
            raise ToolError(f"复制失败（{type(exc).__name__}）：{rel or source.name}",
                            code="fs_copy_failed") from exc
        try:
            after = os.lstat(str(source))
        except OSError as exc:
            raise ToolError(f"复制期间源文件不见了（{type(exc).__name__}）：{rel}",
                            code="fs_copy_source_changed") from exc
        if (int(after.st_size), int(after.st_mtime_ns)) != (size, mtime_ns):
            raise ToolError(
                f"复制期间源文件被改动过（{rel or source.name}），已撤销这次复制",
                code="fs_copy_source_changed")


def _verify_tree(staging_root: Path, scan: _Scan) -> None:
    """校验复制结果：文件数、目录清单、每个文件的字节数都必须与源清单一致。"""
    staged = _scan_tree(
        staging_root,
        label="复制结果",
        refuse_links=True,
        max_files=max(len(scan.files) + 1, 1),
        max_dirs=max(len(scan.dirs) + 1, 1),
        max_bytes=max(scan.size + 1, 1),
        max_depth=FS_COPY_MAX_DEPTH,
        code_too_many="fs_copy_mismatch",
        code_too_large="fs_copy_mismatch",
        code_too_deep="fs_copy_mismatch",
        code_failed="fs_copy_mismatch",
    )
    if len(staged.files) != len(scan.files) or sorted(staged.dirs) != sorted(scan.dirs):
        raise ToolError(
            f"复制出来的文件和源对不上（源 {len(scan.files)} 个文件 / "
            f"{len(scan.dirs)} 个目录，复制出 {len(staged.files)} 个文件 / "
            f"{len(staged.dirs)} 个目录），已撤销这次复制",
            code="fs_copy_mismatch",
        )
    staged_sizes = {rel: size for rel, size, _mtime in staged.files}
    for rel, size, _mtime in scan.files:
        if staged_sizes.get(rel) != size:
            raise ToolError(
                f"复制出来的内容对不上（{rel or '文件'}：源 {size} 字节，"
                f"复制出 {staged_sizes.get(rel)} 字节），已撤销这次复制",
                code="fs_copy_mismatch",
            )
    if staged.size != scan.size:
        raise ToolError(
            f"复制出来的总字节对不上（源 {scan.size} 字节，复制出 {staged.size} 字节），"
            "已撤销这次复制",
            code="fs_copy_mismatch",
        )


def _drop_staging(staging: Path) -> bool:
    """删掉本事务的 staging 目录；返回**是否真的清干净了**（清理失败不许静默）。"""
    if not os.path.lexists(str(staging)):
        return True  # 已经被发布走了（rename 成功）：不是"没清干净"
    try:
        shutil.rmtree(str(staging))
    except OSError as exc:
        log.warning("复制中间目录清理失败：%s (%s)", staging, type(exc).__name__)
        return not os.path.lexists(str(staging))
    return True


def _publish_directory(staging: Path, target: Path) -> tuple[int, int, int, int]:
    """把 staging 目录 rename 成 target（同卷原子），并核对落地的是本事务那一份。

    ``os.rename`` 对目录不是「不存在才创建」：POSIX 上目标若是**空目录**会被静默替换，
    Windows 上会失败。所以发布前后各一道：发布前在锁内查一次 ``lexists``，发布后核对
    目标 inode 仍是 staging 的 inode。真被别人抢先替换时本事务如实失败（那已经不是
    我们的东西，删它等于删别人的内容）。
    """
    info = os.lstat(str(staging))
    token = _identity(info)
    _require_absent(target, "目标位置已经有东西了（复制不覆盖）")
    # 回合回退的边界包住"发布"这一下：目录复制不经过 `_commit_new_file`（那条路只
    # 认单个文件），少了它 `/undo` 就撤不掉一份复制出来的目录。
    with _rewind_boundary(target):
        try:
            os.rename(str(staging), str(target))
        except OSError as exc:
            if os.path.lexists(str(target)):
                raise ToolError("目标位置已经有东西了（复制不覆盖）",
                                code="fs_target_exists") from exc
            raise ToolError(
                f"发布复制结果失败（{type(exc).__name__}），已撤销这次复制",
                code="fs_copy_failed") from exc
        try:
            landed = os.lstat(str(target))
        except OSError as exc:
            raise ToolError(
                f"复制结果发布后读不到（{type(exc).__name__}），请确认 {target.name} 里是什么",
                code="fs_copy_failed") from exc
        if not _token_matches(landed, token):
            raise ToolError(
                "目标在发布之后被别的写入换掉了（不是本事务复制的那一份），本事务没有删别人的"
                f"文件；{target.name} 现在放的是别人的内容，请确认后重试",
                code="fs_target_replaced")
    return token


# ---------------------------------------------------------------- fs_mkdir

def fs_mkdir(args: dict, root=None) -> ToolOutcome:
    """在工作区内新建目录（可递归）；已存在/越界/链接/根本身一律明确失败。"""
    workspace = _workspace_root(root)
    target = _resolve_inside(args.get("path"), workspace)
    status = (f"📁 正在新建目录：{target.name}",)
    if os.path.lexists(str(target)):
        if _is_dir(target):
            raise ToolError(f"目录已经存在了：{target.name}（不覆盖、不重复创建）",
                            code="fs_exists")
        raise ToolError(f"那里已经有一个文件了，不能当目录：{target.name}", code="fs_exists")
    # 会新建几层：从目标往上找到第一个已存在的祖先（那就是要报告的层数）。
    pending: list[Path] = []
    current = target
    while _norm(current) != _norm(workspace):
        if os.path.lexists(str(current)):
            break
        pending.append(current)
        parent = current.parent
        if parent == current:
            break
        current = parent
    if _norm(current) != _norm(workspace) and not _is_dir(current):
        raise ToolError(
            f"路径中间那一级是文件（{current.name}），建不了目录", code="fs_not_directory")
    created = len(pending)
    # 回合回退的边界包住**最外层新建的那一级**：撤"新建"要删掉整条新建链，只拍目标
    # 那一级会把中间那几层留在盘上（`mkdir(parents=True)` 建的是 `pending` 整条）。
    created_root = pending[-1] if pending else target
    with _rewind_boundary(created_root):
        try:
            target.mkdir(parents=True, exist_ok=False)
        except FileExistsError:
            raise ToolError(f"目录已经存在了：{target.name}（不覆盖、不重复创建）",
                            code="fs_exists") from None
        except NotADirectoryError:
            raise ToolError("路径中间有一级是文件，建不了目录", code="fs_not_directory") from None
        except OSError as exc:
            raise ToolError(f"新建目录失败（{type(exc).__name__}）",
                            code="fs_write_failed") from exc
    created_target = _real(target)
    if not _within(created_target, workspace) or _norm(created_target) == _norm(workspace):
        raise ToolError(_outside_message(workspace), code="fs_outside_workspace")
    link = _link_below(target, workspace)
    if link is not None:
        raise ToolError(
            f"新建出来的路径上有链接：{link.name}，这里不跟随链接", code="fs_link_escape")
    body = f"已新建目录：{created_target}\n新建 {created} 层目录（上级目录按需创建）"
    return ToolOutcome(body, True, status, detail=f"新建 {created} 个目录")


# ---------------------------------------------------------------- fs_copy

def _copy_source(raw_source, workspace: Path, roots) -> Path:
    """解析复制源：工作区 ∪ 只读根，普通文件或目录，链接一律拒绝。"""
    text = str(raw_source if raw_source is not None else "").strip().strip("\"'")
    # 目录写法（尾部分隔符）在复制里是合法的：与 fs_move 不同，这里源可以是目录。
    stripped = text.rstrip("/\\")
    if stripped:
        text = stripped
    try:
        return resolve_move_source(text, workspace, roots)
    except ToolError as exc:
        if exc.code == "fs_move_link":
            raise ToolError(
                "这是一个链接（符号链接/目录联接），复制不跟随链接",
                code="fs_link_escape") from exc
        raise


def fs_copy(args: dict, root=None, roots=()) -> ToolOutcome:
    """把文件或目录复制到工作区内：不覆盖、不跟随链接、目录 staging + 校验 + 原子发布。"""
    workspace = _workspace_root(root)
    source = _copy_source(args.get("source"), workspace, roots)
    target = _resolve_inside(args.get("target"), workspace)
    status = (f"🔁 正在复制：{source.name} → {target.name}",)
    if not os.path.lexists(str(source)):
        raise ToolError("源文件不存在", code="fs_not_found")
    if _is_link_like(source):
        raise ToolError("这是一个链接（符号链接/目录联接），复制不跟随链接",
                        code="fs_link_escape")
    if _same_path(source, target):
        raise ToolError("源和目标是同一个位置，不用复制", code="fs_same_path")
    if _within(target, source):
        raise ToolError("目标不能放在源目录里面（会无限复制自己）", code="fs_same_path")
    _require_absent(target, "目标位置已经有东西了（复制不覆盖）")
    _ensure_parent(target, workspace)
    # 源与目标两把锁一起持：复制期间同进程的写面不许改源，也不许有人抢目标名字。
    with _write_locks(source, target):
        _require_absent(target, "目标位置已经有东西了（复制不覆盖）")
        try:
            info = os.lstat(str(source))
        except OSError as exc:
            raise ToolError(f"读取源文件失败（{type(exc).__name__}）",
                            code="fs_not_found") from exc
        if _entry_link_like(info):
            raise ToolError("这是一个链接（符号链接/目录联接），复制不跟随链接",
                            code="fs_link_escape")
        if stat.S_ISDIR(info.st_mode):
            return _copy_directory(source, target, workspace, status)
        if not stat.S_ISREG(info.st_mode):
            raise ToolError("这不是普通文件或目录，不能复制", code="fs_copy_not_file")
        return _copy_single_file(source, target, info, status)


def _copy_single_file(source: Path, target: Path, info, status) -> ToolOutcome:
    size = int(info.st_size)
    if size > FS_COPY_MAX_BYTES:
        raise ToolError(
            f"文件超过 {FS_COPY_MAX_BYTES // (1024 * 1024)} MB 上限，没有复制",
            code="fs_copy_too_large")
    try:
        staged = _stage_file(source, target.parent, target.name)
    except OSError as exc:
        raise ToolError(f"复制失败（{type(exc).__name__}），源文件没有动",
                        code="fs_copy_failed") from exc
    # K5：**任何未完成的收尾都不许留下 staging**——包括取消/超时（它们从检查点抛出，
    # 既不是 OSError 也不该被下面的分支漏掉）。发布成功之后 staging 已被改名，这里是空操作。
    published = False
    try:
        try:
            copied = int(staged.stat().st_size)
        except OSError as exc:
            raise ToolError(f"复制失败（{type(exc).__name__}），源文件没有动",
                            code="fs_copy_failed") from exc
        if copied != size:
            raise ToolError(
                f"复制出来的字节数和源不一致（源 {size} 字节，复制出 {copied} 字节），"
                "已撤销这次复制", code="fs_copy_mismatch")
        # 发布是原子的——进去之后不再理会取消；所以**发布之前**是最后一个检查点。
        tx.checkpoint('发布复制结果之前')
        try:
            token = _commit_new_file(staged, target)
        except FileExistsError:
            raise ToolError("目标位置已经有东西了（复制不覆盖）",
                            code="fs_target_exists") from None
        except OSError as exc:
            raise ToolError(f"发布复制结果失败（{type(exc).__name__}），已撤销这次复制",
                            code="fs_copy_failed") from exc
        published = True
        try:
            landed = os.lstat(str(target))
        except OSError:
            landed = None
        if landed is None or not _token_matches(landed, token):
            _drop_published_target(target, token)
            raise ToolError(
                "目标在发布之后被别的写入换掉了（不是本事务复制的那一份），本事务没有删别人的"
                f"文件；{target.name} 现在放的是别人的内容，请确认后重试",
                code="fs_target_replaced")
        try:
            after = os.lstat(str(source))
        except OSError:
            after = None
        if after is None or (int(after.st_size), int(after.st_mtime_ns)) != (
                int(info.st_size), int(info.st_mtime_ns)):
            removed, _verdict = _drop_published_target(target, token)
            tail = "" if removed else f"；{target} 留了一份本事务复制的内容，请确认后删除"
            raise ToolError(
                f"复制期间源文件被改动过（{source.name}），已撤销这次复制{tail}",
                code="fs_copy_source_changed")
        body = (
            f"已复制：{source}\n→ {target}\n"
            f"1 个文件、0 个目录、共 {size} 字节（源文件原样保留）"
        )
        return ToolOutcome(body, True, status,
                           detail=f"复制 1 个文件 · 0 个目录 · {size} 字节")
    except BaseException:
        if not published:
            _quiet_unlink(staged)
        raise


def _copy_directory(source: Path, target: Path, workspace: Path, status) -> ToolOutcome:
    scan = _scan_tree(
        source,
        label="源目录",
        refuse_links=True,
        max_files=FS_COPY_MAX_FILES,
        max_dirs=FS_COPY_MAX_DIRS,
        max_bytes=FS_COPY_MAX_BYTES,
        max_depth=FS_COPY_MAX_DEPTH,
        code_too_many="fs_copy_too_many",
        code_too_large="fs_copy_too_large",
        code_too_deep="fs_copy_too_deep",
        code_failed="fs_copy_failed",
    )
    if scan.links:
        raise ToolError("源目录里有链接（符号链接/目录联接），复制不跟随链接",
                        code="fs_link_escape")
    try:
        staging = Path(tempfile.mkdtemp(
            prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent)))
    except OSError as exc:
        raise ToolError(f"复制中间目录建不出来（{type(exc).__name__}）",
                        code="fs_copy_failed") from exc
    try:
        _copy_tree(source, staging, scan)
        _verify_tree(staging, scan)
        # 发布是原子的：进去之后就不再看取消（半截发布比"多做一步"危险得多）。
        tx.checkpoint('发布复制结果之前')
        _publish_directory(staging, target)
    except BaseException:
        cleaned = _drop_staging(staging)
        if not cleaned:
            log.warning("复制失败且中间目录没清干净：%s", staging)
        raise
    files = len(scan.files)
    # 目录数**含被复制的目录自身**：用户问"复制了几个目录"，答案是"这份目录 + 里面的
    # 2 个"，只说 2 会让人以为顶层目录没算进去。（子目录数与校验口径一致，仅在展示上 +1。）
    dirs = len(scan.dirs) + 1
    body = (
        f"已复制：{source}\n→ {target}\n"
        f"{files} 个文件、{dirs} 个目录、共 {scan.size} 字节（源文件原样保留）"
    )
    return ToolOutcome(body, True, status,
                       detail=f"复制 {files} 个文件 · {dirs} 个目录 · {scan.size} 字节")


# ---------------------------------------------------------------- 删除区 / journal

def _delete_zone(workspace: Path, *, create: bool) -> Path | None:
    """``<工作区>/.feiyu-backup/_deleted``：受控删除的唯一落点。"""
    backup_raw = workspace / BACKUP_DIR_NAME
    if not create:
        if not _is_dir(backup_raw) or _is_link_like(backup_raw):
            return None
        base = backup_raw / DELETE_ZONE_DIR_NAME
        if not _is_dir(base) or _is_link_like(base):
            return None
        real_base = _real(base)
        if not _within(real_base, backup_raw) or not _within(real_base, workspace):
            return None
        return real_base
    backup = _ensure_backup_root(workspace)
    return _ensure_under(backup, backup / DELETE_ZONE_DIR_NAME, "删除区")


def _delete_journal_root(workspace: Path) -> Path:
    backup = _ensure_backup_root(workspace)
    return _ensure_under(backup, backup / DELETE_JOURNAL_DIR_NAME, "删除日志区")


def _journal_key(path) -> str:
    return hashlib.sha256(_norm(str(path)).encode("utf-8")).hexdigest()[:16]


def _journal_dir(workspace: Path, original: Path, *, create: bool) -> Path | None:
    if not create:
        if not _is_dir(workspace / BACKUP_DIR_NAME):
            return None
        base = workspace / BACKUP_DIR_NAME / DELETE_JOURNAL_DIR_NAME
        if not _is_dir(base) or _is_link_like(base):
            return None
        real_base = _real(base)
        if not _within(real_base, workspace / BACKUP_DIR_NAME):
            return None
        bucket = real_base / _journal_key(original)
        if not _is_dir(bucket) or _is_link_like(bucket):
            return None
        return bucket
    base = _delete_journal_root(workspace)
    return _ensure_under(base, base / _journal_key(original), "删除日志目录")


def _write_journal(workspace: Path, entry: dict) -> Path:
    bucket = _journal_dir(workspace, Path(str(entry.get("path") or "")), create=True)
    stamp = _stamp()
    candidate = bucket / f"delete-{stamp}.json"
    counter = 0
    while os.path.lexists(str(candidate)):
        counter += 1
        candidate = bucket / f"delete-{stamp}-{counter}.json"
    try:
        _atomic_write_bytes(
            candidate, json.dumps(entry, ensure_ascii=False, indent=2).encode("utf-8"))
    except OSError as exc:
        raise ToolError(f"写删除日志失败（{type(exc).__name__}），没有删除任何东西",
                        code="fs_write_failed") from exc
    return candidate


def _read_journal(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and data.get("kind") == "delete" else None


def _mark_journal(path: Path, **fields) -> None:
    entry = _read_journal(path)
    if entry is None:
        return
    entry.update(fields)
    try:
        _atomic_write_bytes(
            path, json.dumps(entry, ensure_ascii=False, indent=2).encode("utf-8"))
    except OSError:
        # 标记失败不改判结果（删除/恢复已经完成）：如实留日志而不把成功说成失败。
        log.warning("删除日志标记失败（结果已生效）：%s", path)


def _iter_journals(workspace: Path, original: Path) -> list[tuple[Path, dict]]:
    bucket = _journal_dir(workspace, original, create=False)
    if bucket is None:
        return []
    out: list[tuple[Path, dict]] = []
    try:
        entries = sorted(bucket.glob("delete-*.json"))
    except OSError:
        return out
    for path in entries:
        if _is_link_like(path) or not path.is_file():
            continue
        entry = _read_journal(path)
        if entry is None or not _same_path(entry.get("path") or "", original):
            continue
        out.append((path, entry))
    return out


def _journal_state(entry: dict) -> str:
    """journal 的有效状态：``deleted`` / ``restored`` / 其它（pending/failed/rolled_back）。"""
    if entry.get("restored_at"):
        return "restored"
    state = str(entry.get("state") or "")
    if state == "deleted":
        return "deleted"
    if state in ("failed", "rolled_back"):
        return state
    # pending：日志写完、rename 还没复核。用它自己的路径事实判定（崩溃恢复）。
    original = Path(str(entry.get("path") or ""))
    moved = Path(str(entry.get("deleted_to") or ""))
    if str(entry.get("deleted_to") or "") and not os.path.lexists(str(original)) \
            and os.path.lexists(str(moved)):
        return "deleted"
    return "pending"


def _live_delete_journal(workspace: Path, original: Path) -> tuple[Path, dict] | None:
    """该原路径**仍在删除区里**的最新一条删除日志（恢复的唯一入口）。"""
    found: tuple[Path, dict] | None = None
    for path, entry in _iter_journals(workspace, original):
        if _journal_state(entry) != "deleted":
            continue
        found = (path, entry)  # 文件名按 UTC 时间戳排序，后者更新
    return found


def _restored_delete_journal(workspace: Path, original: Path) -> bool:
    return any(_journal_state(entry) == "restored"
               for _path, entry in _iter_journals(workspace, original))


def _deleted_destination(workspace: Path, target: Path) -> Path:
    """删除区里的落点：保原相对路径 + 时间戳，冲突就换名（**绝不覆盖**已有备份）。"""
    zone = _delete_zone(workspace, create=True)
    try:
        relative = target.relative_to(workspace)
    except ValueError:
        relative = Path(target.name)
    base = zone / relative
    try:
        base.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise ToolError(f"建删除区目录失败（{type(exc).__name__}）",
                        code="fs_write_failed") from exc
    real_parent = _real(base.parent)
    if not _within(real_parent, zone):
        raise ToolError("删除区被链接带出了备份区，已拒绝", code="fs_outside_workspace")
    stamp = _stamp()
    candidate = base.with_name(f"{base.name}.{stamp}.del")
    counter = 0
    while os.path.lexists(str(candidate)):
        counter += 1
        candidate = base.with_name(f"{base.name}.{stamp}-{counter}.del")
    return candidate


# ---------------------------------------------------------------- fs_delete

def fs_delete(args: dict, root=None) -> ToolOutcome:
    """把文件或目录移进工作区的删除专用区（可恢复），绝不永久删除。"""
    workspace = _workspace_root(root)
    target = _resolve_inside(args.get("path"), workspace)
    status = (f"🗑️ 正在移入删除区：{target.name}",)
    if not os.path.lexists(str(target)):
        raise ToolError("这个位置没有东西可删", code="fs_not_found")
    if _is_link_like(target):
        raise ToolError("这是一个链接（符号链接/目录联接），删除不跟随链接",
                        code="fs_link_escape")
    with _write_locks(target):
        if not os.path.lexists(str(target)):
            raise ToolError("这个位置没有东西可删", code="fs_not_found")
        try:
            info = os.lstat(str(target))
        except OSError as exc:
            raise ToolError(f"读取要删的东西失败（{type(exc).__name__}）",
                            code="fs_not_found") from exc
        if _entry_link_like(info):
            raise ToolError("这是一个链接（符号链接/目录联接），删除不跟随链接",
                            code="fs_link_escape")
        is_dir = stat.S_ISDIR(info.st_mode)
        if is_dir:
            scan = _scan_tree(
                target,
                label="要删的目录",
                refuse_links=False,
                max_files=FS_DELETE_SCAN_MAX_ENTRIES,
                max_dirs=FS_DELETE_SCAN_MAX_ENTRIES,
                max_bytes=1 << 62,
                max_depth=FS_DELETE_SCAN_MAX_DEPTH,
                code_too_many="fs_delete_too_many",
                code_too_large="fs_delete_too_many",
                code_too_deep="fs_delete_too_many",
                code_failed="fs_delete_scan_failed",
                truncate_at_limit=True,
            )
            files, dirs, size = len(scan.files), len(scan.dirs) + 1, scan.size
            counted_note = (
                f"（统计到 {FS_DELETE_SCAN_MAX_ENTRIES} 条上限，实际可能更多）"
                if scan.truncated else ""
            )
            if scan.links:
                counted_note += f"（其中 {scan.links} 个链接没有跟随）"
        elif stat.S_ISREG(info.st_mode):
            files, dirs, size = 1, 0, int(info.st_size)
            counted_note = ""
        else:
            raise ToolError("这不是普通文件或目录，不能删除", code="fs_delete_not_file")
        identity = _identity(info)
        destination = _deleted_destination(workspace, target)
        journal = _write_journal(workspace, {
            "kind": "delete",
            "version": 1,
            "state": "pending",
            "created_at": _stamp(),
            "path": str(target),
            "deleted_to": str(destination),
            "is_dir": bool(is_dir),
            "files": files,
            "dirs": dirs,
            "bytes": size,
            "identity": list(identity),
        })
        # 回合回退的边界包住"搬走 + 核对 + 回滚"整段：改前副本必须在 rename 之前拍好
        # （这是这一轮对 target 的最后一笔改动），改后状态必须是**最终**状态——核对
        # 失败又搬回来时，账本上这一项要如实记成"等于没动过"。
        with _rewind_boundary(target):
            try:
                os.rename(str(target), str(destination))
            except OSError as exc:
                _mark_journal(journal, state="failed", failure=type(exc).__name__)
                raise ToolError(
                    f"移到删除区失败（{type(exc).__name__}），原文件没有动",
                    code="fs_delete_failed") from exc
            moved_info = None
            try:
                moved_info = os.lstat(str(destination))
            except OSError:
                moved_info = None
            verified = (not os.path.lexists(str(target))
                        and moved_info is not None
                        and _token_matches(moved_info, identity))
            if not verified:
                rolled = False
                if moved_info is not None and not os.path.lexists(str(target)):
                    try:
                        os.rename(str(destination), str(target))
                        rolled = True
                    except OSError:
                        rolled = False
                _mark_journal(journal, state="rolled_back", rollback_reason="verify_failed")
                if rolled:
                    raise ToolError(
                        "删除没有完成：搬进删除区之后核对不上，已经把原文件搬回原处",
                        code="fs_delete_verify_failed")
                raise ToolError(
                    f"删除没有完成：{target} 已不在原处，删除区里的那份核对不上，请手动确认",
                    code="fs_delete_verify_failed")
            _mark_journal(journal, state="deleted")
    body = (
        f"已移入删除区：{target}\n→ {destination}\n"
        f"{files} 个文件、{dirs} 个目录、共 {size} 字节{counted_note}；"
        f"不是永久删除，对 {target} 调 fs_restore 可以搬回原处（或指定新位置）"
    )
    return ToolOutcome(body, True, status,
                       detail=f"已移入删除区：{files} 个文件 · {dirs} 个目录")


# ---------------------------------------------------------------- fs_restore

def fs_restore(args: dict, root=None) -> ToolOutcome:
    """按删除 journal 把项目搬回原位置或指定新位置；原位置有内容就拒绝覆盖。"""
    workspace = _workspace_root(root)
    original = _resolve_inside(args.get("path"), workspace)
    raw_to = args.get("to")
    destination = original if raw_to is None or not str(raw_to).strip() else _resolve_inside(
        raw_to, workspace)
    status = (f"↩️ 正在恢复：{destination.name}",)
    if _live_delete_journal(workspace, original) is None:
        if _restored_delete_journal(workspace, original):
            raise ToolError("这次删除已经恢复过了，不能重复恢复",
                            code="fs_delete_already_restored")
        raise ToolError(
            "这个路径没有删除记录（只有被 fs_delete 移进删除区的东西才能恢复）",
            code="fs_no_delete_journal")
    # 目标位置可能在取锁期间被人占住：锁内再查一次。
    with _write_locks(original, destination):
        found = _live_delete_journal(workspace, original)
        if found is None:
            if _restored_delete_journal(workspace, original):
                raise ToolError("这次删除已经恢复过了，不能重复恢复",
                                code="fs_delete_already_restored")
            raise ToolError("这个路径没有删除记录", code="fs_no_delete_journal")
        journal, entry = found
        return _restore_under_lock(workspace, journal, entry, original, destination, status)


def _restore_under_lock(workspace: Path, journal: Path, entry: dict, original: Path,
                        destination: Path, status) -> ToolOutcome:
    raw_deleted_to = str(entry.get("deleted_to") or "")
    if not raw_deleted_to:
        raise ToolError("删除记录里没有删除区位置，无法恢复", code="fs_delete_journal_invalid")
    deleted_to = Path(raw_deleted_to)
    if not _within(_real(deleted_to), _real(workspace / BACKUP_DIR_NAME)):
        raise ToolError("删除记录里的位置不在备份区里，无法恢复", code="fs_outside_workspace")
    if not os.path.lexists(str(deleted_to)):
        raise ToolError("删除区里的那份已经不在了，无法恢复", code="fs_delete_backup_missing")
    if _is_link_like(deleted_to):
        raise ToolError("删除区里的那份变成了链接，恢复不跟随链接", code="fs_link_escape")
    recorded = entry.get("identity")
    if not (isinstance(recorded, list) and len(recorded) == 4):
        raise ToolError("删除记录缺少身份信息，无法确认删除区里那份是不是原件，恢复已取消",
                        code="fs_delete_journal_invalid")
    identity = tuple(int(item) for item in recorded)
    try:
        actual = os.lstat(str(deleted_to))
    except OSError as exc:
        raise ToolError(f"读取删除区内容失败（{type(exc).__name__}）",
                        code="fs_delete_backup_missing") from exc
    if not _token_matches(actual, identity):
        raise ToolError(
            "删除区里那份已经不是当初那一个了（身份不符），恢复已取消",
            code="fs_delete_backup_changed")
    _require_absent(destination, "目标位置已经有内容了，不覆盖（先挪开它再恢复）")
    _ensure_parent(destination, workspace)
    is_dir = bool(entry.get("is_dir"))
    files = int(entry.get("files") or 0)
    dirs = int(entry.get("dirs") or 0)
    size = int(entry.get("bytes") or 0)
    leftover_note = ""
    if is_dir:
        try:
            os.rename(str(deleted_to), str(destination))
        except OSError as exc:
            if os.path.lexists(str(destination)):
                raise ToolError("目标位置已经有内容了，不覆盖（先挪开它再恢复）",
                                code="fs_target_exists") from exc
            raise ToolError(f"恢复失败（{type(exc).__name__}），删除区里的那份没有动",
                            code="fs_restore_failed") from exc
        try:
            landed = os.lstat(str(destination))
        except OSError as exc:
            raise ToolError(f"恢复之后读不到目标（{type(exc).__name__}）",
                            code="fs_restore_verify_failed") from exc
        if not _token_matches(landed, identity):
            rolled = False
            try:
                if not os.path.lexists(str(deleted_to)):
                    os.rename(str(destination), str(deleted_to))
                    rolled = True
            except OSError:
                rolled = False
            tail = "删除区里的那份已经搬回原处" if rolled else (
                f"两边都可能留了内容，请手动确认：{destination} / {deleted_to}")
            raise ToolError(
                f"恢复之后目标位置上的东西不是原件（身份不符），{tail}",
                code="fs_restore_verify_failed")
    else:
        try:
            staged = _stage_file(deleted_to, destination.parent, destination.name)
        except OSError as exc:
            raise ToolError(f"恢复失败（{type(exc).__name__}），删除区里的那份没有动",
                            code="fs_restore_failed") from exc
        try:
            staged_size = int(staged.stat().st_size)
        except OSError as exc:
            _quiet_unlink(staged)
            raise ToolError(f"恢复失败（{type(exc).__name__}）",
                            code="fs_restore_failed") from exc
        if recorded and staged_size != identity[2]:
            _quiet_unlink(staged)
            raise ToolError("删除区里那份的字节数和记录不一致，恢复已取消",
                            code="fs_delete_backup_changed")
        try:
            token = _commit_new_file(staged, destination)
        except FileExistsError:
            raise ToolError("目标位置已经有内容了，不覆盖（先挪开它再恢复）",
                            code="fs_target_exists") from None
        except OSError as exc:
            raise ToolError(f"恢复失败（{type(exc).__name__}），删除区里的那份没有动",
                            code="fs_restore_failed") from exc
        landed = None
        try:
            landed = os.lstat(str(destination))
        except OSError:
            landed = None
        if landed is None or not _token_matches(landed, token):
            _drop_published_target(destination, token)
            raise ToolError(
                "恢复之后目标位置被别的写入换掉了，本事务没有删别人的文件，恢复已取消",
                code="fs_restore_verify_failed")
        # 文件恢复是「先发布一份完整副本，再删删除区那份」：任何时刻磁盘上都有一份。
        removed, _verdict = _drop_published_target(deleted_to, identity)
        if not removed:
            leftover_note = (
                f"\n删除区里还留了一份（没能删掉）：{deleted_to}，确认后可以手动清理")
    _mark_journal(journal, restored_at=_stamp(), restored_to=str(destination),
                  backup_leftover=bool(leftover_note))
    body = (
        f"已恢复：{deleted_to}\n→ {destination}\n"
        f"{files} 个文件、{dirs} 个目录、共 {size} 字节；删除日志已标记为已恢复{leftover_note}"
    )
    return ToolOutcome(body, True, status,
                       detail=f"恢复 {files} 个文件 · {dirs} 个目录")


# ---------------------------------------------------------------- fs_batch

def batch_ledger_path(workspace) -> Path:
    """批量去重账本的位置（只算路径，不建目录：读侧不该有副作用）。"""
    return Path(workspace) / BACKUP_DIR_NAME / BATCH_LEDGER_DIR_NAME / BATCH_LEDGER_FILE_NAME


def _read_ledger(workspace: Path) -> dict:
    path = batch_ledger_path(workspace)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict) or data.get("version") != BATCH_LEDGER_VERSION:
        return {}
    records = data.get("operations")
    if not isinstance(records, dict):
        return {}
    return {str(key): value for key, value in records.items() if isinstance(value, dict)}


def _write_ledger(workspace: Path, records: dict) -> None:
    ops = dict(records)
    while len(ops) > max(1, int(BATCH_LEDGER_MAX_RECORDS)):
        ops.pop(next(iter(ops)))  # 账本按插入顺序，最老的先丢（有界，不悄悄膨胀）
    payload = json.dumps(
        {"version": BATCH_LEDGER_VERSION, "operations": ops},
        ensure_ascii=False, indent=2,
    ).encode("utf-8")
    path = batch_ledger_path(workspace)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        _atomic_write_bytes(path, payload)
    except OSError as exc:
        raise ToolError(f"批量账本写不进去（{type(exc).__name__}）",
                        code="fs_write_failed") from exc


def _operation_fingerprint(op: str, item: dict) -> str:
    raw = json.dumps(
        {"op": op, **{key: value for key, value in item.items()
                      if key not in ("operation_id", "op")}},
        ensure_ascii=False, sort_keys=True, default=str,
    ).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:32]


def _short(value) -> str:
    text = " ".join(str(value if value is not None else "").split())
    return text if len(text) <= _SUMMARY_PATH_CHARS else text[:_SUMMARY_PATH_CHARS] + "…"


def _operation_summary(op: str, item: dict) -> str:
    if op == "copy":
        return f"copy {_short(item.get('source'))} → {_short(item.get('target'))}"
    if op == "restore" and item.get("to"):
        return f"restore {_short(item.get('path'))} → {_short(item.get('to'))}"
    return f"{op} {_short(item.get('path'))}"


def _dispatch_batch_op(workspace: Path, roots, op: str, item: dict) -> ToolOutcome:
    if op == "mkdir":
        return fs_mkdir(item, workspace)
    if op == "copy":
        return fs_copy(item, workspace, roots)
    if op == "delete":
        return fs_delete(item, workspace)
    return fs_restore(item, workspace)


def _run_batch_op(workspace: Path, roots, op_id: str, op: str, item: dict) -> dict:
    """执行一项：查账本 → 执行 → 记账。**整段持有账本锁**，同进程/重试不会重复执行。"""
    summary = _operation_summary(op, item)
    fingerprint = _operation_fingerprint(op, item)
    with _write_lock_for(batch_ledger_path(workspace)):
        records = _read_ledger(workspace)
        previous = records.get(op_id)
        if previous is not None and str(previous.get("status") or "") == "ok":
            # 成功过就不再执行：重复执行会覆盖别人后来对这个位置做的事。
            return {
                "operation_id": op_id, "op": op, "status": "skipped",
                "code": "duplicate_operation", "summary": summary,
                "reason": ("这个 operation_id 已经执行成功过，本次不重复执行"
                           if str(previous.get("fingerprint") or "") == fingerprint
                           else "这个 operation_id 已经用过了（参数不同也不重复执行）"),
            }
        try:
            outcome = _dispatch_batch_op(workspace, roots, op, item)
        except tx.ExecutionStop:
            # K5：**合作停止不是"这一项失败"**。它必须原样上抛，由 fs_batch 统一收口
            # （"当前项停在哪、哪些成功、哪些没执行"只有一份事实），也**不许**进账本
            # 记成功——这一项确实没做完。
            records.pop(op_id, None)
            raise
        except ToolError as exc:
            records[op_id] = {
                "status": "failed", "code": str(exc.code or ""), "at": _stamp(),
                "fingerprint": fingerprint,
            }
            _write_ledger(workspace, records)
            return {
                "operation_id": op_id, "op": op, "status": "failed",
                "code": str(exc.code or ""), "summary": summary, "reason": str(exc),
            }
        except Exception as exc:  # noqa: BLE001 - 单项异常不许毁掉整批
            log.warning("批量操作第 %s 项执行异常：%s", op_id, type(exc).__name__)
            records[op_id] = {
                "status": "failed", "code": "tool_exception", "at": _stamp(),
                "fingerprint": fingerprint,
            }
            _write_ledger(workspace, records)
            return {
                "operation_id": op_id, "op": op, "status": "failed",
                "code": "tool_exception", "summary": summary,
                "reason": f"执行失败（{type(exc).__name__}）",
            }
        if outcome is not None and not outcome.ok:
            code = str(outcome.code or "fs_failed")
            records[op_id] = {
                "status": "failed", "code": code, "at": _stamp(),
                "fingerprint": fingerprint,
            }
            _write_ledger(workspace, records)
            return {
                "operation_id": op_id, "op": op, "status": "failed",
                "code": code, "summary": summary, "reason": str(outcome.text or ""),
            }
        records[op_id] = {
            "status": "ok", "code": "", "at": _stamp(), "fingerprint": fingerprint,
        }
        _write_ledger(workspace, records)
        return {
            "operation_id": op_id, "op": op, "status": "ok", "code": "",
            "summary": summary, "reason": str(getattr(outcome, "detail", "") or ""),
        }


def _plan_batch(operations) -> list[tuple[str, str, dict]]:
    """执行前把整批的形状核完：形状不对一项都不执行（不是「边跑边发现」）。"""
    if not isinstance(operations, list) or not operations:
        raise ToolError("operations 必须是一个非空的操作列表", code="fs_bad_operations")
    if len(operations) > FS_BATCH_MAX_OPS:
        raise ToolError(
            f"一次最多 {FS_BATCH_MAX_OPS} 个操作（这次给了 {len(operations)} 个）",
            code="fs_batch_too_many")
    planned: list[tuple[str, str, dict]] = []
    seen: set[str] = set()
    for index, item in enumerate(operations, 1):
        if not isinstance(item, dict):
            raise ToolError(f"第 {index} 个操作不是对象", code="fs_bad_operations")
        op_id = item.get("operation_id")
        if not isinstance(op_id, str) or not _OP_ID_RE.match(op_id):
            raise ToolError(
                f"第 {index} 个操作的 operation_id 不合法（只能用字母、数字和 _ . : -，"
                "1-64 个字符）", code="fs_batch_invalid_id")
        if op_id in seen:
            raise ToolError(f"operation_id 重复了：{op_id}（整批不执行）",
                            code="fs_batch_duplicate_id")
        seen.add(op_id)
        op = str(item.get("op") or "")
        if op not in BATCH_OPS:
            raise ToolError(
                f"第 {index} 个操作的 op 不认识：{op or '（空）'}（只支持 "
                f"{'、'.join(BATCH_OPS)}）", code="fs_batch_invalid_op")
        missing = [key for key in BATCH_REQUIRED_KEYS[op]
                   if not isinstance(item.get(key), str) or not str(item.get(key)).strip()]
        if missing:
            raise ToolError(
                f"第 {index} 个操作（{op}）缺少 {'/'.join(missing)}", code="fs_batch_invalid_args")
        planned.append((op_id, op, item))
    return planned


def fs_batch(args: dict, root=None, roots=()) -> ToolOutcome:
    """按顺序执行最多 16 个目录操作，逐项如实报成功/失败/跳过（**不是整批事务**）。"""
    workspace = _workspace_root(root)
    operations = (args if isinstance(args, dict) else {}).get("operations")
    planned = _plan_batch(operations)
    status = (f"📦 正在批量操作：{len(planned)} 项",)
    # K5：**每一项之前**检查取消/预算。已经开始的项照样原子做完（半截的复制/删除比
    # 多做一项危险得多），但取消之后**一个字节都不会再动**——剩下的项如实记为「未执行」。
    results = []
    stop_code = ""
    stop_index = 0
    for position, (op_id, op, item) in enumerate(planned, start=1):
        if position > 1:
            try:
                tx.checkpoint('批量操作的下一项之前')
            except tx.ExecutionStop as stop:
                stop_code = stop.code
                stop_index = position
                break
        try:
            results.append(_run_batch_op(workspace, roots, op_id, op, item))
        except tx.ExecutionStop as stop:
            # 停止发生在**这一项内部**（复制/删除的检查点，或它自己的发布前检查）：
            # 这一项没做完不是"失败"，也不在"未执行"里，它是"停在检查点"的那一项。
            stop_code = stop.code
            stop_index = position
            break
    failed = [item for item in results if item["status"] == "failed"]
    skipped = [item for item in results if item["status"] == "skipped"]
    succeeded = [item for item in results if item["status"] == "ok"]
    done = len(results)
    not_run = max(0, len(planned) - done - (1 if stop_code else 0))
    counts = (f"成功 {len(succeeded)} · 失败 {len(failed)} · 跳过 {len(skipped)}")
    if stop_code:
        counts += f" · 停在检查点 1 · 未执行 {not_run}"
    lines = [f"批量操作（共 {len(planned)} 项：{counts}）："]
    for index, item in enumerate(results, 1):
        prefix = f"- [{index}] {item['summary']}"
        if item["status"] == "ok":
            lines.append(f"{prefix} 成功")
        elif item["status"] == "skipped":
            lines.append(f"{prefix} 跳过（{item['code']}）：{item['reason']}")
        else:
            lines.append(f"{prefix} 失败（{item['code']}）：{item['reason']}")
    if stop_code:
        current = planned[stop_index - 1] if 0 < stop_index <= len(planned) else ('', '', {})
        current_summary = _operation_summary(current[1], current[2])
        lines.append(
            f"- [{stop_index}] {current_summary} 停在检查点（{stop_code}）："
            "这一项**没有做完**，账本里没有记它成功；它自己已经做出的部分不会回滚")
        if not_run:
            lines.append(
                f"- [{stop_index + 1}–{len(planned)}] 未执行（{stop_code}）："
                "这一轮在下一项开始之前停下了，后面这些操作一个字节都没动")
    body = "\n".join(lines)
    body += ("\n（批量不是整批事务：上面成功的那些已经发生，不会因为停下而回滚；"
             "「停在检查点」的那一项没有做完，「未执行」的那几项没有开始）"
             if stop_code else
             "\n（批量不是整批事务：上面成功的那些已经发生，不会因为后面失败而回滚）")
    code = ""
    if failed:
        code = "fs_batch_failed" if not succeeded and not skipped else "fs_batch_partial"
    if stop_code:
        code = stop_code
    detail = f"{len(planned)} 个操作：{counts}"
    return ToolOutcome(body, not failed and not stop_code, status, code=code, detail=detail)


def directory_tools(root, roots=(), *, trust=None, confirmer=None,
                    record_dir="") -> list:
    """装配五个目录工具；``root`` 是唯一工作区根，``roots`` 只给复制的源用。

    调用方（``agent_registry``）已做配置校验：``write_root`` 为 ``None`` 时本函数
    根本不会被调用——所以「写开关关掉 = 一个目录工具都不存在」是装配层的事实。

    ``trust`` / ``confirmer`` / ``record_dir`` 是写授权的三个注入面（与
    `agent_write.write_tools` 同一份、同一实现）：这一族**会真的动盘**——新建、复制、
    把东西移进删除区（`fs_delete` 与 `fs_move` 同类：源位置就没了）、恢复、批量——
    所以五个工具一个不落地过同一个授权层（`agent_write.WRITE_TOOL_KINDS` 里逐条登记，
    见 `tests/test_write_trust_end_to_end.py`）。
    """
    workspace = _workspace_root(root)
    source_roots = tuple(roots or ())
    root_text = str(workspace)
    scope = f"只能在工作区目录里操作：{root_text}。"
    no_link = "符号链接与目录联接（junction）一律不跟随。"
    tools = [
        ToolSpec(
            "fs_mkdir",
            "在工作区里新建目录（可以一次建多层，上级目录按需创建）。" + scope +
            "目录已存在、同名位置已有文件、路径是一级文件、越界、或路径上有链接都会明确失败；"
            "已经存在的文件一个字都不会被改写。" + no_link,
            {"type": "object", "properties": {
                "path": {"type": "string",
                         "description": "要新建的目录路径（相对工作区或工作区内的绝对路径）"},
            }, "required": ["path"]},
            lambda args: fs_mkdir(args, workspace),
            cancel=tx.CANCEL_COOPERATIVE, timeout_s=FS_DIRECTORY_TIMEOUT_S,
            read_only=False,
            # 9A4c：新目录必须真的在盘上（目录也算存在）。
            artifact_arg="path", artifact_base=workspace,
        ),
        ToolSpec(
            "fs_copy",
            "把工作区或只读白名单里的**一个文件或一整个目录**复制到工作区里（新增一份，源文件"
            "原样保留）。" + scope +
            f"目标已存在就失败（不覆盖）；目录复制是 staging + 校验 + 原子发布，失败不会留下"
            f"半成品；最多 {FS_COPY_MAX_FILES} 个文件 / {FS_COPY_MAX_DIRS} 个目录 / "
            f"{FS_COPY_MAX_BYTES // (1024 * 1024)} MB。" + no_link,
            {"type": "object", "properties": {
                "source": {"type": "string",
                           "description": "要复制的文件或目录（工作区或只读白名单内）"},
                "target": {"type": "string", "description": "工作区内的目标路径（必须不存在）"},
            }, "required": ["source", "target"]},
            lambda args: fs_copy(args, workspace, source_roots),
            cancel=tx.CANCEL_COOPERATIVE, timeout_s=FS_DIRECTORY_TIMEOUT_S,
            # 复制只新增一份（目标已存在就失败、绝不覆盖），源与既有内容都不动。
            read_only=False,
            # 9A4c：复制出来的那一份必须在盘上（文件或目录都算）。
            artifact_arg="target", artifact_base=workspace,
        ),
        ToolSpec(
            "fs_delete",
            "把工作区里的文件或目录**移进删除区**（.feiyu-backup/_deleted），不是永久删除："
            "会写一条删除日志，用 fs_restore 可以搬回原处。" + scope +
            "工作区目录本身、系统保护区、备份区内部、以及链接目标一律拒绝；备份区里已有的"
            "同名备份绝不覆盖。",
            {"type": "object", "properties": {
                "path": {"type": "string", "description": "要移进删除区的路径"},
            }, "required": ["path"]},
            lambda args: fs_delete(args, workspace),
            cancel=tx.CANCEL_COOPERATIVE, timeout_s=FS_DIRECTORY_TIMEOUT_S,
            # 移进删除区：原位置的内容消失（可恢复，但恢复要走 fs_restore）。
            read_only=False, destructive=True,
            # 9A4c：删掉之后原路径必须真的空出来（`absent`）——"移进删除区"也是一种移走。
            artifact_arg="path", artifact_expect="absent", artifact_base=workspace,
        ),
        ToolSpec(
            "fs_restore",
            "把被 fs_delete 移进删除区的东西按删除日志恢复：默认搬回原处，也可以用 to 指定"
            "工作区里的新位置。" + scope +
            "原位置（或指定位置）已经有内容就拒绝覆盖；同一次删除不能恢复两次；删除区里的"
            "那份被改动过就如实取消。" + no_link,
            {"type": "object", "properties": {
                "path": {"type": "string", "description": "删除时用的原路径（恢复的查找键）"},
                "to": {"type": "string",
                       "description": "可选，恢复到这个新位置（省略=搬回原处）"},
            }, "required": ["path"]},
            lambda args: fs_restore(args, workspace),
            cancel=tx.CANCEL_COOPERATIVE, timeout_s=FS_DIRECTORY_TIMEOUT_S,
            # 恢复"搬回原处"，目标位置已经有内容就拒绝覆盖——不毁既有数据。
            read_only=False,
            # 9A4c：核**恢复落点**——给了 `to` 就是 `to`，没给就回到原处（`path`）。
            # 一对 键+期望 只能写一个键，所以声明 `to`：给了 `to` 时核验生效，默认回原处
            # 那一路"取不到产物路径 → 不核验"（宁可少核也不误杀，见报告 §5）。
            artifact_arg="to", artifact_base=workspace,
        ),
        ToolSpec(
            "fs_batch",
            f"一次按顺序做最多 {FS_BATCH_MAX_OPS} 个目录操作（mkdir / copy / delete / restore），"
            "每一项单独报成功、失败或跳过，并给出各自的原因码——**部分失败不会说成全部成功**。"
            "每项必须带 operation_id：同一次批量里不许重复；已经成功过的 operation_id 再次提交"
            "只会被跳过（不会重复复制/重复删除），失败过的可以重试。" + scope +
            "批量不是整批事务：前面成功的不会因为后面失败而回滚，但每一项内部仍然是原子的。",
            {"type": "object", "properties": {
                "operations": {
                    "type": "array",
                    "description": f"操作列表（1–{FS_BATCH_MAX_OPS} 项）",
                    "items": {
                        "type": "object",
                        "properties": {
                            "operation_id": {"type": "string",
                                             "description": "这一项的唯一 id（字母/数字/_.:-）"},
                            "op": {"type": "string",
                                   "description": "mkdir / copy / delete / restore"},
                            "path": {"type": "string", "description": "mkdir/delete/restore 的路径"},
                            "source": {"type": "string", "description": "copy 的源"},
                            "target": {"type": "string", "description": "copy 的目标"},
                            "to": {"type": "string",
                                   "description": "restore 可选的新位置"},
                        },
                        "required": ["operation_id", "op"],
                    },
                },
            }, "required": ["operations"]},
            lambda args: fs_batch(args, workspace, source_roots),
            cancel=tx.CANCEL_COOPERATIVE, timeout_s=FS_DIRECTORY_TIMEOUT_S,
            # 批量是上面这几个的入口：它能删、能搬，所以本身也是破坏性动作——
            # 不把它算进去就等于给"包一层批量"留一条绕过确认的路。
            read_only=False, destructive=True,
            # 9A4c：**不声明产物**——批量有多个产物、每项还可能是 delete（该没）或
            # copy（该在），单一 键+期望 表达不了；它自己的正文已经逐项报成功/失败/跳过。
        ),
    ]
    return authorize_write_tools(tools, workspace=workspace, trust=trust,
                                 confirmer=confirmer, record_dir=record_dir)


__all__ = [
    "BATCH_LEDGER_DIR_NAME",
    "BATCH_LEDGER_FILE_NAME",
    "BATCH_LEDGER_MAX_RECORDS",
    "BATCH_OPS",
    "DELETE_JOURNAL_DIR_NAME",
    "DELETE_ZONE_DIR_NAME",
    "FS_BATCH_MAX_OPS",
    "FS_COPY_MAX_BYTES",
    "FS_COPY_MAX_DIRS",
    "FS_COPY_MAX_FILES",
    "batch_ledger_path",
    "directory_tools",
    "fs_batch",
    "fs_copy",
    "fs_delete",
    "fs_mkdir",
    "fs_restore",
]
