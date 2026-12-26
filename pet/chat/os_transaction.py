# -*- coding: utf-8 -*-
"""K4D-FIX / F4：写入提交面的**版本条件**（Windows 同步防护 + 冲突保全）。

为什么单独一个模块：`agent_write` 早就有进程内写锁、备份、原子替换，但"读的那一刻的
版本"从来没有被送到提交面——备份、staging、fsync 三步走完之后才 `os.replace`，中间任何
外部保存都会被**静默覆盖**。这里只做一件事：把期望版本带进提交面，并让平台保证在提交
过程中**没有人能改那份文件**。

协议（每一步都可回退，不存在"先毁掉再发现"的窗口）：

1. `__enter__`：`CreateFileW(GENERIC_READ, share=READ|DELETE)`，句柄绑成 fd 后一直持有。
   Windows 的共享模式是**双向**的：我们的 share 不含 WRITE ⇒ 别人**打不开写**；
   含 DELETE ⇒ 下一步改名我们自己做得成。（只读的其它读者完全不受影响。）
2. `verify()`：身份 `(dev, ino, size, mtime_ns)` 取自**这个句柄**（`os.fstat(fd)`），
   不是重新 `lstat` 路径——路径在两次 stat 之间可能已经指向别的文件。
3. `publish(staged)`：
   a. 再 `verify()`；
   b. `os.replace(target, keeper)`：把**刚刚核对过的那一份**原子挪到一边（名字腾空）。
      这一步只可能动到我们核对过的那一份；
   c. `lstat(keeper)` 再核一次：若身份不符（期间被别的事务换过），把它原样搬回名字并
      中止——**别人的版本保住**；
   d. 用**排他创建**（`os.link`，文件系统不支持硬链接时退回 `O_CREAT|O_EXCL`）把新内容
      挂到名字上；若这个名字在 b–d 之间被别人抢先创建 → 中止，**对方的文件一个字节
      不动**，期望版本留在旁边当冲突副本；
   e. 删掉 keeper（`.bak` 备份由调用方在此之前已经做好）。

**残余窗口**只有 b（名字腾空）到 d（排他创建）之间那一瞬，而且它不吞数据：对方抢先 →
我们让路并留冲突副本；对方后到 → 名字已被我们的排他创建占着，对方拿到的是"已存在"。
所以这里**不宣称跨进程互斥**（进程内写锁仍然只管同进程），宣称的是：
"提交面按版本条件走，任何冲突都**不覆盖**别人的内容"。

非 Windows：没有 `CreateFileW`，守卫退化为"按路径复核"，`publish` 仍是
rename → 排他创建的两段式（POSIX 的 `os.link` 同样排他），冲突同样中止。此时防护
强度不如 Windows（没有"挡住别人写"的那一半），报告里如实写明。
"""

from __future__ import annotations

import errno
import os
import shutil
import stat
import tempfile
import uuid
from pathlib import Path
from .. import platform_facts

#: 期望"目标此刻不存在"（新建文件）。与 `None`（不设版本条件）是两件事：
#: `None` 只用于"调用方没有读过旧内容、写就是覆盖"的入口（`fs_write`）：版本在守卫
#: 打开的那一刻取，之后的备份/staging 期间仍然受同一把守卫保护。
MISSING = "<missing>"

CODE_CHANGED = "fs_file_changed_on_disk"
CODE_UNAVAILABLE = "fs_version_unavailable"
CODE_CONFLICT = "fs_write_conflict"


class VersionError(RuntimeError):
    """版本条件不成立/取不到：调用方必须**终止**本次写入（盘上内容原样保留）。"""

    def __init__(self, message: str, code: str = CODE_CHANGED):
        super().__init__(str(message))
        self.code = str(code or CODE_CHANGED)


def identity(info) -> tuple[int, int, int, int]:
    """`(dev, ino, size, mtime_ns)`：前两项认归属，四项一起才证明"内容也是那一份"。"""
    return (int(info.st_dev), int(info.st_ino), int(info.st_size),
            int(getattr(info, "st_mtime_ns", int(info.st_mtime * 1_000_000_000))))


