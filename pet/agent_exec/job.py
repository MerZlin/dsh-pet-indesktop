# -*- coding: utf-8 -*-
"""受控执行 v2 的 Win32 内核层：挂起创建 → 入 Job → 恢复（SPEC §1.8 / §2.4）。

**与 `pet/win_job.py` 的关系：一行不共享。** 那个模块是 ffmpeg 的尽力清理
（模块级单例 job、「Popen 之后再 Assign」、「入组失败就静默忽略」），语义与本层
相反——本层要求「目标代码运行前已在 Job 管辖之下」，任一步失败**零执行**，且每次
执行一个独立 Job。同名 API 各写各的封装（spec §2.4.2 明写不许复用/修改/引用）。

本模块只做内核调用与句柄所有权，不做超时/采集/结算（那些在 `executor.py`）：

| 步骤 | 规范落点 | 本层入口 |
|---|---|---|
| J2 `CreateJobObjectW` | §2.4.3 | `JobObject.create()` |
| J3 `SetInformationJobObject(KILL_ON_JOB_CLOSE \\| DIE_ON_UNHANDLED_EXCEPTION)` | §2.4.3 / §2.7.6 | 同上（只设这两个 flag） |
| J4 `CreateProcessW(CREATE_SUSPENDED)` | §2.4.3 | `spawn_suspended()` |
| J6 `AssignProcessToJobObject` | §2.4.3 | `JobObject.assign()` |
| J8d `ResumeThread` | §2.4.3 | `SuspendedProcess.resume()` |
| J4b 挂起进程终止验证 | §2.4.3 | `SuspendedProcess.terminate_checked()` |
| J10 `TerminateJobObject` | §2.4.3 | `JobObject.terminate()` |
| J11 `ActiveProcesses == 0` | §2.4.3 | `JobObject.active_processes()` |
| J12 `CloseHandle` | §2.4.3 | `JobObject.close()` / `SuspendedProcess.close()` |

六个「不许静默降级」的硬约束：

1. **不用 `subprocess.Popen` 建进程**（§1.1）：`CreateProcessW` 必须带
   `CREATE_SUSPENDED` 才有「运行前已入组」的窗口。`subprocess` 只用来调纯函数
   `list2cmdline` 做命令行序列化（不派生进程）。
2. **继承句柄最小化**（§2.4.2）：`STARTUPINFOEXW` +
   `PROC_THREAD_ATTRIBUTE_HANDLE_LIST` 恰好放三个句柄——stdout 写端、stderr
   写端、stdin 的 `NUL`。管道读端、进程/线程句柄、Job 句柄一律非可继承。
3. **父进程立刻关写端**（§2.4.2）：`CreateProcessW` 返回后无论成功失败都关，
   否则父进程自己持有的写端会让读线程永远等不到 EOF。
4. **失败必须带 code 抛**（§2.4.3）：`JobError.code` 是 §2.7.4 的原因码
   （`job_create` / `job_config` / `spawn` / `job_assign` / `resume` /
   `terminate_failed` / `wait_failed` / `job_query_failed` / `job_close_failed`），
   由 `executor.py` 映射成 `(status, reason)`。任何一处「拿不准就继续」都是缺陷。
5. **`CreateProcessW` 成功即确立所有权**（§2.4.3 J4b）：从那一刻起本函数的任何异常
   路径都先 `TerminateProcess` + 有界 `WaitForSingleObject` **证明**进程退出，再关句柄；
   只关句柄不终止进程会把一个挂起进程留成孤儿（关 Job 也无效——此时还没入组）。
   清理这一步本身失败时，抛出的 `code` 是清理类的码，原原因落 `original_code`。
6. **同一个句柄只有一条释放路径**：`open_osfhandle` 成功后读端句柄归 CRT，本模块不再
   对原始句柄调 `CloseHandle`；`SuspendedProcess.close()` 的失败不吞（见其 docstring）。

测试 seam：`_api()` 返回模块级 `WinDLL` 实例，测试直接给它的属性赋假实现即可注入
失败（`ctypes` 的 `WinDLL` 查找走 `__getattr__`，实例属性优先）。产品代码里没有
任何「失败开关」。
"""

from __future__ import annotations

import ctypes
import os
import subprocess  # 只用纯函数 list2cmdline 序列化命令行，绝不派生进程（§1.1）
from ctypes import wintypes

from .. import platform_facts

__all__ = [
    "CLEANUP_LIMIT_S",
    "INVALID_HANDLE_VALUE",
    "JobError",
    "JobObject",
    "SuspendedProcess",
    "WAIT_FAILED",
    "WAIT_OBJECT_0",
    "WAIT_TIMEOUT",
    "pipe_available",
    "platform_available",
    "spawn_suspended",
    "system_root",
    "token_is_elevated",
]

#: 清理上限（§2.4.3 J11 / §2.7.5「清理 ≤10s 且占槽」）。
CLEANUP_LIMIT_S = 10.0

