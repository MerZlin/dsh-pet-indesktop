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
import os
import shutil
import stat
import tempfile
import threading
from datetime import datetime, timezone
from pathlib import Path

from .agent_tools import _DEVICE_NAMES, ToolError, ToolOutcome, ToolSpec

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


def _quiet_unlink(path) -> bool:
    """尽力删除，并**如实返回结果**（回滚路径不抛异常盖住真正的失败原因，结果不能骗人）。"""
    try:
        os.unlink(str(path))
    except OSError:
        return False
    return True


def _invalid_absolute_path(path: Path) -> bool:
    return any(_invalid_part(part) for part in path.parts[1:])


def _check_parts(parts) -> None:
    for part in parts:
        if _device_part(part):
            raise ToolError("Windows 设备名不能作为文件名", code="fs_outside_workspace")
        if _invalid_part(part):
            raise ToolError("文件名/目录名不合法（尾点、尾空格或非法字符）", code="fs_invalid_name")


def _protected_dirs() -> tuple[Path, ...]:
    """拒绝列表：系统目录、盘符根、用户目录根 / AppData 根（精确命中）。"""
    values: list[Path] = [Path.home(), Path.home().parent]
    for key in ("WINDIR", "ProgramFiles", "ProgramFiles(x86)", "ProgramW6432",
                "APPDATA", "LOCALAPPDATA"):
        raw = os.environ.get(key)
        if raw:
            values.append(Path(raw))
    values.append(Path.home() / "AppData")
    if os.name == "nt":
        for letter in "ABCDEFGHIJKLMNOPQRSTUVWXYZ":
            drive = Path(f"{letter}:\\")
            try:
                if drive.exists():
                    values.append(drive)
            except OSError:
                continue
    else:
        values.extend(Path(item) for item in ("/", "/usr", "/etc", "/var", "/bin", "/sbin", "/boot"))
    return tuple(_real(path) for path in values)


def _is_protected(path: Path) -> bool:
    for protected in _protected_dirs():
        if _norm(path) == _norm(protected):
            return True
    # Windows/Program Files 的**子目录**同样是系统目录；AppData 同理，但放行
    # 系统临时目录（CI/测试的 tmp_path 就在 AppData\Local\Temp 下）。
    for key in _STRICT_TREE_ENV:
        raw = os.environ.get(key)
        if raw and _within(path, _real(Path(raw))):
            return True
    roaming = os.environ.get("APPDATA")
    if roaming and _within(path, _real(Path(roaming))):
        return True
    local = os.environ.get("LOCALAPPDATA")
    if local and _within(path, _real(Path(local))):
        try:
            temp_root = _real(Path(tempfile.gettempdir()))
        except OSError:
            temp_root = None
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
    """不覆盖提交 + 统一清理临时文件；返回 ``(dev, ino, size, mtime_ns)`` 发布凭据。"""
    try:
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


def _write_file(target: Path, data: bytes, root: Path) -> Path | None:
    """备份旧内容 + 原子替换是**一个**提交：两步之间不许同进程的写面插进来。"""
    with _write_lock_for(target):
        _ensure_parent(target, root)
        backup = _backup_existing(target, root)
        try:
            _atomic_write_bytes(target, data)
        except OSError as exc:
            raise ToolError(f"写入失败（{type(exc).__name__}）", code="fs_write_failed") from exc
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
    _ensure_parent(target, root)
    current_backup = _backup_existing(target, root)
    try:
        _atomic_copy(backup, target)
    except OSError as exc:
        raise ToolError(f"撤销失败（{type(exc).__name__}）", code="fs_write_failed") from exc
    return current_backup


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


