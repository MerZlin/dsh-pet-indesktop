# -*- coding: utf-8 -*-
"""桥文件写者的三态存活探活——**唯一实现**。

``dsh-<pid>.jsonl`` 的写者还在不在：``True`` 活着 / ``False`` **确定**已死 /
``None`` 判不了（权限拒绝、平台探活异常）。两个消费者共用这一份判据：本包的
``DirGlobTailer`` 陈旧文件清理，与 ``__init__.py`` 里 ``DshMonitor`` 的活跃写者
探活。**不许各自留一份**：两份一定会对「权限拒绝」给出不同回答，而其中一个是
误判死亡（探不动活着的写者 → 撤掉用户还在等的交互）。

**patch 面（重要）**：``_os_kill_signal_0`` / ``_win32_kernel32`` 是单测注入的 OS
边界，它们只在**本模块的全局名**里被查找。补丁打在 ``pet.agent_link`` 上不会改变
这里的取值，所以要注入边界就 patch ``pet.agent_link.writer_liveness``。
"""

import errno
import logging
import os
from .. import platform_facts

log = logging.getLogger("dsh-pet-standalone")


#: 探活的错误分类口径（**只分类，绝不提权**）：
#: - Win ``OpenProcess`` 失败时 ``ERROR_INVALID_PARAMETER(87)`` = 没有这个 pid → 确定已死
#:   （同 ``slot_manager.pid_alive`` 的既有判定口径）；``ERROR_ACCESS_DENIED(5)`` =
#:   进程存在但探不动（受保护进程 / 别的用户 / 更高完整性级别 / 更早的会话）→ **判不了**；
#: - POSIX ``os.kill(pid, 0)`` 只有 ``ESRCH`` 才证明"没有这个 pid"；``EPERM``/``EACCES``
#:   说明进程存在但无权发信号 → 同样判不了。
#: 判不了就报判不了：把它判死会撤掉**活着**的写者的忙态与待处理交互（用户还在等的
#: 气泡消失）。为此不申请任何更高权限（不改令牌、不加 SeDebugPrivilege）。
_WIN_ERROR_ACCESS_DENIED = 5
_WIN_ERROR_INVALID_PARAMETER = 87
_WIN_STILL_ACTIVE = 259
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000


def _os_kill_signal_0(pid: int) -> None:
    """POSIX 探活的 OS 边界（单独成函数 = 单测可分别注入 ESRCH / EPERM）。"""
    os.kill(pid, 0)


def _win32_kernel32():
    """Windows 探活的 OS 边界（单独成函数 = 单测可在任何平台注入假 kernel32）。"""
    import ctypes
    return ctypes.windll.kernel32


def _probe_writer_pid_posix(pid: int) -> bool | None:
    """POSIX 三态探活：只有 ``ESRCH``（没有这个 pid）与超出 pid 范围算确定已死。"""
    try:
        _os_kill_signal_0(int(pid))
        return True
    except OverflowError:
        # 超出 pid_t 表示范围的 pid 抛的不是 OSError：这样的 pid 不可能存在。
        return False
    except OSError as exc:
        if exc.errno == errno.ESRCH:
            return False
        # EPERM/EACCES（进程存在但无权探它）与任何未知 errno：判不了，绝不判死。
        log.debug("桥文件写者探活不可判定 pid=%s errno=%s", pid, exc.errno)
        return None


def _probe_writer_pid_windows(pid: int) -> bool | None:
    """Windows 三态探活：只有"没有这个 pid"与"退出码已不是 STILL_ACTIVE"算确定已死。"""
    import ctypes

    kernel32 = _win32_kernel32()
    try:
        # 最小必要权限（只查、不改）：权限越大越容易在受保护进程上被拒绝。
        handle = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    except OverflowError:
        # 超出 Win32 进程 ID 表示范围的 pid（ctypes 按 c_int 转换时溢出）：不可能存在。
        return False
    if not handle:
        err = int(kernel32.GetLastError())
        if err == _WIN_ERROR_INVALID_PARAMETER:
            return False        # 没有这个 pid：确定已死
        if err == _WIN_ERROR_ACCESS_DENIED:
            # 进程**存在**但我们查不了它（受保护进程/别的用户/更高完整性级别/更早的
            # 会话）：判不了存活之外的任何事。绝不为此提权（口径见上方常量注释）。
            log.debug("桥文件写者探活不可判定（拒绝访问）pid=%s", pid)
            return None
        # 其余错误码同样判不了。
        log.debug("桥文件写者探活不可判定 pid=%s winerr=%s", pid, err)
        return None
    try:
        # 句柄打得开 ≠ 进程还活着：进程被 TerminateProcess、父进程还握着句柄时，
        # 进程对象不销毁、OpenProcess 一路成功——只有退出码仍是 STILL_ACTIVE 才算活。
        # 退出码是 DWORD：Windows 上 C ``long`` 就是 32 位（``wintypes.DWORD`` 即
        # ``c_ulong``），这里直接用 c_ulong，省掉只在 Windows 存在的 ``ctypes.wintypes``
        # 导入（本函数的注入式单测要在 Linux/macOS 上跑）。
        code = ctypes.c_ulong()
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
            # 句柄在手却读不到退出码：异常情况，判不了存活，也不判死。
            log.debug("桥文件写者退出码读取失败 pid=%s", pid)
            return None
        return code.value == _WIN_STILL_ACTIVE
    finally:
        kernel32.CloseHandle(handle)


def _bridge_writer_alive(pid: int) -> bool | None:
    """桥文件写者（``dsh-<pid>.jsonl``）是否还活着。

    True = 存活；False = **确定**已死；**None = 判定失败**（权限拒绝/平台探活异常），
    调用方按保守处理——不清理、不退役、照常轮询。

    为什么本模块自守这份三态、而不是复用 ``slot_manager.pid_alive``：后者的布尔语义
    被多处消费（本批**不动它**），而它的 bool 把"权限拒绝"与"没有这个 pid"压成同一个
    False。多实例场景下那是一次**误判死亡**：探不动活着的写者 → 撤掉它的忙态与待处理
    交互。分类细则见 :func:`_probe_writer_pid_windows` / :func:`_probe_writer_pid_posix`；
    陈旧文件清理（:meth:`DirGlobTailer._cleanup_stale_dead_writers`）与活跃写者探活
    （:meth:`DshMonitor._maybe_probe_dead_writers`）共用这一处判定。
    """
    if pid <= 0:
        return None
    try:
        if platform_facts.is_windows():
            return _probe_writer_pid_windows(pid)
        return _probe_writer_pid_posix(pid)
    except Exception:
        log.debug("桥文件写者探活失败 pid=%s", pid, exc_info=True)
        return None