# ---- CreateProcessW / Job Object 常量（winnt.h） ---------------------------
CREATE_SUSPENDED = 0x00000004
CREATE_UNICODE_ENVIRONMENT = 0x00000400
EXTENDED_STARTUPINFO_PRESENT = 0x00080000
STARTF_USESTDHANDLES = 0x00000100
#: **windowed 父进程起 console 子进程必须带这一位**（2026-10-26 实机）：
#: 桌宠是 no-console 进程，不带它时 Windows 会给 cmd.exe 新建一个控制台窗口——
#: 用户看到黑窗一闪，实测无控制台父进程下探针从 21ms 涨到 863ms，且 conhost 在
#: 继承管道句柄时会以 0x800700E8（ERROR_NO_DATA，管道正在被关闭）报错弹窗。
#: 我们的 stdout/stderr 全走自己的管道、stdin 是 NUL，本来就不需要控制台。
CREATE_NO_WINDOW = 0x08000000

JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
JOB_OBJECT_BASIC_ACCOUNTING_INFORMATION = 1
#: 「最后一个 job 句柄关闭时杀掉组内所有进程」——强杀场景下唯一还工作的机制。
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
#: 未处理异常即终止（§2.4.3 J3；§2.7.6 明写只设这两个 flag）。
JOB_OBJECT_LIMIT_DIE_ON_UNHANDLED_EXCEPTION = 0x00000400

PROC_THREAD_ATTRIBUTE_HANDLE_LIST = 0x00020002
HANDLE_FLAG_INHERIT = 0x00000001

WAIT_OBJECT_0 = 0x00000000
WAIT_TIMEOUT = 0x00000102
WAIT_FAILED = 0xFFFFFFFF
STILL_ACTIVE = 259

#: `CreateFileW` 的失败哨兵：**按指针宽度取 -1**（32 位是 `0xFFFFFFFF`，64 位是
#: `0xFFFFFFFFFFFFFFFF`）。它不是 0，所以「真值判空」这种写法抓不到它。
_POINTER_MASK = (1 << (ctypes.sizeof(ctypes.c_void_p) * 8)) - 1
INVALID_HANDLE_VALUE = _POINTER_MASK

#: 管道 peek 的「读端已无写端」错误码（所有写端关闭 = EOF，不是失败）。
ERROR_BROKEN_PIPE = 109
ERROR_PIPE_NOT_CONNECTED = 233

GENERIC_READ = 0x80000000
FILE_SHARE_READ = 0x00000001
FILE_SHARE_WRITE = 0x00000002
OPEN_EXISTING = 3
TOKEN_QUERY = 0x0008
TOKEN_ELEVATION_CLASS = 20


class JobError(RuntimeError):
    """内核层失败。`code` 是 §2.7.4 的原因码，调用方不得把它吞成成功。

    `original_code` 只在「失败关闭本身又失败」时有值：正常路径是失败带 code 抛出，
    但如果抛出的这一步还牵出更坏的消息（例如 `CreateProcessW` 已成功、进程却没能
    证明退出），`code` 必须是清理类的码，被覆盖的原原因记在这里——调用方据此写
    §2.7.4 的 `cleanup_failed` 行（原原因进 `original_*`），而不是把原原因丢掉。
    """

    def __init__(self, code: str, detail: str = "", *, original_code: str | None = None) -> None:
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code
        self.detail = detail
        self.original_code = original_code


# ---- ctypes 结构体 ---------------------------------------------------------


class _STARTUPINFOW(ctypes.Structure):
    _fields_ = [
        ("cb", wintypes.DWORD),
        ("lpReserved", wintypes.LPWSTR),
        ("lpDesktop", wintypes.LPWSTR),
        ("lpTitle", wintypes.LPWSTR),
        ("dwX", wintypes.DWORD),
        ("dwY", wintypes.DWORD),
        ("dwXSize", wintypes.DWORD),
        ("dwYSize", wintypes.DWORD),
        ("dwXCountChars", wintypes.DWORD),
        ("dwYCountChars", wintypes.DWORD),
        ("dwFillAttribute", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("wShowWindow", wintypes.WORD),
        ("cbReserved2", wintypes.WORD),
        ("lpReserved2", ctypes.POINTER(ctypes.c_byte)),
        ("hStdInput", wintypes.HANDLE),
        ("hStdOutput", wintypes.HANDLE),
        ("hStdError", wintypes.HANDLE),
    ]


class _STARTUPINFOEXW(ctypes.Structure):
    _fields_ = [
        ("StartupInfo", _STARTUPINFOW),
        ("lpAttributeList", ctypes.c_void_p),
    ]


class _PROCESS_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("hProcess", wintypes.HANDLE),
        ("hThread", wintypes.HANDLE),
        ("dwProcessId", wintypes.DWORD),
        ("dwThreadId", wintypes.DWORD),
    ]


class _SECURITY_ATTRIBUTES(ctypes.Structure):
    _fields_ = [
        ("nLength", wintypes.DWORD),
        ("lpSecurityDescriptor", ctypes.c_void_p),
        ("bInheritHandle", wintypes.BOOL),
    ]


