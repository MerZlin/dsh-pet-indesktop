# -*- coding: utf-8 -*-
"""Personal Agent v0.5：仅限工作区的受控写 / 定点编辑 / 撤销。

设计稿：``.scratch/personal-agent/SPEC-v05-write.md``。本模块是纯逻辑层，
**不 import Qt**，跑在聊天 worker 线程里；工具注册与审计收口复用
``pet/chat/agent_tools.py``。

六条边界：

1. **只在开关打开时装配**：只有 ``chat_agent_write_enabled=True`` 时，装配点才会把
   工作区根交给这里并注册 ``fs_write`` / ``fs_edit`` / ``fs_undo`` / ``fs_move``。
   4.5.0 起这个开关**出厂即开**（用户反馈"安全划太死"），关掉就一个写工具都不挂。
2. **唯一工作区根**：写面与只读白名单严格分离；所有路径都经 realpath +
   ``_within`` + 设备名/保留名校验，``..``、目录联接/符号链接逃逸一律拒绝。
3. **原子写 + 备份**：同目录临时文件 + flush + ``os.replace``；目标已存在时先
   把旧内容复制到 ``<工作区>/.feiyu-backup/<相对路径>.<UTC 时间戳>.bak``。
4. **可撤销**：撤销恢复该路径最新一份备份，并先备份当前状态，所以再撤销一次
   可以回到撤销前（可逆）。
5. **移动 = 复制 + 校验 + 备份 + journal + 删源**：目标严格只限工作区，源允许
   工作区 ∪ 只读根、一次一个普通文件；**不用** ``os.rename`` / ``shutil.move``，
   删源前复核 ``(dev, ino, size, mtime_ns)``，任何一步失败都回滚新目标。撤销走
   ``.feiyu-backup/_moves/*.json`` journal，把目标搬回原处。
6. **事务面两条硬规矩（2026-10-24 盲审修复）**：目标提交是「**不存在才创建**」
   （硬链接抢不到名字就失败，绝不退化成覆盖写入），所以并发搬向同一目标只有一个
   能成功；回滚只删**本事务创建**的文件（按占位时的 ``(dev, ino)`` 复核归属）。
   撤销则是「先把源提交回来，再删目标」，任何时刻磁盘上都有一份完整文件。
7. **事务面第三轮修复（2026-10-24 复审）**：提交之后按路径重新读到的身份**必须**
   和提交凭据 ``(dev, ino)`` 比对——目标在「发布」与「读身份」之间被别人换掉时，
   本事务要么回滚要么如实失败，绝不把别人的文件记成自己的；删除的结果如实扩散
   （``_quiet_unlink`` / ``_unlink_owned`` 返回真实布尔）；写提交、移动的
   「查存在→提交→记身份→备份/日志→删源」、撤销整段、回滚都持有该路径的**进程内**
   写锁（按 realpath 分锁、可重入），四段在同一进程里不会交错；撤销先看移动日志
   是否仍然代表用户最后一步动作（目标身份是否还是日志记的那一份），不符就落到
   备份链上。**跨进程的残余窗口仍在**：别的进程不受本进程锁约束，那个窗口靠
   「发布后复核身份 + 删除前复核归属」兜住，不是进程内锁能关掉的。
8. **事务面第四轮修复（2026-10-24 复审三）**：锁的**范围**而不是有无被补齐。
   ``fs_move`` 的路径锁集合必须**同时包含源与目标**——只锁目标时，另一个 ``fs_write``
   持的是**源**的锁，两者不互斥，它能在「源 lstat 之后、删源之前」把新内容写进源，
   随后被 ``os.unlink`` 送走（新内容不在任何备份里）。锁内必须**重新**读一次源的
   ``(dev, ino, size, mtime_ns)``，以锁内那次为判定依据。``fs_undo`` 的锁集合由移动
   日志决定，而日志可能在「查日志」与「进锁」之间出现/换新，进锁后要**重新核对**集合：
   多出路径就放锁按新集合重取（上限 ``UNDO_LOCK_ATTEMPTS``），否则恢复的源路径不在
   锁里，等于没锁。发布凭据从 ``(dev, ino)`` 扩到 ``(dev, ino, size, mtime_ns)``：
   **同 inode 原地覆写**（``file.write`` 不走 ``os.replace``）只改 size/mtime，只比 inode
   会把别人的改动当成自己的；读完身份到删源之间再 ``lstat`` 一次目标。回滚把「新目标
   是否真的删掉了」如实返回，调用方据此说「已撤销新文件」还是「在 {target} 留了一份
   多余的文件」，备份只在目标真被删掉后才删。``fs_edit`` 的「读 → 唯一匹配校验 → 写」
   在同一把可重入路径锁里。
9. **事务面第五轮修复（2026-10-24 复审四）**：删目标的判据**收敛成一个函数**
   （``_drop_published_target``：归属 ``(dev, ino)`` **且**内容 ``(size, mtime_ns)``
   双确认，任一不符一个字都不碰，结论是 6 种 verdict 之一）。第四轮只在两条**成功
   路径**上比了四项，回滚里的删除仍走只比 inode 的 ``_unlink_owned``——发布后目标被
   原地改写、源也变了（或备份/journal 准备失败）时，回滚会把别人刚改进去的内容删掉，
   而那份内容不在任何备份里。现在成功路径回滚、准备阶段失败回滚、``fs_undo`` 的删
   目标、撤销里撤回刚恢复的源**全都**调这一个函数；目标没删掉时备份必须留着，
   journal 的 ``target_removed`` / ``target_leftover`` / ``rollback_target_verdict``
   如实写，文案也分「删不掉」与「那份我们不认识」两种，不许混着说。
"""

from __future__ import annotations

import contextlib
import difflib
import errno
import hashlib
import json
import logging
import os
import shutil
import stat
import tempfile
import threading
import time
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from . import docx_edit
from . import exec_trust
from . import os_transaction
from .. import platform_facts
from . import rewind_scope
from . import tool_execution as tx
from .agent_tools import (
    FS_WRITE_TIMEOUT_S,
    _DEVICE_NAMES,
    ToolError,
    ToolOutcome,
    ToolSpec,
)

log = logging.getLogger(__name__)

#: 单文件上限 / 单次编辑文本上限（SPEC §工具语义）。
WRITE_MAX_BYTES = 256 * 1024
EDIT_TEXT_MAX_BYTES = 8 * 1024
#: 单次移动上限：初值 64 MB（SPEC §4），按本机上限处实测耗时校准（见 PR 报告）。
MOVE_MAX_BYTES = 64 * 1024 * 1024
#: 兼容更直白的旧名（测试与调用方都能一眼对上 spec）。
FS_WRITE_MAX_BYTES = WRITE_MAX_BYTES
FS_EDIT_TEXT_MAX_BYTES = EDIT_TEXT_MAX_BYTES
FS_MOVE_MAX_BYTES = MOVE_MAX_BYTES

BACKUP_DIR_NAME = ".feiyu-backup"
#: 撤销的取锁重试上限：日志在「查日志」与「进锁」之间换了集合时按新集合重取，最多这么多次。
UNDO_LOCK_ATTEMPTS = 3
#: 移动的原样备份区与 journal 区（都在 ``.feiyu-backup`` 之下，同级互不干扰）。
MOVED_BACKUP_DIR_NAME = "_moved"
MOVE_JOURNAL_DIR_NAME = "_moves"
#: 旧默认工作区目录名（4.4.0 及以前：``<桌面>/肥鱼工作区``）。4.5.0 起默认工作区就是
#: 桌面根目录本身，这个名字只剩迁移识别用：``pet/config`` 拿它认出旧配置
#: （``LEGACY_AGENT_WORKSPACE_DIR_NAME``，同值，由 tests/test_assistant_defaults.py 钉住）。
LEGACY_WORKSPACE_DIR_NAME = "肥鱼工作区"
_BACKUP_STAMP_FORMAT = "%Y%m%dT%H%M%S%fZ"

_INVALID_FILENAME_CHARS = frozenset('<>:"|?*')
_STRICT_TREE_ENV = ("WINDIR", "ProgramFiles", "ProgramFiles(x86)", "ProgramW6432")


def _fallback_default_root() -> Path:
    """Qt 不可用 / 未传默认值时的兜底：家目录下的桌面（与配置默认根同一个位置）。"""
    return Path.home() / "Desktop"


def _real(path) -> Path:
    """解析 ``..``、符号链接与 Windows junction（与 v0 只读路径同一口径）。"""
    return Path(os.path.realpath(str(path)))


def _norm(path) -> str:
    return os.path.normcase(str(path))


def _within(target: Path, root: Path) -> bool:
    try:
        return os.path.commonpath([_norm(target), _norm(root)]) == _norm(root)
    except ValueError:  # 不同盘符 / 混合绝对相对：无从比较
        return False


def _is_dir(path) -> bool:
    try:
        return Path(path).is_dir()
    except OSError:
        return False


def _device_name(path) -> bool:
    stem = str(getattr(path, "name", path)).split(".")[0].upper()
    return stem in _DEVICE_NAMES


def _device_part(part: str) -> bool:
    return part.split(".")[0].upper() in _DEVICE_NAMES


def _invalid_part(part: str) -> bool:
    """Windows 文件名/目录名黑名单：尾点/尾空格、非法字符、NUL。"""
    if part in ("", ".", ".."):
        return False
    if part.endswith((" ", ".")):
        return True
    if any(char in _INVALID_FILENAME_CHARS for char in part):
        return True
    return "\x00" in part


def _device_in_path(path: Path) -> bool:
    return any(_device_part(part) for part in path.parts[1:])


def _is_link_like(path) -> bool:
    """符号链接**或 Windows junction**：必须在 realpath 之前拦住。

    Windows 的 junction 不是 ``os.path.islink`` 意义上的链接——本机实测
    ``islink()=False`` 而 ``lstat().st_reparse_tag=0xA0000003``（IO_REPARSE_TAG_MOUNT_POINT），
    只查 islink 会整类漏掉目录联接。这里用 lstat 的 reparse 标记统一判。
    """
    try:
        info = os.lstat(str(path))
    except OSError:
        return False
    if stat.S_ISLNK(info.st_mode):
        return True
    return bool(getattr(info, "st_reparse_tag", 0))


def _identity(info) -> tuple[int, int, int, int]:
    """TOCTOU 复核用的身份四元组：设备 + inode + 字节数 + 纳秒修改时间。"""
    return (int(info.st_dev), int(info.st_ino), int(info.st_size), int(info.st_mtime_ns))


def _token_matches(info, token) -> bool:
    """归属口径：``info`` 是不是 ``token`` 记的那一个文件（只比 ``(dev, ino)``）。

    「是不是同一个文件」只认 inode：同 inode 的内容被**原地改写**也还是同一个文件
    （归属没变）。要不要接受「内容被改过」由调用方另外比 size/mtime——见
    :func:`_identity_unchanged`。
    """
    return (int(info.st_dev), int(info.st_ino)) == (int(token[0]), int(token[1]))


def _identity_unchanged(info, identity) -> bool:
    """``info`` 和 ``identity`` 是**同一份内容**吗（``(dev, ino, size, mtime_ns)`` 全一致）。

    ``(dev, ino)`` 相同但 size/mtime 变了 = 同一个文件被原地覆写（``file.write()`` 打开
    同一 inode 写，不走 ``os.replace``）：归属还是它，但内容已经不是发布时那份了。
    """
    return _identity(info) == tuple(int(item) for item in identity)


# ---------------------------------------------------------------- 进程内路径锁
#
# 同进程里有四段会动同一个路径：写提交（``_write_file``）、移动的「查存在→提交→
# 记身份→备份/日志→删源」、撤销的整段、回滚。「按归属校验」和「按路径动手」两步
# 之间如果不互斥，别人刚换进来的文件就会被当成自己的删掉——``(dev, ino)`` 只能
# 证明「校验那一刻是谁」，证明不了「动手那一刻还是谁」。这里按规范化 realpath 分锁
# 把这四段串起来。
#
# **只管本进程**：另一个进程（或任何不经过这里的写者）仍能在校验与删除之间插进来；
# 那个窗口由「发布后复核身份」（:func:`_token_matches`）与「删除前复核归属」兜住，
# 不是这把锁能关掉的。
_WRITE_LOCKS: dict[str, threading.RLock] = {}
_WRITE_LOCKS_GUARD = threading.Lock()


def _lock_key(path) -> str:
    """锁表键：realpath + normcase，所以 ``sub/../x`` 与 ``x`` 是同一把锁。"""
    return _norm(_real(path))


def _write_lock_for_key(key: str) -> threading.RLock:
    with _WRITE_LOCKS_GUARD:
        lock = _WRITE_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _WRITE_LOCKS[key] = lock
        return lock


def _write_lock_for(path) -> threading.RLock:
    """该路径的进程内写锁（可重入：同一线程里嵌套取不会自锁）。"""
    return _write_lock_for_key(_lock_key(path))


def _write_locks(*paths):
    """一次取多把路径锁，按锁键**排序**取——多路径时唯一顺序，不会 ABBA 死锁。"""
    keys = sorted({_lock_key(path) for path in paths if path is not None})
    stack = contextlib.ExitStack()
    for key in keys:
        stack.enter_context(_write_lock_for_key(key))
    return stack


# ---------------------------------------------------------------- 回退快照边界
#
# 「这一轮到底改了什么」的账不在本模块里：sink 由装配点给（助手侧是
# `pet.assistant.turn_rewind.TurnRewind`），经 `pet.chat.rewind_scope` 挂在**工具调用**
# 这一层（`ToolRegistry.run_stream`）。本模块只在真正落盘的那几个原语上问一句"改前是
# 什么""改后是什么"——不认调用者，也不认工具名。
#
# 为什么挂在原语上而不是工具 handler 上：一次 `fs_move` 会动两个位置（目标新建、源删掉），
# 而 `fs_undo` 的两条成功路径分别走 `_restore_backup` 与「提交源 + 删目标」。挂在 handler
# 上要么漏一处，要么在四个模块里各写一遍。挂在原语上还有一条好处：`fs_directory_ops` /
# `ooxml_edit` / `pdf_document` 都复用了这些原语，于是它们的写与删**自动**被捕获，不需要
# 它们各自配合（它们属于别的批次，改不动也不该改）。


@contextlib.contextmanager
def _rewind_boundary(*paths):
    """一次落盘动作的**改前 / 改后**边界；没有快照边界时是零成本空操作。

    `rewind_scope.capture` / `.settle` 自己吞掉异常：快照写不出来只让这一条改动
    不可回退，绝不许变成"文件写不进去"。
    """
    targets = [str(path) for path in paths if path]
    if not targets or not rewind_scope.active():
        yield
        return
    rewind_scope.capture(targets)
    try:
        yield
    finally:
        rewind_scope.settle(targets)


def _quiet_unlink(path) -> bool:
    """尽力删除，并**如实返回结果**（回滚路径不抛异常盖住真正的失败原因，结果不能骗人）。"""
    try:
        os.unlink(str(path))
    except OSError:
        return False
    return True


def _invalid_absolute_path(path: Path) -> bool:
    return any(_invalid_part(part) for part in path.parts[1:])


# ------------------------------------------------------- 授权的"新建"前提（跟着这次调用走）
#
# `workspace` 档把「新建」从确认里豁免了，而那次判定发生在**动手之前**
# （`write_kind_and_target` 按目标此刻在不在判 `create` / `overwrite`），真正的提交在
# handler 里（`fs_write` → `_write_file`）。两步之间目标可能出现（别的程序刚建了同名
# 文件），那时再按"写就是覆盖"的入口提交，就等于**拿一次「新建」的免确认去覆盖别人的
# 文件**——授权判对了两步之前的事，提交面照着旧结论走。
#
# 所以判定的结论要跟着**这一次调用**走到提交面：`authorize_write_tools` 包过的 handler
# 里问一句 :func:`_authorized_new_file`，就知道"这次免确认放行的凭据是不是新文件"，
# 于是把版本条件钉成 ``os_transaction.MISSING``（排他创建，名字被抢就中止）。
#
# **只在放行真的靠「新建」时才置位**：`always` 档本来就授权了覆盖，把它也钉成 MISSING
# 等于把出厂默认档的正常覆盖写打回去，是行为回归而不是加固。
_PASS = threading.local()


@contextlib.contextmanager
def _authorized_pass(new_file_only: bool):
    """在一次工具调用的范围里记下"这次免确认放行的前提"（支持嵌套，退出即恢复）。"""
    previous = getattr(_PASS, "new_file_only", False)
    _PASS.new_file_only = bool(new_file_only)
    try:
        yield
    finally:
        _PASS.new_file_only = previous


def _authorized_new_file() -> bool:
    """这次调用是不是"只被授权成新建"（覆盖并没有被授权）。"""
    return bool(getattr(_PASS, "new_file_only", False))