def _read_text_file(target: Path) -> str:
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
    if b"\x00" in data:
        raise ToolError("这不是文本文件（含二进制内容），没有编辑", code="fs_binary")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ToolError("无法按 UTF-8 解码，没有编辑", code="fs_decode") from exc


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
    """创建/覆写工作区内的 UTF-8 文本文件（原子写 + 旧内容备份）。"""
    workspace = _workspace_root(root)
    target = resolve_workspace_path(args.get("path"), workspace)
    content = _text_arg(args, "content")
    data = _encode_text(content)
    if len(data) > WRITE_MAX_BYTES:
        raise ToolError(
            f"内容超过 {WRITE_MAX_BYTES // 1024} 千字节上限，没有写入",
            code="fs_write_too_large",
        )
    if b"\x00" in data:
        raise ToolError("这不是文本内容（含二进制内容），没有写入", code="fs_binary")
    status = (f"✍️ 正在写入：{target}",)
    backup = _write_file(target, data, workspace)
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

    # 「读 → 唯一匹配校验 → 生成新全文 → 写」必须是**一段**：读在锁外时，另一个写者可以
    # 在读到旧文本之后写入新文本，本次编辑再用旧快照把它整份盖掉并报成功（丢的是别人的
    # 更新）；文件刚被 fs_move 移走时，编辑还能把旧路径凭空重建出来。整段放进该路径的
    # 进程内写锁里，``_write_file`` 里面再取一次同一把锁是安全的（``RLock`` 可重入）。
    with _write_lock_for(target):
        text = _read_text_file(target)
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
        data = _encode_text(new_content)
        if len(data) > WRITE_MAX_BYTES:
            raise ToolError(
                f"编辑后文件超过 {WRITE_MAX_BYTES // 1024} 千字节上限，没有写入",
                code="fs_write_too_large",
            )
        if b"\x00" in data:
            raise ToolError("这不是文本内容（含二进制内容），没有写入", code="fs_binary")
        backup = _write_file(target, data, workspace)

    lines = text.splitlines()
    before = lines[line_no - 2] if line_no >= 2 and line_no - 2 < len(lines) else ""
    end_line = text.count("\n", 0, index + len(old_text)) + 1
    after = lines[end_line] if end_line < len(lines) else ""
    body = (
        f"已在 {target} 替换第 {line_no} 行。\n"
        f"上下文：\n{_clip(before, 100)}\n{_clip(after, 100)}"
    )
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
    """移动的事务主体：**调用方已持有 源 + 目标 的进程内写锁**。"""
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
       移动之后又被写过、编辑过时身份必然不符，也走这里；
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
        raise ToolError("这个路径没有可撤销的备份", code="fs_no_backup")
    current_backup = _restore_backup(target, backup, workspace)
    body = f"已撤销：{target}\n恢复自：{backup}"
    if current_backup is not None:
        body += f"\n当前状态备份：{current_backup}"
    else:
        body += "\n原文件此前不存在，没有当前状态备份"
    return ToolOutcome(body, True, (f"↩️ 正在撤销：{target}",))


def _clip(text: str, limit: int) -> str:
    text = str(text or "")
    return text if len(text) <= limit else text[:limit] + "…"


def write_tools(root, roots=()) -> list:
    """装配四个写工具；``root`` 是唯一工作区根，``roots`` 是只读根（只给 fs_move 的源用）。

    调用方已做配置校验：``roots`` 为空时 ``fs_move`` 的源只能来自工作区内部
    （调度器就是这样装配的，所以定时任务搬不动只读白名单里的文件）。
    """
    workspace = _workspace_root(root)
    source_roots = tuple(roots or ())
    root_text = str(workspace)
    workspace_rule = (
        f"只能写工作区目录：{root_text}。写之前不用问，但要在回复里告诉用户你写了什么。"
    )
    move_source_rule = (
        f"源只能是工作区或只读白名单里的**一个普通文件**；目标只能是工作区（{root_text}）。"
        "移动会把源文件真正移走（不是复制），原样备份留在 .feiyu-backup 里，"
        "对目标路径调 fs_undo 可以搬回原处。"
    )
    return [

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
        ),
        ToolSpec(
            "fs_edit",
            "在工作区目录内定点替换一段文本：old_text 必须恰好出现一次，"
            "替换后走与 fs_write 相同的原子写与备份通道。"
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
        ),
    ]


#: 兼容可能的调用方命名；与 :func:`write_tools` 同一实现。
fs_write_tools = write_tools