class _IO_COUNTERS(ctypes.Structure):
    _fields_ = [
        ("ReadOperationCount", ctypes.c_ulonglong),
        ("WriteOperationCount", ctypes.c_ulonglong),
        ("OtherOperationCount", ctypes.c_ulonglong),
        ("ReadTransferCount", ctypes.c_ulonglong),
        ("WriteTransferCount", ctypes.c_ulonglong),
        ("OtherTransferCount", ctypes.c_ulonglong),
    ]


class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_longlong),
        ("PerJobUserTimeLimit", ctypes.c_longlong),
        ("LimitFlags", ctypes.c_uint32),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", ctypes.c_uint32),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", ctypes.c_uint32),
        ("SchedulingClass", ctypes.c_uint32),
    ]


class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
        ("IoInfo", _IO_COUNTERS),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


class _JOBOBJECT_BASIC_ACCOUNTING_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("TotalUserTime", ctypes.c_longlong),
        ("TotalKernelTime", ctypes.c_longlong),
        ("ThisPeriodTotalUserTime", ctypes.c_longlong),
        ("ThisPeriodTotalKernelTime", ctypes.c_longlong),
        ("TotalPageFaultCount", wintypes.DWORD),
        ("TotalProcesses", wintypes.DWORD),
        ("ActiveProcesses", wintypes.DWORD),
        ("TotalTerminatedProcesses", wintypes.DWORD),
    ]


_kernel32 = None
_advapi32 = None


def _token_api():
    """advapi32 的令牌接口（`OpenProcessToken` / `GetTokenInformation` 不在 kernel32）。"""
    global _advapi32
    if _advapi32 is not None:
        return _advapi32
    if not platform_facts.is_windows():
        raise JobError("platform_unsupported", "本平台没有 Win32 令牌接口")
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    advapi32.OpenProcessToken.restype = wintypes.BOOL
    advapi32.OpenProcessToken.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE),
    ]
    advapi32.GetTokenInformation.restype = wintypes.BOOL
    advapi32.GetTokenInformation.argtypes = [
        wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    _advapi32 = advapi32
    return advapi32


def _api():
    """惰性取 kernel32 并声明签名（不声明 argtypes 时 64 位句柄会被截断）。

    返回的是 `WinDLL` 实例本身：测试用「给属性赋假实现」注入失败（见模块头）。
    """
    global _kernel32
    if _kernel32 is not None:
        return _kernel32
    if not platform_facts.is_windows():
        raise JobError("platform_unsupported", "本平台没有 Job Object（只有 Windows 有）")
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    kernel32.SetInformationJobObject.restype = wintypes.BOOL
    kernel32.SetInformationJobObject.argtypes = [
        wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
    ]
    kernel32.QueryInformationJobObject.restype = wintypes.BOOL
    kernel32.QueryInformationJobObject.argtypes = [
        wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD, ctypes.c_void_p,
    ]
    kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
    kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    kernel32.TerminateJobObject.restype = wintypes.BOOL
    kernel32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
    kernel32.CreateProcessW.restype = wintypes.BOOL
    kernel32.CreateProcessW.argtypes = [
        wintypes.LPCWSTR, wintypes.LPWSTR, ctypes.c_void_p, ctypes.c_void_p,
        wintypes.BOOL, wintypes.DWORD, ctypes.c_void_p, wintypes.LPCWSTR,
        ctypes.c_void_p, ctypes.POINTER(_PROCESS_INFORMATION),
    ]
    kernel32.CreatePipe.restype = wintypes.BOOL
    kernel32.CreatePipe.argtypes = [
        ctypes.POINTER(wintypes.HANDLE), ctypes.POINTER(wintypes.HANDLE),
        ctypes.POINTER(_SECURITY_ATTRIBUTES), wintypes.DWORD,
    ]
    kernel32.CreateFileW.restype = wintypes.HANDLE
    kernel32.CreateFileW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
        ctypes.POINTER(_SECURITY_ATTRIBUTES), wintypes.DWORD, wintypes.DWORD,
        wintypes.HANDLE,
    ]
    kernel32.SetHandleInformation.restype = wintypes.BOOL
    kernel32.SetHandleInformation.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD]
    kernel32.PeekNamedPipe.restype = wintypes.BOOL
    kernel32.PeekNamedPipe.argtypes = [
        wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(wintypes.DWORD),
    ]
    kernel32.InitializeProcThreadAttributeList.restype = wintypes.BOOL
    kernel32.InitializeProcThreadAttributeList.argtypes = [
        ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(ctypes.c_size_t),
    ]
    kernel32.UpdateProcThreadAttribute.restype = wintypes.BOOL
    kernel32.UpdateProcThreadAttribute.argtypes = [
        ctypes.c_void_p, wintypes.DWORD, ctypes.c_size_t, ctypes.c_void_p,
        ctypes.c_size_t, ctypes.c_void_p, ctypes.c_void_p,
    ]
    kernel32.DeleteProcThreadAttributeList.restype = None
    kernel32.DeleteProcThreadAttributeList.argtypes = [ctypes.c_void_p]
    kernel32.ResumeThread.restype = wintypes.DWORD
    kernel32.ResumeThread.argtypes = [wintypes.HANDLE]
    kernel32.TerminateProcess.restype = wintypes.BOOL
    kernel32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    kernel32.WaitForSingleObject.restype = wintypes.DWORD
    kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel32.GetExitCodeProcess.restype = wintypes.BOOL
    kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel32.CloseHandle.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    kernel32.GetCurrentProcess.argtypes = []
    kernel32.GetWindowsDirectoryW.restype = wintypes.UINT
    kernel32.GetWindowsDirectoryW.argtypes = [wintypes.LPWSTR, wintypes.UINT]
    _kernel32 = kernel32
    return kernel32