def _appeared_text(target: Path) -> str:
    """"新建"被授权之后目标才出现：说清发生了什么、什么都没动、接下来怎么办。"""
    return (
        f"{target.name} 在这次「新建」被授权之后已经被创建了：本次**没有写入**，"
        "也没有覆盖它（那个文件一个字节都没动）。先看一眼它是什么，"
        "再决定是换个文件名新建，还是明确要我覆盖它。"
    )


def _check_parts(parts) -> None:
    for part in parts:
        if _device_part(part):
            raise ToolError("Windows 设备名不能作为文件名", code="fs_outside_workspace")
        if _invalid_part(part):
            raise ToolError("文件名/目录名不合法（尾点、尾空格或非法字符）", code="fs_invalid_name")


#: 保护区判定读到的环境变量：缓存按它们的**当前值**作键，所以 monkeypatch 环境仍然当场生效。
_PROTECTED_ENV_KEYS = ("USERPROFILE", "HOME", "WINDIR", "ProgramFiles", "ProgramFiles(x86)",
                       "ProgramW6432", "APPDATA", "LOCALAPPDATA", "TEMP", "TMP")


def _drive_candidates() -> tuple[str, ...]:
    """要问 `exists()` 的盘符字母。

    `os.listdrives()`（3.12+）只返回**卷管理器认得的**盘符，不碰介质：所以候选从 26 个
    降到本机那两三个。判定口径不变——仍然由 `exists()` 说了算（两者是包含关系：
    `listdrives()` 是超集），空读卡器之类的字母照样被 `exists()` 判否，不会因为多了
    一个字母就去 `realpath` 一个打不开的根。
    """
    lister = getattr(os, "listdrives", None)
    if lister is not None:
        try:
            letters = tuple(text[:1].upper() for text in lister()
                            if len(text) > 1 and text[1] == ":")
            if letters:
                return tuple(dict.fromkeys(letters))
        except OSError:
            pass
    return tuple("ABCDEFGHIJKLMNOPQRSTUVWXYZ")


def _existing_drives() -> tuple[str, ...]:
    """本机此刻存在的盘符根（非 Windows 恒为空）。"""
    if not platform_facts.is_windows():
        return ()
    found: list[str] = []
    for letter in _drive_candidates():
        try:
            if Path(f"{letter}:\\").exists():
                found.append(letter)
        except OSError:
            continue
    return tuple(found)


#: ``(键, 保护区命中集, 严格树根, AppData 根, 临时根)``；见 :func:`_protected_state`。
_PROTECTED_STATE: tuple | None = None


def _protected_state():
    """保护区判定要用到的全部真实路径，**按输入记忆**一次算齐。

    为什么记忆：保护区集合是「环境变量 + 现有盘符 + 平台」的函数——同一次回合里
    `resolve_workspace_root` 会被调用两次（工具面与执行器各一次），每次都把同一串
    `realpath`（Windows 上是 `GetFinalPathNameByHandle`）重付一遍：本机实测一次
    `_protected_dirs()` 11 次 realpath ≈ 2.9 ms，两个调用点合计占一发发送的近 1/4。
    这里把 `_protected_dirs()` / `_is_protected()` 原来各算各的那几串路径收进一份。

    为什么不在模块层写死：键里带着**当前**环境变量值与**当前**盘符集合，插拔盘符或
    monkeypatch 环境都会重算，判定口径与逐次重算逐位一致。
    """
    global _PROTECTED_STATE
    drives = _existing_drives()
    key = (
        platform_facts.is_windows(),
        tuple((name, os.environ.get(name, "")) for name in _PROTECTED_ENV_KEYS),
        drives,
    )
    cached = _PROTECTED_STATE
    if cached is not None and cached[0] == key:
        return cached[1:]

    values: list[Path] = [Path.home(), Path.home().parent]
    for env_key in ("WINDIR", "ProgramFiles", "ProgramFiles(x86)", "ProgramW6432",
                    "APPDATA", "LOCALAPPDATA"):
        raw = os.environ.get(env_key)
        if raw:
            values.append(Path(raw))
    values.append(Path.home() / "AppData")
    if key[0]:
        values.extend(Path(f"{letter}:\\") for letter in drives)
    else:
        values.extend(Path(item) for item in ("/", "/usr", "/etc", "/var", "/bin", "/sbin", "/boot"))
    protected = tuple(_real(path) for path in values)

    trees = tuple(_real(Path(os.environ[name])) for name in _STRICT_TREE_ENV
                  if os.environ.get(name))
    roaming = _real(Path(os.environ["APPDATA"])) if os.environ.get("APPDATA") else None
    local = _real(Path(os.environ["LOCALAPPDATA"])) if os.environ.get("LOCALAPPDATA") else None
    try:
        temp_root = _real(Path(tempfile.gettempdir()))
    except OSError:
        temp_root = None
    _PROTECTED_STATE = (key, protected, trees, roaming, local, temp_root)
    return protected, trees, roaming, local, temp_root


def _protected_dirs() -> tuple[Path, ...]:
    """拒绝列表：系统目录、盘符根、用户目录根 / AppData 根（精确命中）。"""
    return _protected_state()[0]


def _is_protected(path: Path) -> bool:
    protected, trees, roaming, local, temp_root = _protected_state()
    for entry in protected:
        if _norm(path) == _norm(entry):
            return True
    # Windows/Program Files 的**子目录**同样是系统目录；AppData 同理，但放行
    # 系统临时目录（CI/测试的 tmp_path 就在 AppData\Local\Temp 下）。
    for root in trees:
        if _within(path, root):
            return True
    if roaming is not None and _within(path, roaming):
        return True
    if local is not None and _within(path, local):
        if temp_root is None or not _within(path, temp_root):
            return True
    return False


def resolve_workspace_root(raw, *, default=None) -> Path:
    """把配置里的工作区根归一为真实路径；非法/系统目录回落默认（fail-closed）。"""
    default_path = _fallback_default_root() if default is None else Path(default)
    fallback = _real(default_path)
    if not isinstance(raw, str) or not raw.strip():
        return fallback
    text = raw.strip().strip('"\'')
    candidate = Path(os.path.expandvars(text)).expanduser()
    if not candidate.is_absolute():
        candidate = Path.home() / candidate
    try:
        resolved = _real(candidate)
    except OSError:
        return fallback
    if (_is_protected(resolved) or _device_in_path(resolved)
            or _invalid_absolute_path(resolved)):
        return fallback
    if resolved.exists() and not _is_dir(resolved):
        return fallback
    ancestor = resolved
    while not ancestor.exists() and ancestor != ancestor.parent:
        ancestor = ancestor.parent
    if not _is_dir(ancestor):
        return fallback
    return resolved


def _workspace_root(root) -> Path:
    path = _fallback_default_root() if root is None else Path(root)
    if not path.is_absolute():
        path = Path.home() / path
    return _real(path)


def _outside_message(root: Path) -> str:
    return f'这个位置不在助手的工作区里（只能写工作区目录：{root}）'


def resolve_workspace_path(raw, root=None) -> Path:
    """把模型给的路径解析到工作区内；任何逃逸/保留名都抛 ``fs_outside_workspace``。"""
    workspace = _workspace_root(root)
    text = str(raw or "").strip().strip('"\'')
    if not text:
        raise ToolError("没有给出路径", code="fs_no_path")
    if text.endswith(("/", "\\")):
        raise ToolError("这是目录路径，写文件需要给到文件名", code="fs_is_directory")
    candidate = Path(os.path.expandvars(text)).expanduser()
    if candidate.is_absolute():
        _check_parts(candidate.parts[1:])
        target_candidate = candidate
    else:
        _check_parts(candidate.parts)
        target_candidate = workspace / candidate
    target = _real(target_candidate)
    if _device_name(target) or _device_in_path(target):
        raise ToolError("Windows 设备名不能作为文件名", code="fs_outside_workspace")
    if _invalid_absolute_path(target):
        raise ToolError("文件名/目录名不合法（尾点、尾空格或非法字符）", code="fs_invalid_name")
    if _norm(target) == _norm(workspace):
        raise ToolError("这是一个目录，不能当文件写", code="fs_is_directory")
    if not _within(target, workspace):
        raise ToolError(_outside_message(workspace), code="fs_outside_workspace")
    backup_root = _real(workspace / BACKUP_DIR_NAME)
    if _within(target, backup_root):
        raise ToolError("备份区不能直接写入", code="fs_outside_workspace")
    return target


def _ensure_parent(target: Path, root: Path) -> None:
    """创建父目录并再次校验 realpath（防创建目录期间被联接点带出工作区）。"""
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise ToolError(f"创建目录失败（{type(exc).__name__}）", code="fs_write_failed") from exc
    real_target = _real(target)
    if not _within(real_target, root) or _norm(real_target) == _norm(root):
        raise ToolError(_outside_message(root), code="fs_outside_workspace")
    if _within(real_target, _real(root / BACKUP_DIR_NAME)):
        raise ToolError("备份区不能直接写入", code="fs_outside_workspace")


def _atomic_write_bytes(target: Path, data: bytes) -> None:
    """同目录临时文件 + flush/fsync + os.replace；失败清理临时文件。"""
    target.parent.mkdir(parents=True, exist_ok=True)
    handle = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
    fd, temp_name = handle
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_name, target)
    except BaseException:
        try:
            os.unlink(temp_name)
        except OSError:
            pass
        raise


def _stage_copy(source: Path, dest_dir: Path, name: str) -> Path:
    """流式复制到 ``dest_dir`` 下的临时文件（大文件不整份进内存），返回临时路径。"""
    try:
        dest_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise ToolError(f"创建目录失败（{type(exc).__name__}）", code="fs_write_failed") from exc
    fd, temp_name = tempfile.mkstemp(prefix=f".{name}.", suffix=".tmp", dir=str(dest_dir))
    try:
        with os.fdopen(fd, "wb") as out, open(source, "rb") as inp:
            shutil.copyfileobj(inp, out, 1024 * 1024)
            out.flush()
            os.fsync(out.fileno())
    except BaseException:
        _quiet_unlink(Path(temp_name))
        raise
    return Path(temp_name)


def _atomic_copy(source: Path, target: Path) -> int:
    """流式复制到同目录临时文件再 replace；返回落盘字节数（供调用方核对）。"""
    temp_name = _stage_copy(source, target.parent, target.name)
    try:
        size = int(temp_name.stat().st_size)
        os.replace(temp_name, target)
    except BaseException:
        _quiet_unlink(temp_name)
        raise
    return size


def _unlink_owned(path, token) -> bool:
    """**只比归属**的删除原语：``(dev, ino)`` 与凭据不符（或没有凭据）就一个字都不碰。

    ``token`` 可以只是 ``(dev, ino)``，也可以是发布凭据 ``(dev, ino, size, mtime_ns)``
    ——这里只认前两项。**它不是「删本事务发布的文件」的判据**：只比归属时，同 inode 被
    **原地改写**过（``open(w)``/``file.write()`` 不走 ``os.replace``，size/mtime 变了、
    inode 没变）的文件会被当成还是自己的而删掉，那份改动不在任何备份里。

    所以它只剩一个使用者——``_write_new_file_exclusive`` 的占位清理：那一步手里只有
    打开 ``O_EXCL`` 占位时取的 ``(dev, ino)``（内容还没写完，没有内容凭据），而且占位
    文件是本进程独占创建、从来没被发布过、也没有备份，删掉它不会带走任何别人的内容。
    **凡是「删掉本事务发布出去的那一份」，一律走 :func:`_drop_published_target`。**

    返回**是否真的删掉了**：删不掉就是 ``False``，调用方不许把它当成功上报。
    「校验 → 按路径删除」两步之间不加锁也不原子：调用方必须已持有该路径的进程内写锁。
    """
    if not token:
        return False
    try:
        info = os.lstat(str(path))
    except OSError:
        return False
    if not _token_matches(info, token):
        return False
    return _quiet_unlink(path)


#: :func:`_drop_published_target` 的判定结论。journal 标记与用户文案**都按它分支**，
#: 不许在调用点另外判一部分字段——「成功路径比四项、失败分支只比两项」就是这么来的。
TARGET_REMOVED = "removed"
TARGET_ABSENT = "absent"
TARGET_NO_TOKEN = "no_token"
TARGET_FOREIGN = "foreign"
TARGET_MODIFIED = "modified"
TARGET_UNLINK_FAILED = "unlink_failed"

#: 路径上那份**不是本事务发布的内容**（被别人换掉 / 被原地改写）：两种都不许删。
TARGET_NOT_OURS = frozenset({TARGET_FOREIGN, TARGET_MODIFIED})


def _drop_published_target(target: Path, token) -> tuple[bool, str]:
    """删掉**本事务发布**在 ``target`` 的那一份：**归属与内容双确认**，任一不符一个字都不碰。

    这是「删目标」的**唯一**判据（成功路径回滚、准备阶段失败回滚、``fs_undo`` 的删目标、
    撤销里撤回刚恢复的源，全都调这一个函数）。判据只有三条：

    1. 有发布凭据 ``token``（``(dev, ino, size, mtime_ns)``）——没有凭据就没有资格删；
    2. 路径上这个文件的 ``(dev, ino)`` 与凭据一致——归属还是本事务；
    3. 它的 ``(size, mtime_ns)`` 也与凭据一致——内容还是发布时那一份。

    第 3 条是它存在的理由：同 inode **原地覆写**不改 inode，只比归属会把它当成自己的删掉，
    而那份内容不在任何备份里（备份记的是事务开始时的源）。凭据与判据必须成对——发布凭据
    的四元组就是为了这一条准备的，谁都不许只比其中两项。

    返回 ``(removed, verdict)``：``removed`` 只有真删掉才是 ``True``；``verdict`` 是
    ``removed`` / ``absent`` / ``no_token`` / ``foreign`` / ``modified`` / ``unlink_failed``，
    调用方据此如实写 journal（``target_removed`` / ``target_leftover``）、决定保不保备份、
    并在文案里说清「留了一份我们不认识的内容，没有删除」——不许把「没删」说成「已撤销」。

    调用方必须已持有 ``target`` 的进程内写锁（校验与删除之间不原子，见 ``_unlink_owned``）。
    """
    if not token:
        return False, TARGET_NO_TOKEN
    try:
        info = os.lstat(str(target))
    except OSError:
        return False, TARGET_ABSENT
    if not _token_matches(info, token):
        return False, TARGET_FOREIGN
    if not _identity_unchanged(info, token):
        return False, TARGET_MODIFIED
    # 回退边界只包**删除**这一下：上面三条判据失败时一个字节都没动，不该去拍快照。
    with _rewind_boundary(target):
        removed = _quiet_unlink(target)
    return removed, (TARGET_REMOVED if removed else TARGET_UNLINK_FAILED)


def _write_new_file_exclusive(staged: Path, target: Path) -> tuple[int, int, int, int]:
    """兜底提交：``O_CREAT|O_EXCL`` 占位拿句柄，再把内容写进**这个句柄**。

    只有文件系统不支持硬链接（FAT/exFAT、部分网络盘）才会走到这里。占位在创建时
    就是排他的：同名目标已经存在 → ``FileExistsError``，别的调用抢不到同一个名字；
    写入失败按占位时的 ``(dev, ino)`` 归属清理，绝不误删别人后建的文件。

    返回写完之后**这个句柄**的身份四元组：内容写进去了 size/mtime 才成立，占位那一刻
    读到的是 0 字节，不能当发布凭据用。
    """
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    try:
        fd = os.open(str(target), flags, 0o600)
    except FileExistsError:
        raise
    except OSError as exc:
        # Windows 对「同名目录」报 PermissionError 而不是 FileExistsError：这里统一成
        # 「目标已存在」，否则调用方会把一次正常的抢位失败报成 fs_move_failed。
        if os.path.lexists(str(target)):
            raise FileExistsError(errno.EEXIST, "目标已存在", str(target)) from exc
        raise
    try:
        info = os.fstat(fd)
        token = (int(info.st_dev), int(info.st_ino))
    except BaseException:
        os.close(fd)
        _quiet_unlink(target)
        raise
    try:
        with os.fdopen(fd, "wb") as out:
            with open(staged, "rb") as inp:
                shutil.copyfileobj(inp, out, 1024 * 1024)
            out.flush()
            os.fsync(out.fileno())
            return _identity(os.fstat(out.fileno()))
    except BaseException:
        _unlink_owned(target, token)
        raise