def version_of(path) -> object:
    """读之前的期望版本：``MISSING`` 或四元组；**取不到就抛**（不许"取不到=不设防"）。"""
    try:
        info = os.lstat(str(path))
    except FileNotFoundError:
        return MISSING
    except OSError as exc:
        raise VersionError(
            f"读不到 {Path(str(path)).name} 的版本信息（{type(exc).__name__}），"
            "没有写入：版本条件取不到的写入等于闭着眼睛覆盖",
            code=CODE_UNAVAILABLE) from exc
    return identity(info)


def _open_guarded(target: Path):
    """开一个"挡住别人写"的读句柄，返回 fd；非 Windows 返回 None。"""
    if not platform_facts.is_windows():
        return None
    import ctypes
    import ctypes.wintypes as wintypes
    import msvcrt

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateFileW.restype = ctypes.c_void_p
    kernel32.CreateFileW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
        wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
    ]
    handle = kernel32.CreateFileW(
        str(target), 0x80000000, 0x00000001 | 0x00000004, None,
        3, 0x02000000, None)
    invalid = ctypes.c_void_p(-1).value
    if handle in (None, invalid):
        code = int(ctypes.get_last_error())
        if code in (2, 3):
            raise FileNotFoundError(errno.ENOENT, "文件不存在", str(target))
        if code in (32, 33):
            raise VersionError(
                f"{target.name} 正被别的程序打开着写（拿不到版本校验句柄）：本次没有写入，"
                "等它保存完再改", code="fs_locked")
        raise VersionError(
            f"打不开 {target.name} 的版本校验句柄（WinError {code}）：本次没有写入",
            code=CODE_UNAVAILABLE)
    return msvcrt.open_osfhandle(int(handle), os.O_RDONLY)