def platform_available() -> bool:
    """平台前置（§2.4.1）：非 Windows 或 kernel32 不可用 → 整个执行功能不可用。

    这里只回答「这个平台有没有 Job Object 这套保证」，不看单次创建成功与否；
    单次创建失败的结论是 J2 的 `job_create`，由启用探针落成 latch。
    """
    if not platform_facts.is_windows():
        return False
    try:
        _api()
    except (JobError, OSError):
        return False
    return True


def _syscall(name: str, *args):
    return getattr(_api(), name)(*args)


def _windows_wstring(reader_name: str) -> str:
    api = _api()
    buffer = ctypes.create_unicode_buffer(260)
    length = getattr(api, reader_name)(buffer, len(buffer))
    if not length:
        raise JobError("platform_unsupported", f"{reader_name} 返回空（GetLastError={ctypes.get_last_error()}）")
    return buffer.value


def system_root() -> str:
    """`SystemRoot` 的可信取值：`GetWindowsDirectoryW`，**不继承**进程环境（§2.6.2）。"""
    return _windows_wstring("GetWindowsDirectoryW")


def token_is_elevated() -> bool:
    """当前进程是否以提权令牌运行（§2.4.1：提权 → 执行功能整体拒绝启用）。

    读不出令牌信息时**抛错**而不是返回 False——证明不了「未提权」就不能启用执行。
    """
    api = _token_api()
    token = wintypes.HANDLE()
    if not api.OpenProcessToken(
        _syscall("GetCurrentProcess"), TOKEN_QUERY, ctypes.byref(token)
    ):
        raise JobError(
            "platform_unsupported",
            f"OpenProcessToken 失败（GetLastError={ctypes.get_last_error()}）",
        )
    try:
        value = wintypes.DWORD(0)
        returned = wintypes.DWORD(0)
        if not api.GetTokenInformation(
            token, TOKEN_ELEVATION_CLASS,
            ctypes.byref(value), ctypes.sizeof(value), ctypes.byref(returned),
        ):
            raise JobError(
                "platform_unsupported",
                f"GetTokenInformation 失败（GetLastError={ctypes.get_last_error()}）",
            )
        return bool(value.value)
    finally:
        _syscall("CloseHandle", token)


def _handle_value(handle) -> int | None:
    """`ctypes` 句柄（`c_void_p`）→ int；0/None → None。

    注意 Python 3.13 的 `int(c_void_p)` 会去 parse 内部缓冲（不是取地址），
    这里一律用 `.value`。
    """
    if handle is None:
        return None
    value = handle if isinstance(handle, int) else getattr(handle, "value", None)
    return int(value) if value else None