def _publish_new_file(staged: Path, target: Path) -> tuple[int, int, int, int]:
    """把写完的 ``staged`` 发布成 ``target``：目标已存在就抛 ``FileExistsError``。

    用 ``os.link`` 而不是 ``os.replace``：目标已存在时硬链接**必然**失败（不会像
    replace 那样静默覆盖别人刚提交的文件），而且目标名字一出现就是完整内容——
    不会出现「目标是个半截文件」。返回 ``(dev, ino, size, mtime_ns)`` 作为本事务的
    发布凭据：前两项认归属，全四项才能证明「路径上还是我发布的那一份内容」。
    """
    # 硬链接前后是同一个 inode，凭据在链接之前就能取到：链接失败时不必再碰目标。
    info = os.stat(str(staged))
    identity = _identity(info)
    try:
        os.link(str(staged), str(target))
    except FileExistsError:
        raise
    except OSError:  # 文件系统不支持硬链接：退回排他占位后写入
        return _write_new_file_exclusive(staged, target)
    return identity


def _commit_new_file(staged: Path, target: Path) -> tuple[int, int, int, int]:
    """不覆盖提交 + 统一清理临时文件；返回 ``(dev, ino, size, mtime_ns)`` 发布凭据。

    这是**所有"新建一个文件"的唯一落点**（`fs_move` 的目标、撤销时把源提交回来、
    `fs_pdf_create`、`fs_copy`），所以回退快照挂在这里就一次覆盖四类新建。
    """
    try:
        with _rewind_boundary(target):
            return _publish_new_file(staged, target)
    finally:
        _quiet_unlink(staged)


def _ensure_backup_root(root: Path) -> Path:
    backup_root = root / BACKUP_DIR_NAME
    if backup_root.exists() and not _is_dir(backup_root):
        raise ToolError("备份目录被同名文件占用，无法写入", code="fs_write_failed")
    try:
        backup_root.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise ToolError(f"创建备份目录失败（{type(exc).__name__}）", code="fs_write_failed") from exc
    real_backup = _real(backup_root)
    if not _within(real_backup, root) or _norm(real_backup) == _norm(root):
        raise ToolError(_outside_message(root), code="fs_outside_workspace")
    return real_backup


def _backup_path(target: Path, root: Path) -> Path:
    try:
        relative = target.relative_to(root)
    except ValueError:
        relative = Path(target.name)
    backup_root = _ensure_backup_root(root)
    base = backup_root / relative
    base.parent.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime(_BACKUP_STAMP_FORMAT)
    candidate = base.with_name(f"{base.name}.{stamp}.bak")
    counter = 0
    while candidate.exists() or candidate.is_symlink():
        counter += 1
        candidate = base.with_name(f"{base.name}.{stamp}-{counter}.bak")
    return candidate


def _backup_existing(target: Path, root: Path) -> Path | None:
    if not target.exists():
        return None
    if target.is_dir():
        raise ToolError("这是一个目录，不能当文件写", code="fs_is_directory")
    backup = _backup_path(target, root)
    try:
        _atomic_copy(target, backup)
    except OSError as exc:
        raise ToolError(f"备份失败（{type(exc).__name__}）", code="fs_write_failed") from exc
    return backup


# ---------------------------------------------------------------- 备份旁的"发布后身份"
#
# 为什么每份 `.bak` 旁边还要记一条：`fs_undo` **不过写授权层**（它是自己那次改动的回滚），
# 所以"能不能盖掉盘上这一份"只能由它自己判。原来的判据只看**恢复期间**有没有人动过目标
# （`_restore_backup` 进守卫时现取当前版本），于是这样一串动作会静默吃掉用户的内容：
#   我们写 V2（备份里是 V1）→ 用户自己改成 V3 → `fs_undo` 把 V1 盖回去，V3 没了。
# 补的是**另一半**判据：写成功之后把"我们发布出去的那一版"记在这份备份旁边，撤销恢复时
# 拿它当**版本条件**（`VersionGuard` 的 `expected`）——目标不是那一版就中止，一个字节都
# 不动。没有这条记录的历史备份（本次改动之前拍的）没有判据可核，退回改动前的行为。
#
# 旁证是**旁路**：写不出去只记一条警告，绝不因此让写文件失败；代价是那一份备份退化成
# "没有判据可核"的旧语义（撤销照旧能恢复，但不会因为版本不符而拒）。

#: 旁证的扩展名：拼在备份名之后 ⇒ ``名字.<时间戳>.bak.json``（`_latest_backup` 只认
#: ``.bak`` 结尾，所以旁证不会被当成一份备份）。
PUBLISHED_RECORD_SUFFIX = ".json"

#: 备份恢复被"发布后版本不符"挡下时的原因码：盘上那一份是用户后来写的，一个字没动。
FS_UNDO_TARGET_CHANGED = "fs_undo_target_changed"


def _published_record_path(backup: Path) -> Path:
    """一份备份对应的旁证路径（与它同级、同名前缀，``.bak.json`` 结尾）。"""
    return backup.with_name(backup.name + PUBLISHED_RECORD_SUFFIX)


def _record_published(backup: Path | None, published) -> None:
    """记下"这次写完以后目标长什么样"：``(dev, ino, size, mtime_ns)``。

    调用点必须**在那份备份所对应的写入发布成功之后**（备份是写之前拍的），两者一一对应
    ——`_latest_backup` 挑最新那份备份时，读到的就是它自己那一次写出来的身份。

    **绝不抛**：这里是旁路，记录写不出去只让那一份备份退化成旧语义（撤销照旧能恢复，
    只是不核版本），不允许把一次已经成功的写变成"报失败但文件已经变了"。
    """
    if backup is None or not published:
        return
    record = _published_record_path(backup)
    payload = {
        "version": 1,
        "backup": str(backup),
        "published": [int(item) for item in published],
        "recorded_at": datetime.now(timezone.utc).strftime(_BACKUP_STAMP_FORMAT),
    }
    try:
        record.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    except Exception:  # noqa: BLE001 - 旁路：见上面"绝不抛"
        log.warning("备份旁证写不出去（这一份撤销时不核版本）：%s", record, exc_info=True)