class VersionGuard:
    """从读之前到提交为止持有目标的一个句柄（Windows 上同时挡住别人的写）。

    用法::

        guard = VersionGuard(target, expected)
        with guard:
            ...读 / 备份 / 写临时文件...
            guard.publish(staged)

    ``expected``：四元组 = 必须是这一份；``MISSING`` = 必须还不存在；
    ``None`` = 现在就取（只用于"写就是覆盖"的入口）。
    """

    def __init__(self, target, expected=None):
        self.target = Path(str(target))
        self.expected = expected
        self._fd = None

    # ------------------------------------------------------------- 生命周期
    def __enter__(self) -> "VersionGuard":
        if self.expected is None:
            self.expected = version_of(self.target)
        if self.expected is MISSING:
            if os.path.lexists(str(self.target)):
                raise VersionError(
                    f"{self.target.name} 已经存在（本次写入要求它是新文件），没有写",
                    code=CODE_CHANGED)
            return self
        try:
            self._fd = _open_guarded(self.target)
        except FileNotFoundError as exc:
            raise VersionError(
                f"{self.target.name} 在提交前不见了（可能被移动/删除），没有写",
                code=CODE_CHANGED) from exc
        live = self._live_identity()
        if live is not None and live != self.expected:
            self.close()
            raise VersionError(
                f"{self.target.name} 在读之后被别的程序改过了：本次没有写入"
                "（原件保持别人那一版）。请重新读一遍确认后再改",
                code=CODE_CHANGED)
        # 只读属性：新提交面是"改名 + 排他创建"，这两步只要目录权限——**不会**像
        # `os.replace` 那样被文件自己的只读属性挡住。所以这里显式按属性拒绝，
        # 否则"只读文件被悄悄改成功"，与用户在资源管理器里看到的属性自相矛盾。
        mode = self._live_mode()
        if mode is not None and not (mode & stat.S_IWRITE):
            self.close()
            raise VersionError(
                f"{self.target.name} 是只读文件（只读属性或权限不足）：没有写入，"
                "要改请先在属性里去掉「只读」", code="fs_write_failed")
        return self

    def _live_mode(self):
        if self._fd is None:
            try:
                return os.lstat(str(self.target)).st_mode
            except OSError:
                return None
        try:
            return os.fstat(self._fd).st_mode
        except OSError:
            return None

    def __exit__(self, *_exc) -> bool:
        self.close()
        return False

    def close(self) -> None:
        fd, self._fd = self._fd, None
        if fd is not None:
            try:
                os.close(fd)                     # 关 fd 即关掉 CreateFileW 的句柄
            except OSError:
                pass

    def _live_identity(self):
        if self._fd is None:
            return None
        try:
            return identity(os.fstat(self._fd))
        except OSError:
            return None

    def verify(self) -> None:
        """提交前再核一次：句柄上的身份必须还是期望那一份。"""
        if self.expected is MISSING:
            return
        live = self._live_identity()
        if live is None:                        # 非 Windows：按路径复核（强度较弱，报告已写明）
            live = version_of(self.target)
        if live != self.expected:
            raise VersionError(
                f"{self.target.name} 在读之后被别的程序改过了：本次没有写入"
                "（原件保持别人那一版）。请重新读一遍确认后再改",
                code=CODE_CHANGED)

    # ------------------------------------------------------------------ 发布
    def _keeper_path(self) -> Path:
        """挪开时的临时名字：**同目录兄弟文件**（不建目录）。

        早先版本把它放在 `.<名字>.commit/` 子目录里，每提交一次就 mkdir + rmdir：
        单次编辑多 1.2 ms，四线程并发时实测从 20 ms 涨到 71 ms（元数据操作被文件系统
        串行化了）。同目录兄弟文件省掉两次目录操作，崩溃时最多留一个隐藏的
        `.*.keeper` 文件（不在撤销扫描的名字空间里，不会被误当成备份）。
        """
        return self.target.parent / f".{self.target.name}.{uuid.uuid4().hex[:12]}.keeper"

    def publish(self, staged) -> tuple[int, int, int, int]:
        """按版本条件把 ``staged`` 发布到目标名字上；冲突就中止（不覆盖别人）。

        返回**发布之后目标身份** ``(dev, ino, size, mtime_ns)``：调用方拿它当
        "盘上现在这一份就是我刚写的"的凭据（``agent_write`` 把它记在备份旁，撤销时
        用它当版本条件——见那边的 `_record_published`）。取身份只有两种来源，都是
        **提交那一刻**的那一份：硬链接与 staged 同 inode；排他占位那条路取的是
        刚写完内容的那只句柄。
        """
        staged = Path(str(staged))
        try:
            self.verify()
            if self.expected is MISSING:
                return self._publish_exclusive(
                    staged, conflict_code=CODE_CHANGED,
                    conflict_message=f"{self.target.name} 已经存在（本次要求新文件），没有写")
            return self._publish_over_existing(staged)
        finally:
            self._quiet_unlink(staged)

    def _publish_over_existing(self, staged: Path) -> tuple[int, int, int, int]:

        keeper = self._keeper_path()
        try:
            os.replace(str(self.target), str(keeper))
        except OSError as exc:
            raise VersionError(
                f"{self.target.name} 现在换不了名（{type(exc).__name__}）："
                "本次没有写入，原件没有动", code="fs_write_failed") from exc
        try:
            landed = identity(os.lstat(str(keeper)))
        except OSError as exc:
            self._restore_keeper(keeper)
            raise VersionError(
                f"核对 {self.target.name} 时读不到挪开的那份（{type(exc).__name__}）："
                "已尽量还原，本次没有写入", code=CODE_CHANGED) from exc
        if landed != self.expected:
            self._restore_keeper(keeper)
            raise VersionError(
                f"{self.target.name} 在读之后被别的程序换掉了：本次没有写入，"
                "盘上保留的是别人那一版（已尽力放回原位置）", code=CODE_CHANGED)
        try:
            published = self._publish_exclusive(
                staged, conflict_code=CODE_CONFLICT,
                conflict_message=(
                    f"{self.target.name} 在提交的一瞬间被别人抢先创建了：本次没有写入，"
                    "对方的文件一个字节没动"))
        except VersionError:
            parked = self._park_keeper(keeper)
            raise VersionError(
                f"{self.target.name} 在提交的一瞬间被别人抢先创建了：本次没有写入，"
                f"对方的文件保留在原名；你的期望版本留了一份在 {parked}",
                code=CODE_CONFLICT) from None
        except BaseException:
            # 任何**其它**发布失败（磁盘满、权限、句柄问题……）：此刻名字是空的，
            # 必须把核对过的那一份搬回去，绝不允许"原地留下一个空名字"。
            self._restore_keeper(keeper)
            raise
        self._quiet_unlink(keeper)
        return published

    def _publish_exclusive(self, staged: Path, *, conflict_code: str,
                           conflict_message: str) -> tuple[int, int, int, int]:
        try:
            info = os.lstat(str(staged))         # 硬链接前后同一个 inode：链接前取即可
            os.link(str(staged), str(self.target))
            return identity(info)
        except FileExistsError:
            raise VersionError(conflict_message, code=conflict_code) from None
        except OSError:
            pass                                # 文件系统不支持硬链接 → 退回排他占位
        try:
            fd = os.open(str(self.target),
                         os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0),
                         0o600)
        except FileExistsError:
            raise VersionError(conflict_message, code=conflict_code) from None
        except OSError as exc:
            if os.path.lexists(str(self.target)):
                raise VersionError(conflict_message, code=conflict_code) from exc
            raise
        try:
            with os.fdopen(fd, "wb") as out, open(staged, "rb") as inp:
                shutil.copyfileobj(inp, out, 1024 * 1024)
                out.flush()
                os.fsync(out.fileno())
                return identity(os.fstat(out.fileno()))
        except BaseException:
            self._quiet_unlink(self.target)
            raise

    def _restore_keeper(self, keeper: Path) -> None:
        """把挪开的那一份搬回原名（只在名字空着时做，绝不覆盖别的文件）。"""
        if os.path.lexists(str(self.target)):
            self._park_keeper(keeper)
            return
        try:
            os.replace(str(keeper), str(self.target))
        except OSError:
            self._park_keeper(keeper)

    def _park_keeper(self, keeper: Path) -> Path:
        """名字被占了：把期望版本留成一份**冲突副本**，并在消息里给出路径。"""
        stamp = uuid.uuid4().hex[:8]
        parked = self.target.parent / f"{self.target.name}.冲突副本-{stamp}"
        counter = 0
        while os.path.lexists(str(parked)):
            counter += 1
            parked = self.target.parent / f"{self.target.name}.冲突副本-{stamp}-{counter}"
        try:
            os.replace(str(keeper), str(parked))
        except OSError:
            return keeper
        return parked

    @staticmethod
    def _quiet_unlink(path) -> bool:
        try:
            os.unlink(str(path))
            return True
        except OSError:
            return False


def stage_from(source: Path, target: Path) -> Path:
    """把 ``source`` **流式**写成目标同目录的临时文件（撤销恢复大文件也不整份进内存）。"""
    target = Path(str(target))
    handle = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
    fd, name = handle
    try:
        with os.fdopen(fd, "wb") as out, open(source, "rb") as inp:
            shutil.copyfileobj(inp, out, 1024 * 1024)
            out.flush()
            os.fsync(out.fileno())
    except BaseException:
        VersionGuard._quiet_unlink(Path(name))
        raise
    return Path(name)


def stage_bytes(target: Path, data: bytes) -> Path:
    """写一份同目录临时文件（write + flush + fsync）；失败自己清干净。"""
    target = Path(str(target))
    handle = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
    fd, name = handle
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
    except BaseException:
        VersionGuard._quiet_unlink(Path(name))
        raise
    return Path(name)