class JobObject:
    """一次执行的独立 Job（§2.4.2：每个执行一个，句柄不可继承，绝不共享）。"""

    def __init__(self, handle: int) -> None:
        self._handle: int | None = int(handle)

    # ---- 构造与配置（J2 / J3） -------------------------------------------

    @classmethod
    def create(cls) -> "JobObject":
        """J2 + J3：建 job 并设 KILL_ON_JOB_CLOSE | DIE_ON_UNHANDLED_EXCEPTION。"""
        api = _api()
        try:
            handle = _handle_value(api.CreateJobObjectW(None, None))
        except JobError:
            raise
        except OSError as exc:  # pragma: no cover - 平台层异常
            raise JobError("job_create", str(exc)) from exc
        if not handle:
            raise JobError("job_create", f"CreateJobObjectW 失败（GetLastError={ctypes.get_last_error()}）")
        job = cls(handle)
        try:
            info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
            info.BasicLimitInformation.LimitFlags = (
                JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE | JOB_OBJECT_LIMIT_DIE_ON_UNHANDLED_EXCEPTION
            )
            if not api.SetInformationJobObject(
                ctypes.c_void_p(handle),
                JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
                ctypes.byref(info),
                ctypes.sizeof(info),
            ):
                raise JobError(
                    "job_config",
                    f"SetInformationJobObject 失败（GetLastError={ctypes.get_last_error()}）",
                )
        except JobError:
            job.close_quietly()  # J3 失败路径：关 job 后进收尾
            raise
        return job

    @property
    def handle(self) -> int:
        if self._handle is None:
            raise JobError("job_close_failed", "job 句柄已关闭")
        return self._handle

    # ---- 入组（J6） ------------------------------------------------------

    def assign(self, process_handle: int) -> None:
        """J6：把挂起进程放进本 job。失败抛 `job_assign`，调用方必须走 J4b。"""
        if not _syscall("AssignProcessToJobObject", ctypes.c_void_p(self.handle), ctypes.c_void_p(process_handle)):
            raise JobError(
                "job_assign",
                f"AssignProcessToJobObject 失败（GetLastError={ctypes.get_last_error()}）",
            )

    # ---- 观测（J11） -----------------------------------------------------

    def active_processes(self) -> int:
        """`ActiveProcesses`。查询失败抛 `job_query_failed`——**绝不**当成 0（§2.4.2）。"""
        info = _JOBOBJECT_BASIC_ACCOUNTING_INFORMATION()
        if not _syscall(
            "QueryInformationJobObject",
            ctypes.c_void_p(self.handle),
            JOB_OBJECT_BASIC_ACCOUNTING_INFORMATION,
            ctypes.byref(info),
            ctypes.sizeof(info),
            None,
        ):
            raise JobError(
                "job_query_failed",
                f"QueryInformationJobObject 失败（GetLastError={ctypes.get_last_error()}）",
            )
        return int(info.ActiveProcesses)

    # ---- 终止（J10） -----------------------------------------------------

    def terminate(self) -> bool:
        """J10：杀组内全部进程。返回 False 时调用方**仍然要**等清空（不是结束）。"""
        if not _syscall("TerminateJobObject", ctypes.c_void_p(self.handle), 1):
            return False
        return True

    # ---- 释放（J12） -----------------------------------------------------

    def close(self) -> None:
        """J12：关 job 句柄。失败抛 `job_close_failed`（`KILL_ON_JOB_CLOSE` 仍是兜底）。

        **失败时保留句柄号**：那不是「关不掉」而是「还没关成」，释放路径（最短的
        「只关句柄」路径）还要再试一次。调用前先把号码清掉等于把可重试变成永久泄漏。
        """
        if self._handle is None:
            return
        handle = self._handle
        try:
            closed = bool(_syscall("CloseHandle", ctypes.c_void_p(handle)))
        except BaseException as exc:  # noqa: BLE001 - 内核层异常同样不许吃掉句柄号
            raise JobError("job_close_failed", f"CloseHandle(job) 抛异常：{exc}") from exc
        if not closed:
            raise JobError(
                "job_close_failed",
                f"CloseHandle(job) 失败（GetLastError={ctypes.get_last_error()}）",
            )
        self._handle = None

    def close_quietly(self) -> None:
        """释放路径用：不抛异常（失败只意味着内核兜底没被主动触发）。"""
        try:
            self.close()
        except JobError:
            pass