def _published_identity(backup: Path) -> tuple[int, int, int, int] | None:
    """读那份备份记下的"发布后身份"；没有/读不懂/形状不对 → ``None``（旧备份语义）。"""
    record = _published_record_path(backup)
    try:
        raw = json.loads(record.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    values = raw.get("published")
    if not isinstance(values, list) or len(values) != 4:
        return None
    try:
        return tuple(int(item) for item in values)     # type: ignore[return-value]
    except (TypeError, ValueError):
        return None


def _write_file(target: Path, data: bytes, root: Path, *, expected=None) -> Path | None:
    """**统一提交面**：版本条件 + 备份 + staging + 发布，整段在同一个守卫里。

    ``expected``（K4D-FIX）：
    - 四元组：必须是这一份（读改写链把它从"读之前"带下来）；
    - ``MISSING``：目标必须还不存在（`fs_write` 在"这次只被授权成新建"时用它，见
      :func:`_authorized_new_file`）；
    - ``None``：现在取（"写就是覆盖"的入口，例如 `always` 档下的 `fs_write`）。

    守卫从**备份之前**就打开：备份、staging、fsync 全程别人打不开写（Windows），
    发布时再按句柄身份核对，冲突就中止且不覆盖别人（见 `os_transaction`）。发布成功
    之后把**发布出去的那一版身份**记到这份备份旁边（:func:`_record_published`），
    `fs_undo` 的恢复据此核"盘上是不是还是我们写的那一版"。

    回退快照的边界包住**发布**这一段（`fs_write` / `fs_edit` / Word 定点改三条工具
    路径都汇到这里）：改前副本必须在 publish 之前落到快照里，改后状态在 publish
    之后记。写失败也在 finally 里收口成"没变"，绝不留下一条未收口的账——那会让
    整轮变成"不可恢复"。
    """
    # K5：**提交之前**最后一个检查点。写链本身是原子的（staging + 版本条件 + 发布），
    # 一旦进了这个 with 就不再理会取消——半截提交比"多做一步"危险得多。
    tx.checkpoint('写文件之前')
    with _write_lock_for(target):
        # K5：**取锁之后、备份/staging 之前再查一次**。锁内到发布之间是不可中断的
        # 原子段（半截提交比"多做一步"危险得多），所以取消只能停在这条线上；
        # 停在这里时目标文件一个字节都没动，也没有 staging 残留。
        tx.checkpoint('取锁之后、备份与 staging 之前')
        _ensure_parent(target, root)
        with _rewind_boundary(target):
            try:
                with os_transaction.VersionGuard(target, expected) as guard:
                    backup = _backup_existing(target, root)
                    try:
                        staged = os_transaction.stage_bytes(target, data)
                    except OSError as exc:
                        raise ToolError(_write_error_text(exc), code="fs_write_failed") from exc
                    # 发布凭据记在**这份备份**旁边：撤销恢复时用它当版本条件
                    # （见 `_record_published` 上面那段注释）。
                    _record_published(backup, guard.publish(staged))
            except os_transaction.VersionError as exc:
                raise ToolError(str(exc), code=exc.code) from exc
            except OSError as exc:
                raise ToolError(_write_error_text(exc), code="fs_write_failed") from exc
    return backup


def _latest_backup(target: Path, root: Path) -> Path | None:
    backup_root = root / BACKUP_DIR_NAME
    if not _is_dir(backup_root):
        return None
    try:
        relative = target.relative_to(root)
    except ValueError:
        relative = Path(target.name)
    base = backup_root / relative
    parent = base.parent
    if not _is_dir(parent):
        return None
    prefix = f"{base.name}."
    candidates: list[Path] = []
    try:
        entries = list(parent.iterdir())
    except OSError:
        return None
    real_backup_root = _real(backup_root)
    if not _within(real_backup_root, root) or _norm(real_backup_root) == _norm(root):
        return None
    for entry in entries:
        if not entry.name.startswith(prefix) or not entry.name.endswith(".bak"):
            continue
        if entry.is_symlink() or not entry.is_file():
            continue
        try:
            if not _within(_real(entry), real_backup_root):
                continue
        except OSError:
            continue
        candidates.append(entry)

    def _order(path: Path) -> tuple[str, int]:
        stem = path.name[:-4] if path.name.endswith(".bak") else path.name
        base, separator, tail = stem.rpartition("-")
        if separator and tail.isdigit():
            return base, int(tail)
        return stem, 0

    return max(candidates, key=_order) if candidates else None


def _restore_backup(target: Path, backup: Path, root: Path) -> Path | None:
    """撤销：把备份内容发布回目标，**同样按版本条件**（K4D-FIX）。

    版本条件有**两个来源**，取哪个由那份备份旁边有没有"发布后身份"决定：

    * 有（`_record_published` 记的）：``expected`` 就是**我们上次发布出去的那一版**。
      目标不是那一版 ⇒ 用户（或别的程序）在我们写完以后又改过它，那是**更新的**内容，
      拿旧副本盖掉它就是丢数据 ⇒ 中止（``fs_undo_target_changed``）。目标已经被删掉
      （路径上什么都没了）不算"更新的版本"，照旧恢复——那正是撤销想做的事。
    * 没有（本次改动之前拍的历史备份）：退回旧判据"恢复期间没人动过它"
      （进入守卫时现取当前版本），否则升级用户的历史备份会一夜之间全撤不回来。

    守卫全程持有，发布时按句柄身份再核一次，所以"核完到发布之间被别人改过"同样中止。

    回退快照的边界在这里：`fs_undo` 走备份链的那条成功路径**不经过** `_write_file`
    （它自己 staging + 发布），少了这个钩子就等于"agent 自己撤了一次单文件，回合级
    `/undo` 却以为这一轮没动过它"。

    撤销本身也备份当前状态（可逆），那份备份同样记下"这次恢复发布出去的是哪一版"，
    于是"撤销的撤销"与普通撤销受同一个判据保护。
    """
    _ensure_parent(target, root)
    with _write_lock_for(target):
        published = _published_identity(backup)
        try:
            if published is None:
                expected = os_transaction.version_of(target)
            elif os.path.lexists(str(target)):
                expected = published
            else:
                expected = os_transaction.MISSING   # 路径空了：没有"更新的版本"可盖
        except os_transaction.VersionError as exc:
            raise ToolError(str(exc), code=exc.code) from exc
        try:
            # 备份放在**守卫之内**：版本不符要在"拍当前状态副本"之前就中止，
            # 否则每次被拒都在备份链尾部留一份"和当前内容一样"的副本，下一次
            # 撤销会挑中它、报成功却什么都没变（用户再也撤不回真正的那一版）。
            # 但它仍在**回退快照边界之外**：备份失败不等于这次撤销动过文件。
            with os_transaction.VersionGuard(target, expected) as guard:
                current_backup = _backup_existing(target, root)
                with _rewind_boundary(target):
                    staged = os_transaction.stage_from(backup, target)
                    landed = guard.publish(staged)
        except os_transaction.VersionError as exc:
            raise _restore_version_error(target, exc, published) from exc
        except OSError as exc:
            raise ToolError(f"撤销失败（{type(exc).__name__}）", code="fs_write_failed") from exc
        _record_published(current_backup, landed)
    return current_backup


def _restore_version_error(target: Path, exc, published) -> ToolError:
    """恢复被版本条件挡下时的那句话：是"用户后来改过"就说清，其它照旧透传。

    只有**有发布记录**且目标仍在盘上时才改口径：那种情形下真正的理由是"它比我们写的
    那一版更新"，说"读之后被改过，请重新读一遍再改"会让用户以为要重新读文件再撤销。
    """
    if (published is not None and exc.code == os_transaction.CODE_CHANGED
            and os.path.lexists(str(target))):
        return ToolError(
            f"{target.name} 在我们上次写完以后又被改过了（盘上不是我们发布的那一版），"
            "所以这次撤销没有执行，也没有动任何文件：那份更新的内容还在原处。"
            "确实要回到旧版本，请先明确告诉我要用哪一份备份覆盖它。",
            code=FS_UNDO_TARGET_CHANGED)
    return ToolError(str(exc), code=exc.code)


# ---------------------------------------------------------------- 移动（fs_move）
#
# 事务硬顺序（SPEC §4，改之前先读完）：
#   ① 源先拒链接再 realpath → 工作区 ∪ 只读根；目标走 resolve_workspace_path；
#   ② 源体检：普通文件 / 非链接 / 非设备 / 非保护区 / 非备份区 / 不超限；
#   ③ lexists(target) 已存在则拒绝，source == target 拒绝；
#   ④ _ensure_parent + _atomic_copy，核对字节数；
#   ⑤ 备份源到 .feiyu-backup/_moved/，再写 _moves/*.json journal；
#   ⑥ TOCTOU 复核 (dev, ino, size, mtime_ns)，一致才 os.unlink(源)，失败回滚新目标。
#
# **不用 os.rename / shutil.move**：跨卷 rename 会退化成整份复制且不可中断，
# shutil.move 在目标已存在时行为依平台而异（Windows 直接抛），两者都拿不到
# 「先备份、再复核、可回滚」的中间态。撤销走 journal，不靠猜备份名。

def _move_allowed_roots(root, roots) -> tuple[Path, ...]:
    """源允许的范围：唯一工作区 + 只读根（后者为空时只剩工作区）。"""
    values = [_workspace_root(root)]
    for item in tuple(roots or ()):
        try:
            values.append(_real(item))
        except OSError:
            continue
    seen: set[str] = set()
    out: list[Path] = []
    for path in values:
        key = _norm(path)
        if key in seen:
            continue
        seen.add(key)
        out.append(path)
    return tuple(out)


def _move_source_message(allowed) -> str:
    names = "、".join(str(path) for path in allowed) or "（当前没有可用目录）"
    return f"源文件不在可移动范围里（只能是工作区或只读白名单里的文件：{names}）"


def resolve_move_source(raw, root=None, roots=()) -> Path:
    """把模型给的**源**路径解析成真实路径；链接/设备名/备份区/范围外一律拒绝。

    与 :func:`resolve_workspace_path` 的差别只有两点：允许的根多了只读白名单，
    并且在 realpath **之前**先拒链接（真移走的东西不能是别人指过去的）。
    """
    allowed = _move_allowed_roots(root, roots)
    workspace = allowed[0]
    text = str(raw or "").strip().strip('"\'')
    if not text:
        raise ToolError("没有给出源文件路径", code="fs_no_path")
    if text.endswith(("/", "\\")):
        raise ToolError("这是目录路径，移动只接受单个文件", code="fs_is_directory")
    candidate = Path(os.path.expandvars(text)).expanduser()
    if candidate.is_absolute():
        _check_parts(candidate.parts[1:])
    else:
        _check_parts(candidate.parts)
        relative = candidate
        candidate = workspace / relative
        if not os.path.lexists(str(candidate)) and len(allowed) > 1:
            # 相对路径先按工作区解析，工作区里没有才依次试只读根（与 fs_read 同口径）
            matches = [base / relative for base in allowed[1:]
                       if os.path.lexists(str(base / relative))]
            if matches:
                candidate = matches[0]
    if _is_link_like(candidate):
        raise ToolError("这是一个链接（符号链接/目录联接），移动不跟随链接",
                        code="fs_move_link")
    source = _real(candidate)
    if _device_name(source) or _device_in_path(source):
        raise ToolError("Windows 设备名不能当文件路径", code="fs_outside_workspace")
    if _invalid_absolute_path(source):
        raise ToolError("文件名/目录名不合法（尾点、尾空格或非法字符）", code="fs_invalid_name")
    for base in allowed:
        if _within(source, _real(base / BACKUP_DIR_NAME)):
            raise ToolError("备份区里的文件不能移动", code="fs_outside_workspace")
    if not any(_within(source, base) for base in allowed):
        raise ToolError(_move_source_message(allowed), code="fs_outside_workspace")
    return source


def _moved_backup_root(root: Path) -> Path:
    """``<备份区>/_moved``：移动的原样备份，与 ``.bak`` 恢复链互不干扰。"""
    backup_root = _ensure_backup_root(root)
    moved = backup_root / MOVED_BACKUP_DIR_NAME
    return _ensure_under(backup_root, moved, "移动备份目录")


def _journal_root(root: Path) -> Path:
    """``<备份区>/_moves``：移动事务日志的根（撤销的唯一依据）。"""
    backup_root = _ensure_backup_root(root)
    journal = backup_root / MOVE_JOURNAL_DIR_NAME
    return _ensure_under(backup_root, journal, "移动日志目录")


def _journal_key(target) -> str:
    """目标路径的稳定短哈希：一条目标路径一个日志桶，撤销不必扫全目录。"""
    return hashlib.sha256(_norm(str(target)).encode("utf-8")).hexdigest()[:16]


def _journal_dir(root: Path, target, *, create: bool) -> Path | None:
    """该目标路径的日志目录；``create=False`` 时不建目录（撤销/写入之外的读路径）。"""
    if not create:
        backup_root = root / BACKUP_DIR_NAME
        base = backup_root / MOVE_JOURNAL_DIR_NAME
        if not _is_dir(base) or _is_link_like(base):
            return None
        real_base = _real(base)
        if not _within(real_base, backup_root) or not _within(real_base, root):
            return None
        bucket = real_base / _journal_key(target)
        if not _is_dir(bucket) or _is_link_like(bucket):
            return None
        return bucket
    base = _journal_root(root)
    return _ensure_under(base, base / _journal_key(target), "移动日志目录")


def _ensure_under(parent: Path, path: Path, label: str) -> Path:
    """建出目录并复核 realpath 仍在 ``parent`` 里（防被联接点带出去）。"""
    if os.path.lexists(str(path)) and not _is_dir(path):
        raise ToolError(f"{label}被同名文件占用，无法写入", code="fs_write_failed")
    try:
        path.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise ToolError(f"创建{label}失败（{type(exc).__name__}）", code="fs_write_failed") from exc
    real_path = _real(path)
    if not _within(real_path, parent):
        raise ToolError(f"{label}被链接带出了备份区，已拒绝", code="fs_outside_workspace")
    return real_path


def _move_backup_path(target: Path, root: Path) -> Path:
    moved_root = _moved_backup_root(root)
    try:
        relative = target.relative_to(root)
    except ValueError:
        relative = Path(target.name)
    base = moved_root / relative
    base.parent.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime(_BACKUP_STAMP_FORMAT)
    candidate = base.with_name(f"{base.name}.{stamp}.bak")
    counter = 0
    while os.path.lexists(str(candidate)):
        counter += 1
        candidate = base.with_name(f"{base.name}.{stamp}-{counter}.bak")
    return candidate


def _write_journal(root: Path, entry: dict) -> Path:
    journal_dir = _journal_dir(root, Path(str(entry.get("target") or "")), create=True)
    stamp = datetime.now(timezone.utc).strftime(_BACKUP_STAMP_FORMAT)
    candidate = journal_dir / f"move-{stamp}.json"
    counter = 0
    while os.path.lexists(str(candidate)):
        counter += 1
        candidate = journal_dir / f"move-{stamp}-{counter}.json"
    payload = json.dumps(entry, ensure_ascii=False, indent=2).encode("utf-8")
    try:
        _atomic_write_bytes(candidate, payload)
    except OSError as exc:
        raise ToolError(f"写移动日志失败（{type(exc).__name__}）", code="fs_write_failed") from exc
    return candidate


def _read_journal(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and data.get("kind") == "move" else None


def _iter_journals(root: Path, target: Path) -> list[tuple[Path, dict]]:
    """只读**这条目标路径**名下的日志目录（按目标哈希分桶，撤销成本与搬过几次无关）。"""
    journal_dir = _journal_dir(root, target, create=False)
    if journal_dir is None:
        return []
    out: list[tuple[Path, dict]] = []
    try:
        entries = sorted(journal_dir.glob("move-*.json"))
    except OSError:
        return out
    for path in entries:
        if _is_link_like(path) or not path.is_file():
            continue
        entry = _read_journal(path)
        if entry is not None:
            out.append((path, entry))
    return out


def _same_path(left, right) -> bool:
    return _norm(str(left)) == _norm(str(right))


def _live_move_journal(root: Path, target: Path) -> tuple[Path, dict] | None:
    """该目标路径**未撤销且未回滚**的最新一条移动日志（撤销的唯一入口）。"""
    found: tuple[Path, dict] | None = None
    for path, entry in _iter_journals(root, target):
        if entry.get("undone_at") or entry.get("rolled_back_at"):
            continue
        if not _same_path(entry.get("target") or "", target):
            continue
        found = (path, entry)  # 文件名按 UTC 时间戳排序，后者更新
    return found


def _undone_move_journal(root: Path, target: Path) -> bool:
    for _path, entry in _iter_journals(root, target):
        if not entry.get("undone_at"):
            continue
        if _same_path(entry.get("target") or "", target):
            return True
    return False


def _mark_journal(path: Path, **fields) -> None:
    entry = _read_journal(path)
    if entry is None:
        return
    entry.update(fields)
    try:
        _atomic_write_bytes(
            path, json.dumps(entry, ensure_ascii=False, indent=2).encode("utf-8"))
    except OSError:
        pass  # 标记失败不改判结果：回滚与撤销本身已经做完


def _rollback_move(target: Path, backup: Path | None, journal: Path | None, reason: str,
                   *, target_token=None) -> tuple[bool, str]:
    """回滚一次没走完的移动：撤本事务发布的新目标、按结果处理备份、把日志标成已回滚。

    删目标走 :func:`_drop_published_target`——**归属与内容双确认**，且这是唯一的判据：
    事务中途目标被别人换掉（归属不符）或**原地改写**（同 inode、内容已变）时回滚一个字
    都不碰，因为删别人的内容比留一个多余文件糟得多，而那份内容不在任何备份里。整段在
    目标路径的进程内锁里（锁可重入，``fs_move`` 已经持有时不会自锁）。

    返回 ``(freed, verdict)``：``freed`` 是 ``target`` 这个位置**现在是不是空的**——``True``
    才算「新文件撤掉了」，调用方只有拿到 ``True`` 才能对用户说「已撤销新文件」；
    ``verdict`` 是 :func:`_drop_published_target` 的结论，调用方据此区分「删不掉」还是
    「那份已经不是我们发布的」两种截然不同的情况，文案不许混用。

    备份只在目标真被撤掉之后才删：留着一份目标时，这次移动的备份是事后唯一的线索
    （内容从哪来、原本是什么），跟着删掉等于把线索也毁了。
    """
    with _write_lock_for(target):
        removed, verdict = _drop_published_target(target, target_token)
        still_there = os.path.lexists(str(target))
        if journal is not None:
            _mark_journal(
                journal,
                rolled_back_at=datetime.now(timezone.utc).strftime(_BACKUP_STAMP_FORMAT),
                rollback_reason=reason,
                rollback_target_verdict=verdict,
                target_removed=bool(removed),
                target_leftover=bool(still_there),
            )
        if still_there:
            return False, verdict
        if backup is not None:
            _quiet_unlink(backup)
        return True, verdict


def _move_failure(target: Path, freed: bool, verdict: str, headline: str, code: str,
                  *, source_tail: str = "源文件没有动") -> ToolError:
    """按回滚的**真实结果**写失败文案：删掉了才说「已撤销新文件」。

    ``freed`` / ``verdict`` 是 :func:`_rollback_move` 的返回值。目标还在时分两种说：
    路径上那份**不是本事务发布的**（被换掉 / 被原地改写）要说「留了一份我们不认识的内容，
    没有删除」——把它说成「多余的文件，请确认后删除」等于让用户删掉别人的内容；真的是
    自己的、只是删不掉（占用/权限），才说「多余的文件，请确认后删除」。
    """
    if freed:
        return ToolError(f"{headline}，已撤销新文件，{source_tail}", code=code)
    if verdict in TARGET_NOT_OURS:
        return ToolError(
            f"{headline}，{target} 留了一份我们不认识的内容（已被别的写入换掉或原地改过，"
            f"不是本事务发布的那一份），没有删除，{source_tail}",
            code=code,
        )
    return ToolError(
        f"{headline}，{source_tail}，但在 {target} 留了一份多余的文件，请确认后删除",
        code=code,
    )


def _ensure_move_parent(source: Path, allowed) -> None:
    """撤销时重建源的父目录，并复核 realpath 仍在允许范围内。"""
    try:
        source.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise ToolError(f"创建目录失败（{type(exc).__name__}）", code="fs_write_failed") from exc
    real_parent = _real(source.parent)
    if not any(_within(real_parent, base) for base in allowed):
        raise ToolError(_move_source_message(allowed), code="fs_outside_workspace")


def _text_arg(args: dict, key: str) -> str:
    value = args.get(key, "")
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ToolError(f"{key} 必须是文本", code="fs_invalid_argument")
    return value


def _encode_text(text: str) -> bytes:
    try:
        return text.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ToolError("文本不是合法的 UTF-8", code="fs_decode") from exc


def _read_text_file(target: Path) -> tuple[str, "object"]:
    """读文本 + 它的真实形态（编码/BOM/换行）；二进制与错编码明确拒绝。

    K4C（F1）：以前这里硬编码 UTF-8，于是编辑一个 GB18030 的 CSV 会在**读**这一步就
    报「编码不支持」——用户手里那些国产软件导出的表格全都改不了。现在解码交给
    ``fs_structured.decode_bytes``（同一套 UTF-8/BOM/UTF-16/GB18030 判定），写回时按
    检测到的编码与 BOM 原样编码，`fs_edit` 因此不会把文件悄悄变成另一种编码。
    """
    from . import fs_structured as fsx

    if not target.exists():
        raise ToolError("文件不存在", code="fs_not_found")
    if target.is_dir():
        raise ToolError("这是一个目录，请用 fs_list 查看", code="fs_is_directory")
    try:
        with open(target, "rb") as handle:
            data = handle.read(WRITE_MAX_BYTES + 1)
    except OSError as exc:
        raise ToolError(f"读取失败（{type(exc).__name__}）") from exc
    if len(data) > WRITE_MAX_BYTES:
        raise ToolError(f"文件超过 {WRITE_MAX_BYTES // 1024} 千字节上限，没有编辑", code="fs_write_too_large")
    try:
        return fsx.decode_bytes(data)
    except fsx.StructuredError as exc:
        raise ToolError(str(exc), code=exc.code) from exc


def _encode_for(target: Path, text: str, meta) -> bytes:
    """按原文件的编码 + BOM 写回；表示不了新文字就明确拒绝（不偷换编码）。"""
    from . import fs_structured as fsx

    try:
        return fsx.encode_text(text, meta)
    except fsx.StructuredError as exc:
        raise ToolError(f"{target.name}：{exc}", code=exc.code) from exc


def _read_docx_bytes(target: Path) -> bytes:
    """整份 .docx 读进内存（上限在读之前就查，不把超大文件拉进内存）。

    上限口径与 ``docx_edit`` / ``attachments`` 一致（20MB）：Word 文档是压缩包，
    带图的简历常常几百 KB，**不能**沿用文本编辑那条 256 KB 上限。
    """
    if not target.exists():
        raise ToolError("文件不存在", code="fs_not_found")
    if target.is_dir():
        raise ToolError("这是一个目录，请用 fs_list 查看", code="fs_is_directory")
    limit = docx_edit.MAX_DOCX_BYTES
    try:
        size = target.stat().st_size
    except OSError as exc:
        raise ToolError(f"读取失败（{type(exc).__name__}）") from exc
    if size > limit:
        raise ToolError(
            f"Word 文件超过 {limit // (1024 * 1024)}MB，没有编辑", code="docx_too_large")
    try:
        with open(target, "rb") as handle:
            return handle.read(limit + 1)
    except OSError as exc:
        raise ToolError(f"读取失败（{type(exc).__name__}）") from exc


def _source_token(target: Path) -> object:
    """读之前的期望版本：四元组或 ``MISSING``；**取不到就抛**（K4D-FIX）。

    返回 ``None`` 表示"不设防"是旧的漏洞：读不到版本信息时正该停手，因为版本条件
    取不到的写入等于闭着眼睛覆盖别人的内容。
    """
    try:
        return os_transaction.version_of(target)
    except os_transaction.VersionError as exc:
        raise ToolError(str(exc), code=exc.code) from exc


def _check_source_unchanged(target: Path, token, *, action: str = "编辑") -> None:
    """提交前复核（**同进程写面**的最后一道软检查；跨进程由发布面的守卫负责）。

    真正的强判据在 :class:`os_transaction.VersionGuard`：它从读之前就把目标的一个
    句柄握在手里（Windows 上其它进程**打不开写**），发布时再按句柄身份核对。这里
    只是给调用方一个"早早说清为什么不动手"的位置（例如注册表里的编辑前置条件）。
    """
    if token is None or token is os_transaction.MISSING:
        return
    current = _source_token(target)
    if current == token:
        return
    raise ToolError(
        f"{target.name} 在读取之后被别的程序改过了：{action}没有写入（原件保持别人那一版）。"
        "继续用旧内容写会把别人的改动盖掉，请重新读一遍确认后再改",
        code="fs_file_changed_on_disk")


def _write_error_text(exc) -> str:
    """写失败的**人话**：占用与权限要分开说，别让用户去"修文件"修一个没坏的文件。"""
    if isinstance(exc, PermissionError) and getattr(exc, "winerror", 0) in (32, 33):
        return "写入失败：文件正被别的程序占用（先关掉占用它的程序再试）"
    if isinstance(exc, PermissionError):
        return "写入失败：没有修改这个文件的权限（只读属性或权限不足）"
    return f"写入失败（{type(exc).__name__}）"


def _nearest_line(text: str, needle: str) -> tuple[int, str] | None:
    lines = text.splitlines()
    if not lines:
        return None
    probe = needle.strip().splitlines()[0] if needle.strip() else needle
    best_line = 1
    best_ratio = -1.0
    for number, line in enumerate(lines, 1):
        ratio = difflib.SequenceMatcher(None, probe, line).ratio()
        if ratio > best_ratio:
            best_line, best_ratio = number, ratio
    return best_line, lines[best_line - 1]


def _count_occurrences(text: str, needle: str) -> int:
    """按**重叠**口径计数：``aa`` 在 ``aaa`` 里算 2 次（唯一性判定要保守）。"""
    count = 0
    start = 0
    while True:
        index = text.find(needle, start)
        if index < 0:
            return count
        count += 1
        start = index + 1


def fs_write(args: dict, root=None) -> ToolOutcome:
    """创建/覆写工作区内的 UTF-8 文本文件（原子写 + 旧内容备份）。

    ``expected`` 跟着**授权结论**走（2026-11-01）：这次免确认放行的凭据如果是"目标还
    不存在"（`workspace` 档的新建豁免），提交面就按 ``MISSING`` 走排他创建——目标在
    授权之后出现时中止且不覆盖（见 :func:`_authorized_new_file`）。其余入口（`always`
    档、`fs_edit`/补丁那种读改写链）各自带自己的版本条件，行为不变。
    """
    workspace = _workspace_root(root)
    target = resolve_workspace_path(args.get("path"), workspace)
    content = _text_arg(args, "content")
    data = _encode_text(content)
    if len(data) > WRITE_MAX_BYTES:
        raise ToolError(
            f"内容超过 {WRITE_MAX_BYTES // 1024} 千字节上限，没有写入",
            code="fs_write_too_large",
        )
    if "\x00" in content:
        raise ToolError("这不是文本内容（含二进制内容），没有写入", code="fs_binary")
    status = (f"✍️ 正在写入：{target}",)
    new_file_only = _authorized_new_file()
    expected = os_transaction.MISSING if new_file_only else None
    try:
        backup = _write_file(target, data, workspace, expected=expected)
    except ToolError as exc:
        if new_file_only and exc.code == os_transaction.CODE_CHANGED:
            raise ToolError(_appeared_text(target), code=exc.code) from None
        raise
    body = f"已写入：{target}\n字节数：{len(data)}"
    if backup is not None:
        body += f"\n原内容备份：{backup}"
    return ToolOutcome(body, True, status)


def fs_edit(args: dict, root=None) -> ToolOutcome:
    """定点替换：old_text 必须恰好出现一次，再走与 fs_write 相同的原子写通道。"""
    workspace = _workspace_root(root)
    target = resolve_workspace_path(args.get("path"), workspace)
    old_text = _text_arg(args, "old_text")
    new_text = _text_arg(args, "new_text")
    if not old_text:
        raise ToolError("old_text 不能为空", code="fs_empty_old_text")
    for label, value in (("old_text", old_text), ("new_text", new_text)):
        if len(_encode_text(value)) > EDIT_TEXT_MAX_BYTES:
            raise ToolError(
                f"{label} 超过 {EDIT_TEXT_MAX_BYTES // 1024} 千字节上限，没有编辑",
                code="fs_write_too_large",
            )
    if docx_edit.is_docx_path(target):
        return _fs_edit_docx(target, old_text, new_text, workspace)
    _refuse_uneditable_format(target)

    # 「读 → 唯一匹配校验 → 生成新全文 → 写」必须是**一段**：读在锁外时，另一个写者可以
    # 在读到旧文本之后写入新文本，本次编辑再用旧快照把它整份盖掉并报成功（丢的是别人的
    # 更新）；文件刚被 fs_move 移走时，编辑还能把旧路径凭空重建出来。整段放进该路径的
    # 进程内写锁里，``_write_file`` 里面再取一次同一把锁是安全的（``RLock`` 可重入）。
    with _write_lock_for(target):
        token = _source_token(target)
        text, meta = _read_text_file(target)
        occurrences = _count_occurrences(text, old_text)
        if occurrences == 0:
            hint = _nearest_line(text, old_text)
            if hint is None:
                message = "没有找到要替换的文本（文件是空的）"
            else:
                line_no, snippet = hint
                message = f"没有找到要替换的文本。最接近的是第 {line_no} 行：{snippet[:80]}"
            raise ToolError(message, code="fs_ambiguous_edit")
        if occurrences > 1:
            raise ToolError(
                f"要替换的文本出现了 {occurrences} 次，请提供更长的上下文让它唯一",
                code="fs_ambiguous_edit",
            )

        index = text.index(old_text)
        line_no = text.count("\n", 0, index) + 1
        new_content = text[:index] + new_text + text[index + len(old_text):]
        # 按**原文件的编码 + BOM** 写回（GB18030 的文件改完还是 GB18030）。
        data = _encode_for(target, new_content, meta)
        if len(data) > WRITE_MAX_BYTES:
            raise ToolError(
                f"编辑后文件超过 {WRITE_MAX_BYTES // 1024} 千字节上限，没有写入",
                code="fs_write_too_large",
            )
        # NUL 判据看**文本**不看写回的字节：UTF-16 的编码天然含 0x00，拿字节判会把
        # 一份正常的 UTF-16 文本当成二进制拒掉（读得出来却改不了）。
        if "\x00" in new_content:
            raise ToolError("这不是文本内容（含二进制内容），没有写入", code="fs_binary")
        backup = _write_file(target, data, workspace, expected=token)

    lines = text.splitlines()
    before = lines[line_no - 2] if line_no >= 2 and line_no - 2 < len(lines) else ""
    end_line = text.count("\n", 0, index + len(old_text)) + 1
    after = lines[end_line] if end_line < len(lines) else ""
    body = (
        f"已在 {target} 替换第 {line_no} 行。\n"
        f"上下文：\n{_clip(before, 100)}\n{_clip(after, 100)}"
    )
    shape = _text_shape_note(meta)
    if shape:
        body += f"\n{shape}"
    if backup is not None:
        body += f"\n原内容备份：{backup}"
    return ToolOutcome(body, True, (f"✂️ 正在编辑：{target}",))


def _text_shape_note(meta) -> str:
    """编辑后的形态交代：原编码不是 UTF-8 / 带 BOM / 换行方式，如实告诉用户。"""
    from . import fs_structured as fsx

    summary = fsx.meta_summary(meta)
    if not summary:
        return ""
    return f"保持原文件形态：{summary}"


def _refuse_uneditable_format(target: Path) -> None:
    """Office / PDF 的字节不是"一段文本"：在这里明确拒绝，别让它们走文本改写。"""
    from . import ooxml_edit as ox
    from . import pdf_document as pdf

    if pdf.is_pdf_path(target):
        raise ToolError(
            "PDF 不支持原地编辑：改变内容要重建整份文件的对象结构，"
            "而把页面栅格化重打印会把可选择的文字变成图片，那是冒充原文编辑。"
            "要改内容请编辑源文件（.docx/.xlsx/.pptx/.md）再重新导出 PDF；"
            "本工具对这份 PDF **没有写入任何字节**",
            code="pdf_edit_unsupported")
    if ox.suffix_kind(target) in ("xlsx", "pptx"):
        raise ToolError(
            "表格/幻灯片请用 fs_office_edit（它按单元格/幻灯片定点改，"
            "并保留样式、图片、关系与宏）；fs_edit 只改纯文本与 Word 正文",
            code="office_use_office_edit")


def _fs_edit_docx(target: Path, old_text: str, new_text: str, root: Path) -> ToolOutcome:
    """Word 文档的定点改：**同一把路径锁 + 同一个 ``_write_file`` 提交**。

    写法一个字都没换：读 → 生成新内容 → :func:`_write_file`（备份 + 同目录临时文件
    + ``os.replace``）。所以 ``.feiyu-backup`` 与 ``fs_undo`` 对 .docx 与对文本完全
    同一条路——这里不新增任何绕过备份的写入口。
    """
    with _write_lock_for(target):
        token = _source_token(target)
        data = _read_docx_bytes(target)
        try:
            result = docx_edit.replace_docx_text(data, old_text, new_text)
        except docx_edit.DocxEditError as exc:
            raise ToolError(str(exc), code=exc.code) from exc
        backup = _write_file(target, result.data, root, expected=token)

    body = (
        f"已在 {target} 的 Word 正文里替换（只改文字，样式/图片/表格结构没动）。\n"
        f"改前：{_clip(result.before_text, 100)}\n"
        f"改后：{_clip(result.after_text, 100)}\n"
        f"上下文：\n{_clip(result.prev_text, 100)}\n{_clip(result.next_text, 100)}"
    )
    if result.merge_note:
        body += f"\n{result.merge_note}"
    if backup is not None:
        body += f"\n原内容备份：{backup}"
    return ToolOutcome(body, True, (f"✂️ 正在编辑：{target}",))


def _raw_target_candidate(raw, workspace: Path) -> Path | None:
    """模型提交的目标路径**未解析**的样子（用来查悬空链接：realpath 之后它就不见了）。"""
    text = str(raw or "").strip().strip('"\'')
    if not text:
        return None
    candidate = Path(os.path.expandvars(text)).expanduser()
    return candidate if candidate.is_absolute() else workspace / candidate


def fs_move(args: dict, root=None, roots=()) -> ToolOutcome:
    """把**一个**普通文件移到工作区内：复制 + 校验 + 备份 + journal + 删源。"""
    workspace = _workspace_root(root)
    source = resolve_move_source(args.get("source"), workspace, roots)
    if not os.path.lexists(str(source)):
        raise ToolError("源文件不存在", code="fs_not_found")
    if _is_dir(source):
        raise ToolError("这是目录，移动只接受单个文件（不做目录搬迁）", code="fs_is_directory")
    if _is_link_like(source):
        raise ToolError("这是一个链接（符号链接/目录联接），移动不跟随链接",
                        code="fs_move_link")
    if _is_protected(source):
        raise ToolError("这是系统目录里的文件，不能移动", code="fs_outside_workspace")
    try:
        info = os.lstat(str(source))
    except OSError as exc:
        raise ToolError(f"读取源文件失败（{type(exc).__name__}）", code="fs_not_found") from exc
    if not stat.S_ISREG(info.st_mode):
        raise ToolError("这不是普通文件，不能移动", code="fs_move_not_file")
    if int(info.st_size) > MOVE_MAX_BYTES:
        raise ToolError(
            f"文件超过 {MOVE_MAX_BYTES // (1024 * 1024)} 兆字节上限，没有移动",
            code="fs_move_too_large",
        )

    target = resolve_workspace_path(args.get("target"), workspace)
    if _same_path(source, target):
        raise ToolError("源和目标是同一个位置，不用移动", code="fs_same_path")
    raw_target = _raw_target_candidate(args.get("target"), workspace)
    # lexists 而不是 exists：**悬空链接**占着这个位置也算「已有东西」，不许覆盖。
    # 未解析的原始路径也要查一遍——悬空链接 realpath 之后会变成它的（不存在的）
    # 目标路径，只查解析结果等于把「链接占位」放过去。
    if (os.path.lexists(str(target))
            or (raw_target is not None and os.path.lexists(str(raw_target)))):
        raise ToolError("目标位置已经有东西了（移动不覆盖）", code="fs_target_exists")

    # 建目录在锁外（它只碰目标的父目录，与「谁先抢到目标名字」无关）。
    _ensure_parent(target, workspace)

    # 源与目标**两把**锁一起持，按锁键排序取。只锁目标是不够的：``fs_write`` 持的是它
    # 自己那条路径（也就是本次的**源**）的锁，两者完全不互斥——它能在「源 lstat 之后、
    # 删源之前」把新内容写进源，随后被 unlink 送走，那内容不在任何备份里（移动备份的是
    # 它覆盖之前的旧内容）。锁内以这一次 lstat 为判定依据（锁外那次只用来快速失败）。
    with _write_locks(source, target):
        return _move_under_lock(source, target, raw_target, workspace)


def _move_under_lock(source: Path, target: Path, raw_target: Path | None,
                     workspace: Path) -> ToolOutcome:
    """移动的事务主体：**调用方已持有 源 + 目标 的进程内写锁**。

    K5：锁内动手之前是**真实**的检查点（取消在这里停下时磁盘一个字节都没变）；
    之后的"写日志 + 备份 + 改名"是不可中断的命名段——半截的移动比"多做一步"危险。
    """
    tx.checkpoint('移动文件之前')
    try:
        info = os.lstat(str(source))
    except OSError as exc:
        raise ToolError(f"读取源文件失败（{type(exc).__name__}），源文件没有动",
                        code="fs_not_found") from exc
    if not stat.S_ISREG(info.st_mode):
        raise ToolError("这不是普通文件，不能移动", code="fs_move_not_file")
    size = int(info.st_size)
    if size > MOVE_MAX_BYTES:
        raise ToolError(
            f"文件超过 {MOVE_MAX_BYTES // (1024 * 1024)} 兆字节上限，没有移动",
            code="fs_move_too_large",
        )
    identity = _identity(info)

    if (os.path.lexists(str(target))
            or (raw_target is not None and os.path.lexists(str(raw_target)))):
        raise ToolError("目标位置已经有东西了（移动不覆盖）", code="fs_target_exists")
    # 复制也在锁内：staged 的内容必须与上面这份 identity 描述的是同一份文件，
    # 否则「复核源没变」通过之后搬走的仍是别人的新内容。
    try:
        staged = _stage_copy(source, target.parent, target.name)
    except OSError as exc:
        raise ToolError(
            f"复制失败（{type(exc).__name__}），源文件没有动", code="fs_move_failed") from exc
    try:
        copied = int(staged.stat().st_size)
    except OSError as exc:
        _quiet_unlink(staged)
        raise ToolError(
            f"复制失败（{type(exc).__name__}），源文件没有动", code="fs_move_failed") from exc
    # 提交必须是「不存在才创建」：上面的 lexists 只是快速失败，真正防覆盖的是这一步。
    # 两个调用同时搬向同一个目标时，这里只有一个能拿到名字，另一个如实报 fs_target_exists。
    try:
        target_token = _commit_new_file(staged, target)
    except FileExistsError:
        raise ToolError("目标位置已经有东西了（移动不覆盖）",
                        code="fs_target_exists") from None
    except OSError as exc:
        raise ToolError(
            f"复制失败（{type(exc).__name__}），源文件没有动",
            code="fs_move_failed") from exc
    if copied != size:
        freed, verdict = _rollback_move(target, None, None, "copy_mismatch",
                                        target_token=target_token)
        raise _move_failure(target, freed, verdict, "复制出来的字节数和源不一致",
                            "fs_move_copy_mismatch")
    try:
        target_info = os.lstat(str(target))
    except OSError as exc:
        freed, verdict = _rollback_move(target, None, None, "target_meta_failed",
                                        target_token=target_token)
        raise _move_failure(target, freed, verdict, f"读取新文件失败（{type(exc).__name__}）",
                            "fs_move_failed") from exc
    # 发布之后、读身份之前目标被别人换掉了：按路径读到的身份**不是**本事务创建的
    # 那一个，此时记下来的「目标身份」是别人的文件。绝不能报移动成功——回滚只会删
    # 自己创建的那个 inode（路径上已是别人的，归属不符就不删），源一个字不动。
    if not _token_matches(target_info, target_token):
        _rollback_move(target, None, None, "target_replaced", target_token=target_token)
        raise ToolError(
            "目标在提交之后被别的写入换掉了（不是本事务创建的那一份），本事务没有删别人的"
            f"文件，源文件没有动；{target} 现在放的是别人的文件，请确认后重试",
            code="fs_move_target_replaced",
        )
    # 同 inode **原地覆写**（``file.write()`` 不走 ``os.replace``）：归属凭据的 (dev, ino)
    # 对得上，但 size/mtime 已经不是发布时那份了。旧实现只比 inode，会把它当成「还是我的」，
    # 记下改写后的身份，随后删源——撤销时又认为「目标未改变」，用旧备份恢复并把这份改过的
    # 目标删掉。发布凭据的四元组就是为这一步准备的。
    if not _identity_unchanged(target_info, target_token):
        freed, verdict = _rollback_move(target, None, None, "target_modified",
                                        target_token=target_token)
        raise _move_failure(
            target, freed, verdict,
            "目标在提交之后被别的写入改过（大小或修改时间变了），没有删别人的改动",
            "fs_move_target_modified")
    target_identity = _identity(target_info)

    # 删源之前的**任何**一步失败（备份目录被占、备份不一致、日志写不进去）都要把本事务
    # 已经落盘的目标撤掉：否则源还在、目标多出来一个、又没有日志可撤销，重试会永远卡在
    # fs_target_exists。回滚的结果决定文案：目标没真删掉就不能说「已撤销新文件」。
    #
    # 这里**不再按失败原因决定传不传凭据**：以前「内容已经变了」的几条分支传 ``None``
    # 表示「别删」，别处又传真凭据让 ``_unlink_owned`` 只比 inode——成功路径加了四项、
    # 失败分支漏了。现在一律把发布凭据交给 :func:`_drop_published_target`，删不删由它一处判。
    backup: Path | None = None
    journal: Path | None = None
    reason = "setup_failed"
    try:
        backup = _move_backup_path(target, workspace)
        reason = "backup_failed"
        try:
            backup_bytes = _atomic_copy(source, backup)
        except OSError as exc:
            raise ToolError(f"备份源文件失败（{type(exc).__name__}）",
                            code="fs_move_failed") from exc
        if backup_bytes != size:
            reason = "backup_mismatch"
            raise ToolError("备份的字节数和源不一致", code="fs_move_copy_mismatch")
        reason = "journal_failed"
        journal = _write_journal(workspace, {
            "kind": "move",
            "version": 1,
            "created_at": datetime.now(timezone.utc).strftime(_BACKUP_STAMP_FORMAT),
            "source": str(source),
            "target": str(target),
            "backup": str(backup),
            "bytes": size,
            "identity": list(identity),
            "target_identity": list(target_identity),
        })
    except BaseException as exc:
        freed, verdict = _rollback_move(target, backup, journal, reason,
                                        target_token=target_token)
        if freed or not isinstance(exc, (ToolError, OSError)):
            raise
        raise _move_failure(
            target, freed, verdict, str(exc) or type(exc).__name__,
            str(getattr(exc, "code", "") or "fs_move_failed")) from exc

    try:
        after = os.lstat(str(source))
    except OSError as exc:
        freed, verdict = _rollback_move(target, backup, journal, "source_vanished",
                                        target_token=target_token)
        raise _move_failure(target, freed, verdict,
                            f"复制期间源文件消失了（{type(exc).__name__}）",
                            "fs_move_source_changed",
                            source_tail="源文件已经不在原处") from exc
    if _identity(after) != identity:
        freed, verdict = _rollback_move(target, backup, journal, "source_changed",
                                        target_token=target_token)
        raise _move_failure(target, freed, verdict,
                            "复制期间源文件被改动过（大小或修改时间变了），请重试",
                            "fs_move_source_changed")

    # 删源之前**再**复核一次目标（一次 lstat 很便宜）：从「读身份」到这一刻之间目标被同
    # inode 原地覆写过的话，删源就把别人刚写进去的内容独占了。身份不符就不删源、也不删
    # 那份被改过的文件（同一个 inode，删掉等于删别人的改动），如实说目标处留了一份。
    try:
        late_info = os.lstat(str(target))
    except OSError:
        late_info = None
    if late_info is None or not _identity_unchanged(late_info, target_identity):
        freed, verdict = _rollback_move(target, backup, journal, "target_modified",
                                        target_token=target_token)
        raise _move_failure(
            target, freed, verdict,
            "目标在提交之后被别的写入改过（大小或修改时间变了），没有删别人的改动",
            "fs_move_target_modified")

    try:
        # 删源是这一轮对**源路径**的最后一笔改动：改前副本必须在这一下之前拍好，
        # 否则回合级 `/undo` 只能把目标撤掉、却永远搬不回源。
        with _rewind_boundary(source):
            os.unlink(str(source))
    except OSError as exc:
        freed, verdict = _rollback_move(target, backup, journal, "unlink_failed",
                                        target_token=target_token)
        raise _move_failure(target, freed, verdict,
                            f"删除源文件失败（{type(exc).__name__}）",
                            "fs_move_unlink_failed") from exc

    body = (
        f"已移动：{source}\n→ {target}\n字节数：{size}\n"
        f"原样备份：{backup}\n"
        f"要搬回原处就说一声（对目标路径撤销）：{target}"
    )
    return ToolOutcome(body, True, (f"📦 正在移动：{source.name} → {target}",))


def _recorded_target_identity(entry: dict) -> tuple[int, int, int, int] | None:
    """日志里记的目标身份四元组；没记或记坏了返回 ``None``（无从判断）。"""
    recorded = entry.get("target_identity")
    if not (isinstance(recorded, list) and len(recorded) == 4):
        return None
    try:
        return tuple(int(item) for item in recorded)
    except (TypeError, ValueError):
        return None


def _target_unchanged(entry: dict, target: Path) -> bool | None:
    """目标还是不是日志记下的那一份：``True``/``False``；没记身份或读不到 → ``None``。"""
    expected = _recorded_target_identity(entry)
    if expected is None:
        return None
    try:
        actual = _identity(os.lstat(str(target)))
    except OSError:
        return None
    return actual == expected


def _check_target_unchanged(entry: dict, target: Path) -> None:
    """复核目标还是日志记录的那一份：被改过就不敢删（撤销如实取消）。

    日志里**没有**目标身份（手改过/更早的日志）同样不删：没有凭据就没有资格判断路径上
    那份是不是本事务发布的，宁可如实取消也不赌。真正的删除判据仍是
    :func:`_drop_published_target`，这里只是「先问一次，别白恢复源文件」的前置检查。
    """
    expected = _recorded_target_identity(entry)
    if expected is None:
        raise ToolError(
            "这次移动的日志没有记下目标身份，无法确认目标处还是不是当初那一份，撤销已取消"
            f"（{target}）",
            code="fs_move_target_changed")
    try:
        actual = _identity(os.lstat(str(target)))
    except OSError as exc:
        raise ToolError(f"读取目标文件失败（{type(exc).__name__}）",
                        code="fs_move_target_missing") from exc
    if actual != expected:
        raise ToolError("目标文件在移动之后被改动过，不敢删它，撤销已取消",
                        code="fs_move_target_changed")


def _undo_move(entry: dict, journal: Path, workspace: Path, roots=()) -> ToolOutcome:
    """按 journal 把文件搬回原处：**先把源提交回来，再删目标**，任何时刻都有一份完整文件。

    调用方（:func:`fs_undo`）已按规范顺序持有 **源 + 目标** 的进程内写锁，并且用锁内
    重读到的日志核对过「要动的路径都在锁集合里」，所以判据与随后按路径删除之间不会插进
    同进程的写面。删目标与回滚共用 :func:`_drop_published_target`：日志记的目标身份既是
    「目标还是不是当初那一份」的判据，也是删除凭据——两处**同一份**判据，不许各比一部分。
    """
    allowed = _move_allowed_roots(workspace, roots)
    try:
        source = Path(str(entry.get("source") or ""))
        target = Path(str(entry.get("target") or ""))
        backup = Path(str(entry.get("backup") or ""))
        size = int(entry.get("bytes") or 0)
    except (TypeError, ValueError) as exc:
        raise ToolError("移动日志损坏，无法撤销", code="fs_move_journal_invalid") from exc
    if not str(backup) or not backup.is_file() or _is_link_like(backup):
        raise ToolError("这次移动的备份不见了，无法撤销", code="fs_move_backup_missing")
    if not _within(_real(backup), _real(workspace / BACKUP_DIR_NAME)):
        raise ToolError("这次移动的备份不在备份区里，无法撤销", code="fs_outside_workspace")
    if not any(_within(_real(source), base) for base in allowed):
        # 撤销要把文件搬回源的目录：那个目录已经不在允许范围里（配置改了/根没了）
        raise ToolError(_move_source_message(allowed), code="fs_outside_workspace")
    if os.path.lexists(str(source)):
        raise ToolError("原位置已经有文件了，不覆盖（先挪开它再撤销）",
                        code="fs_move_source_exists")
    if not os.path.lexists(str(target)):
        raise ToolError("目标文件已经不在了，无法撤销", code="fs_move_target_missing")
    _check_target_unchanged(entry, target)

    _ensure_move_parent(source, allowed)
    # K5：搬回原处之前是真实检查点（此时源位置还空着、目标仍在，停下不会半途而废）。
    tx.checkpoint('把文件搬回原处之前')
    try:
        staged = _stage_copy(backup, source.parent, source.name)
    except OSError as exc:
        raise ToolError(f"恢复源文件失败（{type(exc).__name__}），目标没有动",
                        code="fs_move_failed") from exc
    try:
        staged_size = int(staged.stat().st_size)
    except OSError as exc:
        _quiet_unlink(staged)
        raise ToolError(f"恢复源文件失败（{type(exc).__name__}），目标没有动",
                        code="fs_move_failed") from exc
    if staged_size != size:
        _quiet_unlink(staged)
        raise ToolError("备份的字节数和日志记录不一致，目标没有动", code="fs_move_backup_missing")
    # 先提交源（不覆盖）：提交不上就什么都不删——目标仍然是唯一的完整文件，重试即可。
    try:
        source_token = _commit_new_file(staged, source)
    except FileExistsError:
        raise ToolError("原位置已经有文件了，不覆盖（先挪开它再撤销）",
                        code="fs_move_source_exists") from None
    except OSError as exc:
        raise ToolError(
            f"把文件放回原处失败（{type(exc).__name__}），目标没有动，可以重试",
            code="fs_move_failed") from exc
    # 源已经回来，这时目标在复制期间被换掉/被原地改过就不能删（那是别人的内容）：把刚
    # 恢复的源撤回，磁盘回到撤销之前的样子。删目标走与回滚**同一个**判据
    # （:func:`_drop_published_target`：归属 + 内容双确认），不在这里另比一遍字段——
    # 「判据各写一份」正是失败分支漏检的来源。
    removed, verdict = _drop_published_target(target, _recorded_target_identity(entry))
    if not removed and verdict in TARGET_NOT_OURS:
        retracted = _drop_published_target(source, source_token)[0]
        tail = "" if retracted else (
            f"；刚恢复的源也撤不回来，原处和目标各留了一份完整内容，"
            f"确认内容后手动删掉目标那份：\n{source}\n{target}"
        )
        raise ToolError(
            f"目标文件在移动之后被别的写入改过或换掉了（{target} 留了一份我们不认识的内容），"
            f"没有删除，撤销已取消{tail}",
            code="fs_move_target_changed")
    if not removed and verdict == TARGET_UNLINK_FAILED:
        if _drop_published_target(source, source_token)[0]:
            raise ToolError(
                "删除目标文件失败，撤销没有执行，文件仍在目标处",
                code="fs_move_failed")
        raise ToolError(
            "删除目标文件失败；原处和目标各留了一份完整内容，"
            f"确认内容后手动删掉目标那份：\n{source}\n{target}",
            code="fs_move_failed")
    # verdict == TARGET_ABSENT（目标在这期间被别人删掉了）：路径上已经没有那份文件，
    # 源也已经回来，磁盘正是撤销要的结果——照常收口，别把它报成失败。

    _mark_journal(journal, undone_at=datetime.now(timezone.utc).strftime(_BACKUP_STAMP_FORMAT))
    body = (
        f"已撤销这次移动：{target}\n→ 搬回原处：{source}\n"
        f"恢复自备份：{backup}"
    )
    return ToolOutcome(body, True, (f"↩️ 正在搬回：{source}",))


def _undo_lock_paths(workspace: Path, target: Path) -> tuple[Path, ...]:
    """撤销可能碰到的路径：目标 + 移动日志里的源（锁按规范顺序取，不会 ABBA）。"""
    found = _live_move_journal(workspace, target)
    paths: list[Path] = [target]
    if found is not None:
        raw = str(found[1].get("source") or "")
        if raw:
            paths.append(Path(raw))
    return tuple(paths)


def _lock_keys(paths) -> set[str]:
    return {_lock_key(path) for path in paths}


def fs_undo(args: dict, root=None, roots=()) -> ToolOutcome:
    """撤销这个路径**最近一次还能撤的动作**。派发优先级（自上而下，先命中先走）：

    1. 有未撤销的移动日志，且目标**仍是日志记的那一份**（``(dev, ino, size,
       mtime_ns)`` 一致）→ 撤销移动（把文件搬回原处）；
    2. 该路径有写入/编辑备份（``.feiyu-backup`` 里的 ``.bak`` 链）→ 恢复最新一份。
       移动之后又被写过、编辑过时身份必然不符，也走这里。**恢复前核"发布后版本"**：
       那份备份旁边记着我们上次写出去的是哪一版（`_record_published`），盘上不是那一版
       就是用户后来改过的更新内容 → 拒（``fs_undo_target_changed``），一个字节不覆盖；
       没有那条记录的历史备份退回旧口径（只核"恢复期间没人动过它"）；
    3. 有移动日志、身份不符、又没有可恢复的备份 → ``fs_move_target_changed``；
    4. 移动已经撤销过、目标位置又空着 → ``fs_move_already_undone``；
    5. 以上都不是 → ``fs_no_backup``。

    2 优先于 3 是关键：``move → edit`` 之后用户真正想撤销的是**最后那次编辑**，
    拿「目标被改过」把撤销卡死等于让那份 ``.bak`` 永远用不上。同理，「移动已撤销 →
    同名文件被重新创建并编辑过」也不该报 ``fs_move_already_undone``，那条只留给
    「路径上什么都没了」的情形。

    锁：要动哪些路径由移动日志决定，而日志是磁盘上的东西——它可能在「查日志」与
    「进锁」之间**出现或换新**（另一个 ``fs_move`` 刚写完日志）。所以进锁后必须拿
    锁内重读到的日志**再核一遍**：集合里多出路径就放锁、按新集合重新按序取，最多
    ``UNDO_LOCK_ATTEMPTS`` 次。不核对的话会出现「按旧日志取锁、按新日志执行」——
    真正被恢复、被比较、被删的源路径根本不在锁集合里，等于没锁。
    """
    workspace = _workspace_root(root)
    target = resolve_workspace_path(args.get("path"), workspace)
    for _attempt in range(UNDO_LOCK_ATTEMPTS):
        required = _undo_lock_paths(workspace, target)
        with _write_locks(*required):
            inside = _undo_lock_paths(workspace, target)
            if _lock_keys(inside) - _lock_keys(required):
                continue  # 日志在取锁期间变了：手上这把锁盖不住要动的路径，重取
            return _undo_under_lock(workspace, target, roots)
    raise ToolError(
        "撤销要动的文件一直在被别的操作改动，锁没取齐，撤销没有执行，请稍后重试",
        code="fs_undo_lock_conflict",
    )


def _undo_under_lock(workspace: Path, target: Path, roots=()) -> ToolOutcome:
    """撤销的主体：**调用方已按日志持好 源 + 目标 的进程内写锁**。"""
    found = _live_move_journal(workspace, target)
    if found is not None and _target_unchanged(found[1], target) is not False:
        journal, entry = found
        return _undo_move(entry, journal, workspace, roots)
    backup = _latest_backup(target, workspace)
    if backup is None:
        if found is not None:
            raise ToolError(
                "目标文件在移动之后被改动过，又没有可恢复的备份，撤销已取消",
                code="fs_move_target_changed")
        if _undone_move_journal(workspace, target) and not os.path.lexists(str(target)):
            raise ToolError("这次移动已经撤销过了，不能重复撤销",
                            code="fs_move_already_undone")
        # K4C：新建（生成）的文件没有旧内容可备份，靠创建记录撤销；判据同样是身份四元组。
        created = _live_create_journal(workspace, target)
        if created is not None:
            return _undo_created_file(target, created[0], created[1])
        if _undone_create_journal(workspace, target) and not os.path.lexists(str(target)):
            raise ToolError(
                "这份生成的文件已经撤销过了，不能重复撤销",
                code="fs_created_already_undone")
        raise ToolError("这个路径没有可撤销的备份", code="fs_no_backup")
    current_backup = _restore_backup(target, backup, workspace)
    body = f"已撤销：{target}\n恢复自：{backup}"
    if current_backup is not None:
        body += f"\n当前状态备份：{current_backup}"
    else:
        body += "\n原文件此前不存在，没有当前状态备份"
    return ToolOutcome(body, True, (f"↩️ 正在撤销：{target}",))


# ---------------------------------------------------------------- 生成文件的创建记录（K4C）
#
# `fs_pdf_create` 这类"新建文件"没有旧内容可备份，所以它原来**撤不了**：fs_undo 找不到
# 备份就报"没有可撤销的备份"。这里给"生成"补一份可验证身份的记录：
#   `.feiyu-backup/_created/<目标哈希>/create-<时间戳>.json`
# 记 `(dev, ino, size, mtime_ns)`。撤销时：
#   * 身份四元组全一致 → 这份文件还是我们生成的那一份（没被任何人改过）→ 安全删除；
#   * 任一项不一致   → 用户/别的工具改过它，撤销"生成"就等于删掉别人的内容 → 拒绝；
#   * 文件已经不在   → 如实说"已经没有了"（不是"撤销成功"）。

CREATED_JOURNAL_DIR_NAME = "_created"


def _created_journal_root(root: Path, *, create: bool) -> Path | None:
    backup_root = root / BACKUP_DIR_NAME
    if not create:
        base = backup_root / CREATED_JOURNAL_DIR_NAME
        if not _is_dir(base) or _is_link_like(base):
            return None
        real_base = _real(base)
        if not _within(real_base, backup_root) or not _within(real_base, root):
            return None
        return real_base
    ensured = _ensure_backup_root(root)
    return _ensure_under(ensured, ensured / CREATED_JOURNAL_DIR_NAME, "生成记录目录")


def _created_journal_dir(root: Path, target, *, create: bool) -> Path | None:
    base = _created_journal_root(root, create=create)
    if base is None:
        return None
    bucket = base / _journal_key(target)
    if not create:
        if not _is_dir(bucket) or _is_link_like(bucket):
            return None
        return bucket
    return _ensure_under(base, bucket, "生成记录目录")


def record_created_file(target, root, identity) -> Path:
    """记录"这份文件是助手生成的"（含发布凭据 ``(dev, ino, size, mtime_ns)``）。

    写不出记录会抛 ``ToolError``：调用方要么把失败说出来，要么自己决定要不要回滚 ——
    绝不能"文件生成了、撤销却不可用"却不吭声。
    """
    workspace = _workspace_root(root)
    bucket = _created_journal_dir(workspace, Path(target), create=True)
    stamp = datetime.now(timezone.utc).strftime(_BACKUP_STAMP_FORMAT)
    candidate = bucket / f"create-{stamp}.json"
    counter = 0
    while os.path.lexists(str(candidate)):
        counter += 1
        candidate = bucket / f"create-{stamp}-{counter}.json"
    entry = {
        "kind": "created",
        "version": 1,
        "created_at": stamp,
        "path": str(target),
        "identity": [int(item) for item in identity],
    }
    try:
        _atomic_write_bytes(candidate, json.dumps(entry, ensure_ascii=False,
                                                  indent=2).encode("utf-8"))
    except OSError as exc:
        raise ToolError(f"写生成记录失败（{type(exc).__name__}）",
                        code="fs_write_failed") from exc
    return candidate


def _iter_create_journals(root: Path, target: Path) -> list:
    bucket = _created_journal_dir(root, target, create=False)
    if bucket is None:
        return []
    out: list = []
    try:
        entries = sorted(bucket.glob("create-*.json"))
    except OSError:
        return out
    for path in entries:
        if _is_link_like(path) or not path.is_file():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict) and data.get("kind") == "created":
            out.append((path, data))
    return out


def _live_create_journal(root: Path, target: Path) -> tuple[Path, dict] | None:
    found: tuple[Path, dict] | None = None
    for path, entry in _iter_create_journals(root, target):
        if entry.get("undone_at") or entry.get("rolled_back_at"):
            continue
        if not _same_path(entry.get("path") or "", target):
            continue
        found = (path, entry)
    return found


def _undone_create_journal(root: Path, target: Path) -> bool:
    for _path, entry in _iter_create_journals(root, target):
        if entry.get("undone_at") and _same_path(entry.get("path") or "", target):
            return True
    return False


def _recorded_create_identity(entry: dict):
    recorded = entry.get("identity")
    if not (isinstance(recorded, list) and len(recorded) == 4):
        return None
    try:
        return tuple(int(item) for item in recorded)
    except (TypeError, ValueError):
        return None


def _mark_created_journal(path: Path, **fields) -> None:
    """给创建记录打标记（``_mark_journal`` 只认移动日志的 ``kind="move"``，不能复用）。"""
    try:
        entry = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    if not isinstance(entry, dict) or entry.get("kind") != "created":
        return
    entry.update(fields)
    try:
        _atomic_write_bytes(path, json.dumps(entry, ensure_ascii=False,
                                             indent=2).encode("utf-8"))
    except OSError:
        pass  # 标记写不进去不改判结果：删除本身已经做完


def _undo_created_file(target: Path, journal: Path, entry: dict) -> ToolOutcome:
    """按创建记录撤销一次"生成"：**身份四元组全一致**才删，其它情况一律如实拒绝。"""
    if not os.path.lexists(str(target)):
        _mark_created_journal(journal, undone_at=datetime.now(timezone.utc).strftime(
            _BACKUP_STAMP_FORMAT), undone_kind="created_missing")
        raise ToolError(
            "这份生成的文件已经不在了（可能被手动删掉了），没有可撤销的东西",
            code="fs_created_missing")
    identity = _recorded_create_identity(entry)
    try:
        info = os.lstat(str(target))
    except OSError as exc:
        raise ToolError(f"读取目标文件失败（{type(exc).__name__}）",
                        code="fs_created_missing") from exc
    if identity is None or not _identity_unchanged(info, identity):
        raise ToolError(
            "这份文件在生成之后被改动过（大小或修改时间变了）：撤销生成会把改动一起"
            "删掉，所以没有删。要回滚内容请用你自己的备份",
            code="fs_created_file_changed")
    removed, verdict = _drop_published_target(target, identity)
    if not removed:
        if verdict in TARGET_NOT_OURS:
            raise ToolError(
                "路径上那份不是生成时的那一个文件（被换掉了或原地改过），没有删除",
                code="fs_created_file_changed")
        raise ToolError("删除生成的文件失败（可能被占用），它还在原处",
                        code="fs_create_undo_failed")
    _mark_created_journal(journal, undone_at=datetime.now(timezone.utc).strftime(
        _BACKUP_STAMP_FORMAT), undone_kind="created")
    body = (f"已撤销生成：{target}\n"
            "这份文件是助手生成后没有被改动过的，已经删掉（生成记录也标成已撤销）")
    return ToolOutcome(body, True, (f"↩️ 正在撤销生成：{target.name}",))


def _clip(text: str, limit: int) -> str:
    text = str(text or "")
    return text if len(text) <= limit else text[:limit] + "…"


# ---------------------------------------------------------------- 写授权（P7，2026-10-31）
#
# **只加授权粒度，不加任何能力**：这一层决定"写之前问不问"，工作区围栏、备份链、
# 原子写、`fs_undo`、审计一个字节都不动（判据在 `pet/chat/exec_trust.py`）。

#: 要确认而**没有确认面**时的原因码（复用既有那一套，不新造：`agent_progress.DENIED_CODES`）。
WRITE_NO_SURFACE_CODE = "no_surface"
#: 用户在那张确认上说了"不"。
WRITE_DENIED_CODE = "denied_by_user"

_WRITE_KIND_TEXT = {
    exec_trust.WRITE_KIND_CREATE: "要在工作区里新建一个文件",
    exec_trust.WRITE_KIND_OVERWRITE: "要覆盖一个已有文件",
    exec_trust.WRITE_KIND_MOVE: "要把一个文件移走（源位置就没了）",
}

#: 「危险类要看参数才知道」的那几类（见 :data:`WRITE_TOOL_KINDS`）。
#: ``auto`` = 目标已存在就是覆盖，不存在就是新建（`fs_write`）；``batch`` = 一次批量，
#: 取其中**最危险**那一步（`fs_batch`）。
WRITE_KIND_AUTO = "auto"
WRITE_KIND_BATCH = "batch"

#: 危险类的**严格程度**（数字越大越该问）：`workspace` 档只给 `create` 开门，
#: 所以"取最危险的那一步"就是取这个数的最大值。
_KIND_SEVERITY = {
    exec_trust.WRITE_KIND_CREATE: 0,
    exec_trust.WRITE_KIND_OVERWRITE: 1,
    exec_trust.WRITE_KIND_MOVE: 2,
}

#: 一次批量里的每个 `op` 对应哪种危险类（不认识的 op → 覆盖：宁可多问一句）。
#: `delete` 是把东西移进删除区（源位置就没了），所以与 `fs_move` 同类。
_BATCH_OP_KINDS = {
    "mkdir": exec_trust.WRITE_KIND_CREATE,
    "copy": exec_trust.WRITE_KIND_CREATE,
    "delete": exec_trust.WRITE_KIND_MOVE,
    # 恢复是把删除区里的东西搬回工作区：工作区**新增**一份，用户可见内容一个不删
    # （删除区那一份是应用自己的回收站，不构成用户数据），所以按新增处理。
    "restore": exec_trust.WRITE_KIND_CREATE,
}

#: **哪些工具会写盘、属于哪一类**——这张表是"写面"的唯一真值，装配层按它把工具包上
#: 同一份写授权（:func:`authorize_write_tools`），机器判据（
#: `tests/test_write_trust_end_to_end.py`）按它核对"每个非只读写工具都被包过"。
#: 值是危险类（`create` / `overwrite` / `move`）或 :data:`WRITE_KIND_AUTO` /
#: :data:`WRITE_KIND_BATCH`；`fs_patch` 的 `dry_run` 一字节都不写，所以它自己那次
#: 判定由 :func:`_kind_fs_patch` 返回 `None`（不判定，也就是不问）。
WRITE_TOOL_KINDS = {
    "fs_write": WRITE_KIND_AUTO,
    # `fs_edit` 永远是"改一个已经存在的文件"（读 → 唯一匹配 → 写），读到空/读不到都会
    # 报错，所以危险类固定。
    "fs_edit": exec_trust.WRITE_KIND_OVERWRITE,
    "fs_move": exec_trust.WRITE_KIND_MOVE,
    # D11：一次补丁只改**已存在**的文件（新建/删除/改名是另外的工具）→ 覆盖。
    "fs_patch": exec_trust.WRITE_KIND_OVERWRITE,
    "fs_mkdir": exec_trust.WRITE_KIND_CREATE,
    "fs_copy": exec_trust.WRITE_KIND_CREATE,
    # 移进删除区：原位置的内容消失（能 fs_restore，但那是另一条路）。
    "fs_delete": exec_trust.WRITE_KIND_MOVE,
    "fs_restore": exec_trust.WRITE_KIND_CREATE,
    "fs_batch": WRITE_KIND_BATCH,
    "fs_office_edit": exec_trust.WRITE_KIND_OVERWRITE,
    "fs_pdf_create": exec_trust.WRITE_KIND_CREATE,
}

#: **不过写授权层**的写工具 + 一句理由。`fs_undo` 是自己那次改动的回滚（备份旁记着
#: "我们发布出去的那一版"，盘上不是那一版就拒 ⇒ 盖不掉用户后来的改动），任何档位都
#: 不问、也不写记录——与引入本层之前逐调用一致。
#: 列成表而不是散在注释里：机器判据要求"每个非只读工具要么在 WRITE_TOOL_KINDS 里，
#: 要么在这张表里有一句理由"，新增写工具漏接会立刻红。
WRITE_TOOL_EXEMPT = {
    "fs_undo": "自己那次改动的回滚（盘上不是我们发布的那一版就拒），不是新的写意图",
}

#: 每个写工具"会碰哪个路径"的参数名（只用于授权记录里的路径摘要与拒绝时的围栏取舍）。
#: `None` = 没有单一目标（`fs_patch` 的正文里可能有好几个文件、`fs_batch` 是一批）。
_WRITE_TARGET_ARG = {
    "fs_write": "path",
    "fs_edit": "path",
    "fs_move": "target",
    "fs_patch": None,
    "fs_mkdir": "path",
    "fs_copy": "target",
    "fs_delete": "path",
    "fs_restore": "path",
    "fs_batch": None,
    "fs_office_edit": "path",
    "fs_pdf_create": "path",
}


def _flag_true(value) -> bool:
    """参数的宽松布尔（模型常把 true 写成字符串或 0/1）。只用于 `dry_run`。"""
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    if isinstance(value, (int, float)):
        return bool(value)
    return str(value).strip().lower() in ("1", "true", "yes", "y", "on", "是")


def _kind_fs_write(args, workspace, path) -> str | None:
    """`fs_write`：目标已存在才叫覆盖，不存在只是新建（**这是要区分的那个区别**）。"""
    if path is None:
        return None
    try:
        exists = path.exists()
    except (OSError, ValueError):
        # 连存在性都问不出来：按最危险处理（宁可问一句，也不当成新建放行）。
        return exec_trust.WRITE_KIND_OVERWRITE
    return exec_trust.WRITE_KIND_OVERWRITE if exists else exec_trust.WRITE_KIND_CREATE


def _kind_fs_patch(args, workspace, path) -> str | None:
    """`fs_patch` 的 `dry_run` 一字节都不写：那种调用不做授权判定（也就不问）。"""
    if _flag_true((args or {}).get("dry_run")):
        return None
    return exec_trust.WRITE_KIND_OVERWRITE


def _kind_fs_batch(args, workspace, path) -> str | None:
    """`fs_batch`：取这一批里**最危险**那一步（一条里既有 copy 又有 delete 就是 move）。

    空/坏批量不给危险类：那种调用本来就一步都做不了，把真话留给 handler 自己说。
    """
    operations = (args or {}).get("operations")
    if not isinstance(operations, list) or not operations:
        return None
    worst = -1
    for item in operations:
        if not isinstance(item, dict):
            return exec_trust.WRITE_KIND_OVERWRITE
        op = str(item.get("op") or "").strip().lower()
        kind = _BATCH_OP_KINDS.get(op, exec_trust.WRITE_KIND_OVERWRITE)
        worst = max(worst, _KIND_SEVERITY.get(kind, 1))
    if worst < 0:
        return None
    for kind, severity in _KIND_SEVERITY.items():
        if severity == worst:
            return kind
    return exec_trust.WRITE_KIND_OVERWRITE


_KIND_RESOLVERS = {
    WRITE_KIND_AUTO: _kind_fs_write,
    WRITE_KIND_BATCH: _kind_fs_batch,
}
#: 名字 → 求解器（把"静态类"包成同一种签名，调用方不必分两种形状）。
_KIND_OF = {name: _KIND_RESOLVERS.get(kind) or (lambda args, workspace, path, _k=kind: _k)
            for name, kind in WRITE_TOOL_KINDS.items()}
_KIND_OF["fs_patch"] = _kind_fs_patch


def _target_for(tool, args, workspace) -> Path | None:
    """这次写会碰哪个路径（只算路径，**不做围栏校验**，也不 stat）。

    相对路径按工作区展开；`..`／链接由文件系统解析，判据与写自己第一步同一个对象。
    """
    arg = _WRITE_TARGET_ARG.get(str(tool or ""))
    if not arg:
        return None
    text = str((args or {}).get(arg) or "").strip().strip('"\'')
    if not text:
        return None
    try:
        target = Path(os.path.expandvars(text)).expanduser()
        if not target.is_absolute():
            target = Path(workspace) / target
    except (OSError, ValueError):
        return None
    return target


def write_kind_and_target(tool, args, workspace) -> tuple[str | None, Path | None]:
    """这次写有多危险、会碰哪个路径：`(kind, target)`。

    **不做围栏校验**（那是写自己第一步的正事）：这里只拼出目标路径、必要时问一次
    "在不在"。围栏那四道检查（实路径 / 设备名 / 保留名 / 备份区）本机实测约 0.8 ms，
    每次写都先跑一遍等于把写放大一半，而它给出的信息对"新建还是覆盖"没有增量。

    判错的方向只可能是"多问一句"（权限更紧），不会是"少数一次"：真到写的那一刻，
    能不能写仍由 handler 自己那道围栏决定。

    ``kind is None`` = 这次调用不写盘（`fs_patch` 的 `dry_run`、空批量、连路径都给不出
    来的调用）：不做授权判定，把真话留给工具自己说。
    """
    name = str(tool or "")
    resolver = _KIND_OF.get(name)
    if resolver is None:
        # 不是写工具：没有危险类，也就没有授权判定。
        return None, None
    target = _target_for(name, args, workspace)
    return resolver(args or {}, workspace, target), target


def write_kind_for_args(tool, args, workspace) -> str | None:
    """只要危险类（诊断/测试读；判定本身用 :func:`write_kind_and_target`）。"""
    return write_kind_and_target(tool, args, workspace)[0]


def _admissibility_error(tool, args, workspace) -> ToolError | None:
    """围栏/参数本身就不合法时，先把它那句话拿出来。

    写授权只决定"问不问"，**不接管能不能**：一条工作区外的路径在任何档位下若先弹一张
    确认卡，用户点"允许"也没有意义（写下去仍会被围栏拒），而理由还会被这张卡顶掉。
    `WriteAuthorizer.check` 只在**要问的那一次**求值，免确认放行的正常路径不多跑；
    `no_surface` 分支另有一次兜底（直接调用 `check` 没给 `args` 的旧路径）。
    """
    arg = _WRITE_TARGET_ARG.get(str(tool or ""))
    if not arg:
        # `fs_patch` 的目标写在 patch 正文里、可能有好几个；`fs_batch` 是一批。这里没有
        # 可解析的单一 `path`，围栏仍然在（各模块在校验阶段对每个文件跑一遍，且早于
        # 任何一个字节落盘），所以不接管：把"要确认"这句话原样交给授权层。
        return None
    raw = (args or {}).get(arg)
    try:
        resolve_workspace_path(raw, workspace)
    except ToolError as exc:
        return exc
    except Exception:  # noqa: BLE001 - 解析器自己炸了不该顶掉授权层的结论
        return None
    return None


class WriteAuthorizer:
    """一次装配的写授权：档位 + 确认面 + 免确认记录，三样都可注入。

    - ``trust``：档位（``confirm`` / ``workspace`` / ``always``），或**每次写都现读**的
      可调用对象（用户在设置里改档位之后，下一次写立刻生效，不需要重启——与
      `TrustConfirmBroker` 同一条口径）。``None`` = 取
      `exec_trust.DEFAULT_WRITE_TRUST`（今天两个真实装配点都没有落盘载体，见报告）。
    - ``confirmer(tool, kind, path) -> bool``：有确认面时的问法；``True`` 才写。``None`` =
      **没有确认面**，需要确认的那一次一律拒（fail-closed）。``path`` 是**相对执行工作区**
      的目标路径（没有单一目标时是空串），只为让确认卡说清"写的是哪个文件"，不参与判定。
    - ``record_dir``：免确认记录目录；空串 = 没有记录面（不要求逐次落证据）。配了就必须
      写得出去，写不出去回落确认。

    判定失败的方向永远是"更严"：档位读崩 → 最严档；确认面抛错 → 当没答上来；记录写不出
    去 → 回落确认。反过来（读崩就放行）一次都不许出现。
    """

    def __init__(self, *, trust=None, confirmer=None, record_dir="", workspace=None,
                 clock: Callable[[], float] = time.time) -> None:
        self._trust = trust
        self._confirmer = confirmer
        self._record_dir = str(record_dir or "")
        self._clock = clock
        #: 算"相对路径"用的执行工作区（只有确认面用它显示，判定不读）。
        self._workspace = workspace

    @property
    def tier(self) -> str:
        """当前档位（每次现读；读不出来按最严处理）。"""
        provider = self._trust
        if provider is None:
            return exec_trust.DEFAULT_WRITE_TRUST
        try:
            raw = provider() if callable(provider) else provider
        except Exception:  # noqa: BLE001 - 读不出授权就不算授权：按最严
            log.warning("读取写授权档位失败（按最严档处理：逐条确认）", exc_info=True)
            return exec_trust.STRICTEST_WRITE_TRUST
        return exec_trust.write_trust(raw)

    def check(self, tool: str, kind, *, target=None, args=None) -> None:
        """不通过就抛 `ToolError`（原因码复用既有那一套）；通过时返回**放行的凭据**。

        返回值是"这次免确认放行能不能只当新建用"（见 :func:`_create_only_pass`）：`True`
        意味着同一个档位对"覆盖"是要问的，所以放行只买到"新建"这一种许可。调用方
        （`_guard_write_tool`）把它交给提交面钉成 ``expected=MISSING``。被问过一句、
        用户答"允许"的那一次返回 `False`——那次是**用户当场授权了**，不是新建豁免。

        ``args`` 给得出时，**问之前**先过围栏：一条工作区外的路径在任何档位都不该弹
        确认卡（用户点"允许"也没有意义，写下去仍会被围栏拒）。这里只求值"要问的那
        一次"，免确认放行的正常路径不多跑校验。
        """
        if kind is None:
            return False
        tier = self.tier
        if exec_trust.write_decision(tier, kind) == exec_trust.WRITE_ALLOW:
            if not self._record_dir or self._record(tool, kind, tier, target):
                return _create_only_pass(tier, kind)
            # 记录写不出去 = 证明不了"这次是授权过的写"：回落确认（不许静默放行）。
            log.warning("写授权记录写不出去（回落确认）：%s/%s", tool, kind)
        if args is not None:
            fence = _admissibility_error(tool, args, self._workspace)
            if fence is not None:
                raise fence
        answer = self._ask(tool, kind, target)
        if answer is None:
            raise ToolError(_no_surface_text(tool, kind, tier),
                            code=WRITE_NO_SURFACE_CODE)
        if not answer:
            raise ToolError(_denied_text(tool, kind), code=WRITE_DENIED_CODE)
        return False

    # ---- 内部 ------------------------------------------------------------

    def _ask(self, tool: str, kind, target=None) -> bool | None:
        """问一次确认面：`True`/`False` 是用户的回答，`None` = 没有可用的确认面。"""
        confirmer = self._confirmer
        if confirmer is None:
            return None
        try:
            return bool(confirmer(str(tool), str(kind), self._target_text(target)))
        except Exception:  # noqa: BLE001 - 确认面坏掉 = 没答上来：按没有确认面处理
            log.warning("写确认面出错（按没有确认面处理）", exc_info=True)
            return None

    def _target_text(self, target) -> str:
        """这次写碰的路径，**相对执行工作区**（绝对路径对用户是噪音、还露家目录）。

        只是给确认卡看的说明：算不出来就给空串（卡片退成"要让肥鱼覆盖文件吗？"），
        绝不影响判定——围栏与判定用的仍是 `target` 本身。
        """
        if target is None:
            return ""
        try:
            path = Path(target)
        except (TypeError, ValueError, OSError):
            return ""
        workspace = self._workspace
        if workspace is not None:
            try:
                return Path(os.path.relpath(path, workspace)).as_posix()
            except (TypeError, ValueError, OSError):
                pass
        return path.as_posix()

    def _record(self, tool: str, kind, tier: str, target) -> bool:
        record = {
            "kind": "auto_write",
            "ts": self._now(),
            "tool": str(tool),
            "write_kind": str(kind),
            "tier": str(tier),
        }
        if target is not None:
            # 只放摘要：这份文件是旁证，不是文件历史（路径正文与被写内容都不进这里）。
            record["path_digest"] = hashlib.sha256(
                str(target).encode("utf-8", "replace")).hexdigest()[:16]
        return exec_trust.append_write_record(self._record_dir, record)

    def _now(self) -> float:
        try:
            return float(self._clock())
        except Exception:  # noqa: BLE001 - 时间拿不到不该变成"不记录"
            return float(time.time())


def _create_only_pass(tier: str, kind) -> bool:
    """这次免确认放行的凭据是不是**只能**当"新建"用（同一个档位对覆盖要问）。

    只有"新建被放行、覆盖要问"（`workspace` 档）才成立：那种放行买到的是"目标此刻还
    不存在"这一件事，提交面因此必须按 ``MISSING`` 提交。`confirm` 档不会走到这里
    （它连新建都要问），`always` 档对覆盖也放行，也不成立——两档的上一条都是"覆盖本来
    就被授权了"，把它们也钉成 MISSING 是行为回归。
    """
    return (str(kind or "") == exec_trust.WRITE_KIND_CREATE
            and exec_trust.write_decision(
                tier, exec_trust.WRITE_KIND_OVERWRITE) != exec_trust.WRITE_ALLOW)


def _no_surface_text(tool: str, kind, tier: str) -> str:
    """要确认而没有确认面：说清"是什么、为什么、什么都没动、接下来怎么办"。"""
    what = _WRITE_KIND_TEXT.get(str(kind or ""), "要动一个文件")
    return (
        f"{tool} 这一步{what}，按当前授权（{_tier_label(tier)}）执行前必须先确认，"
        f"可现在没有可用的确认窗口。所以这一次**没有执行**，一步都没做，"
        f"也没有动任何文件；请在能看到确认窗口的地方再让我做一次。"
    )


def _denied_text(tool: str, kind) -> str:
    what = _WRITE_KIND_TEXT.get(str(kind or ""), "要动一个文件")
    return (f"{tool} 这一步{what}，你这次拒绝了，所以没有执行，"
            f"也没有动任何文件；想改主意就在下一次重新让我做。")


def _tier_label(tier: str) -> str:
    return {
        exec_trust.WRITE_TRUST_CONFIRM: "逐条确认",
        exec_trust.WRITE_TRUST_WORKSPACE: "工作区内免确认",
        exec_trust.WRITE_TRUST_ALWAYS: "完全免确认",
    }.get(exec_trust.write_trust(tier), "逐条确认")


def authorize_write_tools(tools, *, workspace, trust=None, confirmer=None,
                          record_dir="") -> list:
    """把一批工具里**每一个写工具**都包上同一份写授权（唯一的收口）。

    这是"每个写面都过同一层"的结构性保证：判据只有一处（:data:`WRITE_TOOL_KINDS`），
    五个装配工厂（`write_tools` / `patch_tools` / `directory_tools` / `office_tools` /
    `document_tools`）都调本函数把**自己那整张表**交进来，而不是各自在 handler 里手写
    一遍 `if`。被拒的那一次连原 handler 都不会进（一个字节都不写）。

    三个注入面与 `WriteAuthorizer` 同义（``trust`` = 档位或每次写现读的可调用对象，
    ``confirmer`` = 确认面，``record_dir`` = 免确认记录目录），全部有默认值 ⇒ 既有调用点
    （聊天、助手、调度器、测试）**逐调用不变**。

    确认面拿到的第三个参数是**相对 ``workspace``** 的目标路径（`WriteAuthorizer` 现算），
    因为"允许这一次"的用户得先看见自己在允许哪一个文件。

    **未登记的写工具会被记一条警告**：装配时出现一个 `read_only=False` 却既不在
    :data:`WRITE_TOOL_KINDS` 也不在 :data:`WRITE_TOOL_EXEMPT` 里的工具，说明有人加了
    写面却没接线——这里不改它的行为（本层不接管"能不能"），但把这件事说出来；机器判据
    在 `tests/test_write_trust_end_to_end.py`，它会让这种漏接变成红色。
    """
    authorizer = WriteAuthorizer(trust=trust, confirmer=confirmer,
                                 record_dir=record_dir, workspace=workspace)
    return [_guard_write_tool(tool, authorizer, workspace) for tool in tools]


def _guard_write_tool(tool, authorizer: WriteAuthorizer, workspace):
    """一个工具：是写工具就换成"先授权、再动手"的 handler；不是就原样返回。"""
    name = str(getattr(tool, "name", "") or "")
    if name not in WRITE_TOOL_KINDS:
        if not bool(getattr(tool, "read_only", False)) and name not in WRITE_TOOL_EXEMPT:
            log.warning("写面装配里出现未登记的写工具（不会过写授权）：%s", name)
        return tool
    inner = tool.handler

    def guarded(args):
        # 授权判定每次现算：档位读的是**已落盘**那一份（`WriteAuthorizer.tier`），
        # 所以用户在设置里改完档位，下一次写立刻生效，不需要重启或重建注册表。
        kind, target = write_kind_and_target(name, args, workspace)
        try:
            new_file_only = authorizer.check(name, kind, target=target, args=args)
        except ToolError as exc:
            if exc.code == WRITE_NO_SURFACE_CODE:
                # 要确认而没人能答：如果这次调用**本来就不合法**（工作区外的路径），
                # 说那句真话比说"需要确认"更有用（判据见 `_admissibility_error`）。
                fence = _admissibility_error(name, args, workspace)
                if fence is not None:
                    raise fence from None
            raise
        # 放行的**凭据**跟着这次调用进 handler：授权是在动手之前判的（那一刻目标在不在），
        # 提交面按它钉版本条件，才不会被"授权之后目标才出现"绕过（见 `_authorized_pass`）。
        with _authorized_pass(new_file_only):
            return inner(args)

    return replace(tool, handler=guarded)


def write_tools(root, roots=(), *, trust=None, confirmer=None,
                record_dir="") -> list:
    """装配四个写工具；``root`` 是唯一工作区根，``roots`` 是只读根（只给 fs_move 的源用）。

    调用方已做配置校验：``roots`` 为空时 ``fs_move`` 的源只能来自工作区内部
    （调度器就是这样装配的，所以定时任务搬不动只读白名单里的文件）。

    ``trust`` / ``confirmer`` / ``record_dir`` 是**写授权**（P7，2026-10-31）的三个注入
    面，全部有默认值 ⇒ 所有既有调用点（聊天、助手、调度器、测试）**逐调用不变**：

    - ``trust``：档位，或每次写现读的可调用对象；``None`` = `exec_trust.DEFAULT_WRITE_TRUST`
      （完全免确认 = 引入本层之前的行为）。**两个真实装配点**（`agent_tools.build_registry`
      与 `scheduler.runtime._build_registry`）都经 `agent_tools.write_authorization(config)`
      取同一份三注入面，而那个档位读的是**已落盘的** `chat_agent_write_trust_mode`
      （出厂默认 `always`，用户在助手设置里可以改成 `workspace` / `confirm`）。
    - ``confirmer``：确认面（``(tool, kind, path) -> bool``，``path`` 是相对 ``root`` 的
      目标路径）；``None`` = 没有确认面，需要确认的那一次一律拒（`no_surface`）。助手面板
      注入真确认卡，定时任务没有。
    - ``record_dir``：免确认记录目录；配了就必须写得出去，写不出去回落确认。

    `fs_undo` **不过授权层**：它是自己那次改动的回滚（盘上不是我们上次发布的那一版就拒，
    用户后来的改动因此盖不掉），任何档位都不问、也不写记录——行为与本批之前逐字节相同
    （见 :data:`WRITE_TOOL_EXEMPT`）。

    `workspace` 档的"新建免确认"会跟着这次调用走到提交面（:func:`_authorized_new_file`）：
    提交按 ``expected=MISSING`` 排他创建，目标在授权之后才出现时中止且不覆盖。
    """
    workspace = _workspace_root(root)
    source_roots = tuple(roots or ())
    root_text = str(workspace)
    workspace_rule = (
        f"只能写工作区目录：{root_text}。"
        "写之前要不要先问用户由授权档位决定（工具自己会弹确认），"
        "你不需要自己征求同意；写完之后要在回复里告诉用户你写了什么。"
    )
    move_source_rule = (
        f"源只能是工作区或只读白名单里的**一个普通文件**；目标只能是工作区（{root_text}）。"
        "移动会把源文件真正移走（不是复制），原样备份留在 .feiyu-backup 里，"
        "对目标路径调 fs_undo 可以搬回原处。"
    )
    tools = [
        ToolSpec(
            "fs_write",
            "在工作区目录内创建或覆写一个 UTF-8 文本文件（同目录原子写入，"
            "目标已存在时自动把旧内容备份到 .feiyu-backup）。"
            f"{workspace_rule}单文件上限 256 KB；不允许二进制。",
            {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "工作区内的文件路径（相对工作区或绝对路径）"},
                    "content": {"type": "string", "description": "要写入的完整 UTF-8 文本"},
                },
                "required": ["path", "content"],
            },
            lambda args: fs_write(args, workspace),
            cancel=tx.CANCEL_COOPERATIVE, timeout_s=FS_WRITE_TIMEOUT_S,
            # 覆写已有目标=覆盖用户内容（虽有备份与 fs_undo，仍按影响半径算破坏性）。
            read_only=False, destructive=True,
            # 9A4c：写成功后目标文件必须在盘上（相对路径按工作区根展开）。
            artifact_arg="path", artifact_base=workspace,
        ),
        ToolSpec(
            "fs_edit",
            "在工作区目录内定点替换一段文本：old_text 必须恰好出现一次，"
            "替换后走与 fs_write 相同的原子写与备份通道。"
            "Word 文档（.docx）也支持：只改正文里的文字，样式/图片/表格结构原样保留、"
            "其它段落不受影响；命中的文字跨多个 run 时会把该段文字合并成一个 run"
            "（保留首个 run 的格式），结果里会明确说明。"
            f"{workspace_rule}old_text / new_text 各上限 8 KB；出现 0 次或多次都会报错。",
            {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "工作区内的文件路径"},
                    "old_text": {"type": "string", "description": "要替换的原文（必须唯一）"},
                    "new_text": {"type": "string", "description": "替换后的新文本"},
                },
                "required": ["path", "old_text", "new_text"],
            },
            lambda args: fs_edit(args, workspace),
            cancel=tx.CANCEL_COOPERATIVE, timeout_s=FS_WRITE_TIMEOUT_S,
            read_only=False, destructive=True,
            # 9A4c：编辑后目标文件必须在盘上（编辑不会把文件改没）。
            artifact_arg="path", artifact_base=workspace,
        ),
        ToolSpec(
            "fs_undo",
            "撤销工作区内某个文件最近一次的动作：移动之后这个文件没被改过，就把它搬回原处"
            "（按 .feiyu-backup/_moves 里的日志）；否则恢复最新一份 .feiyu-backup 备份"
            "（写入/编辑，当前状态也先备份，所以可逆）。"
            f"{workspace_rule}没有备份也没有移动记录时会明确报错。",
            {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "工作区内要撤销的文件路径"},
                },
                "required": ["path"],
            },
            lambda args: fs_undo(args, workspace, source_roots),
            cancel=tx.CANCEL_COOPERATIVE, timeout_s=FS_WRITE_TIMEOUT_S,
            # 撤销是**自己那次改动的回滚**：盘上那一份只要不是我们上次发布出去的那一版
            # （用户后来改过）就拒绝，所以它盖不掉用户更新的内容——判据是备份旁记的
            # "发布后身份"当版本条件（`agent_write._restore_backup`），不是"一律问一遍"。
            read_only=False,
            # 9A4c：**不声明产物**——撤销有三条互斥的成功路径，单一 键+期望 表达不了：
            # 撤销移动 → 目标位置变空、文件回到日志里的源（源路径不在参数里）；
            # 撤销生成 → 目标位置变空；撤销写入/编辑 → 目标位置仍在。声明 exists 会把
            # 前两种真实成功判成失败，声明 absent 会把第三种判成失败，两者都是误杀。
        ),
        ToolSpec(
            "fs_move",
            "把一个普通文件移动到工作区目录里（工作区内改名/归档也算），"
            "目标目录不存在会自动创建。不覆盖已有目标、不移动目录、不通配批量、不跟随链接。"
            "单文件上限 64 MB。"
            f"{move_source_rule}",
            {
                "type": "object",
                "properties": {
                    "source": {"type": "string", "description": "要移走的文件（工作区或只读白名单内的绝对/相对路径）"},
                    "target": {"type": "string", "description": "工作区内的目标文件路径"},
                },
                "required": ["source", "target"],
            },
            lambda args: fs_move(args, workspace, source_roots),
            cancel=tx.CANCEL_COOPERATIVE, timeout_s=FS_WRITE_TIMEOUT_S,
            # 移动把源文件**真的**搬走（不是复制）：源位置的内容就此消失。
            read_only=False, destructive=True,
            # 9A4c：核**目标**（源侧的"应当消失"由 handler 自己的回滚与正文交代，这里
            # 只声明一个键——`ToolSpec` 的产物声明是一对 键+期望，声明源就要同一个键上
            # 挂两个互斥期望，那是表达不了的东西，见报告 §5）。
            artifact_arg="target", artifact_base=workspace,
        ),
    ]
    # 四个工具**一次收口**：谁在 `WRITE_TOOL_KINDS` 里，谁就被包上同一份写授权。
    # `fs_undo` 不在里面（自己那次改动的回滚），任何时候都不问。
    return authorize_write_tools(tools, workspace=workspace, trust=trust,
                                 confirmer=confirmer, record_dir=record_dir)


#: 兼容可能的调用方命名；与 :func:`write_tools` 同一实现。
fs_write_tools = write_tools