class SuspendedProcess:
    """`CreateProcessW` 出来的挂起进程 + 两条输出管道（§2.4.2 的句柄所有权）。"""

    def __init__(
        self,
        *,
        pid: int,
        process_handle: int,
        thread_handle: int,
        stdout_fd: int,
        stderr_fd: int,
    ) -> None:
        self.pid = int(pid)
        self.process_handle = int(process_handle)
        self.thread_handle = int(thread_handle) if thread_handle else None
        self.stdout_fd = stdout_fd
        self.stderr_fd = stderr_fd
        self.resumed = False
        self._closed = False

    # ---- 恢复（J8d） -----------------------------------------------------

    def resume(self) -> None:
        """J8d：`ResumeThread`。返回 -1（`0xFFFFFFFF`）抛 `resume`，调用方走 J4b。"""
        if self.thread_handle is None:
            raise JobError("resume", "线程句柄已关闭")
        result = _syscall("ResumeThread", ctypes.c_void_p(self.thread_handle))
        if result == 0xFFFFFFFF:
            raise JobError("resume", f"ResumeThread 失败（GetLastError={ctypes.get_last_error()}）")
        self.resumed = True

    # ---- 观测 ------------------------------------------------------------

    def wait_root(self, timeout_ms: int) -> int:
        """等根进程退出。返回 `WAIT_OBJECT_0` / `WAIT_TIMEOUT` / `WAIT_FAILED`。"""
        return int(_syscall("WaitForSingleObject", ctypes.c_void_p(self.process_handle), int(timeout_ms)))

    def exit_code(self) -> int | None:
        code = wintypes.DWORD()
        if not _syscall("GetExitCodeProcess", ctypes.c_void_p(self.process_handle), ctypes.byref(code)):
            return None
        return int(code.value)

    # ---- J4b：终止验证子协议 --------------------------------------------

    def terminate_checked(self, wait_ms: int = 5000) -> int:
        """J4b：`TerminateProcess` + 检查返回值 + 有界 `WaitForSingleObject`。

        通过 → 返回「终止后读到的退出码」（`terminate_exit_code`）；任一步失败 →
        抛 `terminate_failed` / `wait_failed`。**不关句柄就假装结束是不允许的。**
        """
        if not _syscall("TerminateProcess", ctypes.c_void_p(self.process_handle), 1):
            raise JobError(
                "terminate_failed",
                f"TerminateProcess 返回 0（GetLastError={ctypes.get_last_error()}）",
            )
        result = self.wait_root(wait_ms)
        if result != WAIT_OBJECT_0:
            raise JobError("wait_failed", f"WaitForSingleObject 返回 {result:#x}（不是 WAIT_OBJECT_0）")
        code = self.exit_code()
        if code is None:
            raise JobError("wait_failed", "进程已退出但 GetExitCodeProcess 读不出退出码")
        return code

    # ---- 释放 ------------------------------------------------------------

    def close(self, *, close_streams: bool = True) -> None:
        """关进程句柄、线程句柄与两个读端（幂等、**可重试**）。

        **失败不吞**：任一 `CloseHandle` 返回 0 都抛 `job_close_failed`（§2.4.3 J12 的
        步骤列覆盖进程 / 线程 / Job 三种句柄）。已无补偿动作——但「没有补偿动作」不等于
        「可以宣布资源已处置」，所以调用方必须把它记成 cleanup 降级（§2.7.4 的
        `cleanup_failed` 行），不许静默当成干净。

        **每项资源独立**：线程句柄、进程句柄、两个读端各自 `try`、各自记账。首项失败
        （返回 0 或抛异常）不许吃掉后面几项的关闭动作——那不是「关不掉」，而是根本
        没试过。关成功的那项立即置空/置 -1，关失败的那项**保留原值**，因此下一次
        `close()` 仍然能关到它；`_closed` 只在全部关完之后才置位（提前置位会让重试
        直接返回，把「没关成」永久固化成「已关闭」）。

        `close_streams=False` 是给「读线程仍阻塞在这条管道上」的极端收尾用的：同一个
        进程里对已被挂起读占用的同步管道句柄调 `CloseHandle` 会被拖住，宁可泄漏一个
        读端也不把结算线程挂死（Job 的 `KILL_ON_JOB_CLOSE` 仍是兜底杀进程的路径）。
        """
        if self._closed:
            return
        failures: list[str] = []
        pending = False
        for name in ("thread_handle", "process_handle"):
            handle = getattr(self, name)
            if handle is None:
                continue
            try:
                closed = bool(_syscall("CloseHandle", ctypes.c_void_p(handle)))
            except BaseException as exc:  # noqa: BLE001 - 释放路径不许被单点异常截断
                failures.append(f"CloseHandle({name}) 抛异常：{exc}")
                pending = True
                continue
            if not closed:
                failures.append(f"CloseHandle({name}) 返回 0（GetLastError={ctypes.get_last_error()}）")
                pending = True
                continue
            setattr(self, name, None)
        for attribute in ("stdout_fd", "stderr_fd"):
            fd = getattr(self, attribute)
            if fd is None or fd < 0:
                setattr(self, attribute, -1)
                continue
            if not close_streams:
                pending = True  # 本项没关（有意为之）：不能算「全关完」
                continue
            try:
                os.close(fd)
            except BaseException as exc:  # noqa: BLE001 - 同上
                failures.append(f"os.close({attribute}={fd}) 失败：{exc}")
                pending = True
                continue
            setattr(self, attribute, -1)
        if not pending:
            self._closed = True
        if failures:
            raise JobError("job_close_failed", "；".join(failures))


def pipe_available(fd: int) -> int | None:
    """这条管道当前可读的字节数；`None` 表示所有写端已关闭（EOF）。

    读线程用它做**非阻塞**判活：`os.read` 只在确认有数据时才调，因此不存在
    「读线程阻塞在内核里、清理期关不动 fd」的死锁形态（§2.4.2 的有界 join 靠这个成立）。
    失败抛 `JobError("read")`——读不了不等于读到 EOF。
    """
    import msvcrt  # 仅 Windows（同 `_read_fd`）

    try:
        handle = msvcrt.get_osfhandle(fd)
    except OSError as exc:
        raise JobError("read", f"get_osfhandle({fd}) 失败：{exc}") from exc
    available = wintypes.DWORD(0)
    if _syscall(
        "PeekNamedPipe",
        ctypes.c_void_p(handle), None, 0, None, ctypes.byref(available), None,
    ):
        return int(available.value)
    error = ctypes.get_last_error()
    if error in (ERROR_BROKEN_PIPE, ERROR_PIPE_NOT_CONNECTED):
        return None
    raise JobError("read", f"PeekNamedPipe 失败（GetLastError={error}）")


def _create_pipe() -> tuple[int, int]:
    """一条管道：(读端句柄, 写端句柄)。读端随后被设为**非**可继承。"""
    api = _api()
    attributes = _SECURITY_ATTRIBUTES(ctypes.sizeof(_SECURITY_ATTRIBUTES), None, True)
    read_end = wintypes.HANDLE()
    write_end = wintypes.HANDLE()
    if not api.CreatePipe(ctypes.byref(read_end), ctypes.byref(write_end), ctypes.byref(attributes), 0):
        raise JobError("spawn", f"CreatePipe 失败（GetLastError={ctypes.get_last_error()}）")
    read_handle = _handle_value(read_end)
    write_handle = _handle_value(write_end)
    if not read_handle or not write_handle:
        raise JobError("spawn", "CreatePipe 返回空句柄")
    if not api.SetHandleInformation(ctypes.c_void_p(read_handle), HANDLE_FLAG_INHERIT, 0):
        _syscall("CloseHandle", ctypes.c_void_p(read_handle))
        _syscall("CloseHandle", ctypes.c_void_p(write_handle))
        raise JobError("spawn", f"SetHandleInformation(读端) 失败（GetLastError={ctypes.get_last_error()}）")
    return read_handle, write_handle


def _open_null_input() -> int:
    """`stdin` 用的 `NUL`（可继承）：执行是批处理语义，不提供交互输入（§2.4.2）。"""
    api = _api()
    attributes = _SECURITY_ATTRIBUTES(ctypes.sizeof(_SECURITY_ATTRIBUTES), None, True)
    handle = _handle_value(
        api.CreateFileW(
            "NUL", GENERIC_READ, FILE_SHARE_READ | FILE_SHARE_WRITE,
            ctypes.byref(attributes), OPEN_EXISTING, 0, None,
        )
    )
    # `CreateFileW` 的失败哨兵是 INVALID_HANDLE_VALUE（指针宽度的 -1），不是 0：
    # 只判「真值」会把这个 -1 当成合法句柄继续下去。按指针宽度掩码比较，兼容
    # 内核层给出的无符号值与测试注入的有符号 -1 两种表示。
    if handle is None or (handle & _POINTER_MASK) == INVALID_HANDLE_VALUE:
        raise JobError("spawn", f"CreateFileW(NUL) 失败（GetLastError={ctypes.get_last_error()}）")
    return handle


def _read_fd(handle: int) -> int:
    import msvcrt  # 仅 Windows：模块顶层 import 会让 POSIX 上连导入本模块都失败

    try:
        return msvcrt.open_osfhandle(int(handle), os.O_RDONLY | os.O_BINARY)
    except OSError as exc:
        raise JobError("spawn", f"open_osfhandle 失败：{exc}") from exc


def spawn_suspended(
    argv: tuple[str, ...],
    *,
    cwd: str,
    env_block: str,
) -> SuspendedProcess:
    """J4：`CREATE_SUSPENDED|CREATE_UNICODE_ENVIRONMENT|EXTENDED_STARTUPINFO_PRESENT`。

    `argv[0]` 必须是可信绝对路径（由配方解析给出，绝不查 PATH）。返回的进程**尚未
    运行**，调用方必须先 `assign` 进 Job 再 `resume`（§2.3.3 提交临界区）。

    继承面只有三个句柄（stdout 写端、stderr 写端、`NUL`），由
    `PROC_THREAD_ATTRIBUTE_HANDLE_LIST` 精确列出；读端与进程/线程句柄非可继承。
    """
    if not argv:
        raise JobError("spawn", "argv 为空")
    if not cwd:
        raise JobError("spawn", "cwd 为空")
    if any("\x00" in token for token in argv):
        raise JobError("spawn", "argv 含 NUL")

    api = _api()
    stdout_read = stdout_write = None
    stderr_read = stderr_write = None
    null_input = None
    attribute_buffer = None
    process_info = _PROCESS_INFORMATION()
    process: SuspendedProcess | None = None
    try:
        stdout_read, stdout_write = _create_pipe()
        stderr_read, stderr_write = _create_pipe()
        null_input = _open_null_input()

        # 第一次调用按设计失败并回填所需字节数（ERROR_INSUFFICIENT_BUFFER），不是错误。
        size = ctypes.c_size_t(0)
        api.InitializeProcThreadAttributeList(None, 1, 0, ctypes.byref(size))
        if not size.value:
            raise JobError("spawn", "InitializeProcThreadAttributeList 没有回填缓冲区大小")
        attribute_buffer = ctypes.create_string_buffer(size.value)
        if not api.InitializeProcThreadAttributeList(attribute_buffer, 1, 0, ctypes.byref(size)):
            raise JobError("spawn", f"InitializeProcThreadAttributeList 失败（GetLastError={ctypes.get_last_error()}）")
        # 恰好三个可继承句柄：stdout 写端、stderr 写端、stdin 的 NUL（§2.4.2）。
        inherited = (wintypes.HANDLE * 3)(stdout_write, stderr_write, null_input)
        if not api.UpdateProcThreadAttribute(
            attribute_buffer, 0, PROC_THREAD_ATTRIBUTE_HANDLE_LIST,
            ctypes.cast(inherited, ctypes.c_void_p), ctypes.sizeof(inherited), None, None,
        ):
            raise JobError("spawn", f"UpdateProcThreadAttribute 失败（GetLastError={ctypes.get_last_error()}）")

        startup = _STARTUPINFOEXW()
        startup.StartupInfo.cb = ctypes.sizeof(_STARTUPINFOEXW)
        startup.StartupInfo.dwFlags = STARTF_USESTDHANDLES
        startup.StartupInfo.hStdInput = null_input
        startup.StartupInfo.hStdOutput = stdout_write
        startup.StartupInfo.hStdError = stderr_write
        startup.lpAttributeList = ctypes.cast(attribute_buffer, ctypes.c_void_p)

        command_line = ctypes.create_unicode_buffer(subprocess.list2cmdline(list(argv)))
        environment = ctypes.create_unicode_buffer(env_block)
        flags = (CREATE_SUSPENDED | CREATE_UNICODE_ENVIRONMENT
                 | EXTENDED_STARTUPINFO_PRESENT | CREATE_NO_WINDOW)
        created = api.CreateProcessW(
            argv[0],
            command_line,
            None,
            None,
            True,  # bInheritHandles：只有 HANDLE_LIST 里的三个句柄真的被继承
            flags,
            ctypes.cast(environment, ctypes.c_void_p),
            cwd,
            ctypes.byref(startup),
            ctypes.byref(process_info),
        )
        if not created:
            raise JobError("spawn", f"CreateProcessW 失败（GetLastError={ctypes.get_last_error()}）")

        process_handle = _handle_value(process_info.hProcess)
        thread_handle = _handle_value(process_info.hThread)
        if not process_handle or not thread_handle:
            raise JobError("spawn", "CreateProcessW 成功但没有返回句柄")
        # 进程/线程句柄不继承到后续子进程（§2.4.2）。真正的执行机制是上面那个
        # `PROC_THREAD_ATTRIBUTE_HANDLE_LIST`（本进程的每次 spawn 都显式限制继承面），
        # 这两行是纵深防御：即便这里失败，本 spawner 也不会把它们漏给任何子进程。
        api.SetHandleInformation(ctypes.c_void_p(process_handle), HANDLE_FLAG_INHERIT, 0)
        api.SetHandleInformation(ctypes.c_void_p(thread_handle), HANDLE_FLAG_INHERIT, 0)
        # **所有权从这一刻起确立**（§2.4.3 的失败关闭）：进程已经存在了，此后任何异常
        # 路径都必须先证明它退出（J4b），而不只是把手里的句柄关掉——关句柄不终止进程。
        process = SuspendedProcess(
            pid=int(process_info.dwProcessId),
            process_handle=process_handle,
            thread_handle=thread_handle,
            stdout_fd=-1,
            stderr_fd=-1,
        )
        # fd 接管：`open_osfhandle` 成功后句柄归 CRT，本函数不再持有原始句柄值
        # （否则同一句柄被「fd 关闭」和「CloseHandle」双重释放）。接管失败时已经转交
        # 出去的那个 fd 由 `process.close()` 走 `os.close` 收回。
        process.stdout_fd = _read_fd(stdout_read)
        stdout_read = None
        process.stderr_fd = _read_fd(stderr_read)
        stderr_read = None
        return process
    except BaseException as exc:
        # CreateProcessW 已成功 → 必须先终止并证明退出；这一步失败时 code 是清理类的
        # 码（§2.7.4 的 cleanup_failed 行），原原因进 `original_code`。
        cleanup_error: JobError | None = None
        if process is not None:
            try:
                process.terminate_checked()  # J4b
            except JobError as failed:
                cleanup_error = failed
            try:
                process.close()
            except JobError as failed:
                cleanup_error = cleanup_error or failed
        else:
            # 还没建出进程（或建出来了但拿不到句柄）：这里只关本函数独有的句柄。
            for handle in (process_info.hProcess, process_info.hThread):
                value = _handle_value(handle)
                if value:
                    _syscall("CloseHandle", ctypes.c_void_p(value))
        # 未转交给 CRT 的读端由这里关；已转交的（置 None）不再碰。
        for handle in (stdout_read, stderr_read):
            if handle:
                _syscall("CloseHandle", ctypes.c_void_p(handle))
        if cleanup_error is not None:
            raise JobError(
                cleanup_error.code,
                f"{cleanup_error.detail}；原失败：{type(exc).__name__}: {exc}",
                original_code="spawn" if not isinstance(exc, JobError) else exc.code,
            ) from exc
        raise
    finally:
        # 父进程手里的写端与 NUL：CreateProcessW 返回后立刻关（成功失败都关，
        # §2.4.2），否则父进程自己持着的写端会让读线程等不到 EOF。
        for handle in (stdout_write, stderr_write, null_input):
            if handle:
                _syscall("CloseHandle", ctypes.c_void_p(handle))
        if attribute_buffer is not None:
            _syscall("DeleteProcThreadAttributeList", attribute_buffer)
