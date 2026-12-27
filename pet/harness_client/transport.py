# -*- coding: utf-8 -*-
"""传输层：Windows named pipe（生产）与 stdio（开发/测试）（Qt-free）。

两个形态共用同一份 NDJSON 协议与同一份 `HarnessClient`；差别只在"谁拥有这个
进程"。命名管道名由 (profileId, 规范化的 store 根) 派生（`sha256(profileId + "\n"
+ canonical_root)` 前 16 hex），与 `crates/pet-rpc/src/transport.rs::pipe_name_for`
逐字节同构——用别的方式拼名字就连不到自己刚起的服务，只能靠"试试看"，那是猜不是接口。

这里**不**启动任何 provider：`serve` 只接受 `--script` 或 `--provider` 声明的模型
（参数由调用方给，凭据只走环境变量）。真实模型调用属于 Harness 侧，Python 侧不另跑一份。
"""
from __future__ import annotations

import errno
import hashlib
import os
import re
import subprocess
import threading
import time
from collections import deque
from contextlib import contextmanager, suppress
from functools import partial
from pathlib import Path
from typing import Any, Callable, Sequence

from .. import platform_facts
from .argv import serve_argv
from .errors import HarnessConnectError, HarnessTimeout, HarnessTransportClosed
from .protocol import read_available
from .stdio_reap import close_stdio_stream, reap_stdio_child

PIPE_PREFIX = r"\\.\pipe\pet-harness-"
_ERROR_PIPE_BUSY = 231
_NONBLOCK_WOULD_BLOCK_ERRNOS = frozenset({
    errno.EAGAIN, errno.EWOULDBLOCK, errno.EBUSY, errno.ENOSPC,
})
_PIPE_NOWAIT = 0x00000001


def _set_fd_blocking(fd: int, blocking: bool) -> None:
    """与 CPython 3.12+ `os.set_blocking` 同口径；Windows 3.11 用管道句柄状态接口回退。"""
    setter = getattr(os, "set_blocking", None)
    if setter is not None:
        setter(fd, blocking)
        return
    if not platform_facts.is_windows():
        raise OSError("os.set_blocking is unavailable on this platform")
    import ctypes
    import msvcrt
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GetNamedPipeHandleStateW.argtypes = [
        wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p,
        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD,
    ]
    kernel32.GetNamedPipeHandleStateW.restype = wintypes.BOOL
    kernel32.SetNamedPipeHandleState.argtypes = [
        wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p, ctypes.c_void_p,
    ]
    kernel32.SetNamedPipeHandleState.restype = wintypes.BOOL
    handle = wintypes.HANDLE(msvcrt.get_osfhandle(fd))
    mode = wintypes.DWORD()
    if not kernel32.GetNamedPipeHandleStateW(handle, ctypes.byref(mode), None, None, None, None, 0):
        err = ctypes.get_last_error()
        raise OSError(err, os.strerror(err))
    if blocking:
        mode.value &= ~_PIPE_NOWAIT
    else:
        mode.value |= _PIPE_NOWAIT
    if not kernel32.SetNamedPipeHandleState(handle, ctypes.byref(mode), None, None):
        err = ctypes.get_last_error()
        raise OSError(err, os.strerror(err))


def canonical_store_root(store_root) -> str:
    """store 根的规范拼写（与 Rust `pet_rpc::transport::normalized_store_root` 同口径）。

    规则：存在则 `os.path.realpath`，不存在则 `os.path.abspath`（绝对化 + 词法
    normpath，不解析符号链接）；随后 `\\`→`/`、去掉 Windows extended 前缀
    (`//?/`，覆盖 `\\\\?\\`) → `.lower()`。同一个目录的两种写法必须得到同一个值；
    不存在的相对 root 也按当前目录绝对化，避免依赖调用时的 cwd 相对拼写差异。
    """
    raw = os.fspath(store_root)
    try:
        exists = os.path.exists(raw)
    except (OSError, ValueError):
        exists = False
    text = os.path.realpath(raw) if exists else os.path.abspath(raw)
    text = str(text).replace("\\", "/")
    if text.startswith("//?/"):
        text = text[4:]
    return text.lower()


def pipe_name_for(profile_id: str, store_root=None) -> str:
    """`\\\\.\\pipe\\pet-harness-<16 hex of sha256(profileId + "\\n" + canonical_root)>`。

    生产调用**必须**传 `store_root`（与 `--root` 同一个根）：并行隔离实例共用同一
    profile 时，端点名必须由 (profile, root) 共同决定。`store_root=None` 保留旧的
    `sha256(profileId)` 口径，仅供诊断/兼容测试。

    本版 Python/Rust **同步升级，不提供旧 pipe 名的 legacy alias**：旧客户端连新服务
    会得到"端点不存在"的明确失败，而不是不同 root 抢占同一个旧端点名。
    """
    if not profile_id:
        raise ValueError("profile_id must not be empty")
    material = profile_id
    if store_root is not None:
        material = f"{profile_id}\n{canonical_store_root(store_root)}"
    digest = hashlib.sha256(material.encode("utf-8")).hexdigest()
    return f"{PIPE_PREFIX}{digest[:16]}"


def endpoint_id_for(profile_id: str) -> str:
    digest = hashlib.sha256(profile_id.encode("utf-8")).hexdigest()
    return f"endpoint:{digest[:16]}"


_STDERR_SECRET_RE = re.compile(
    r"(?i)(sk-[A-Za-z0-9_-]+|bearer\s+\S+|"
    r"(?:api[_-]?key|token|password|secret)\s*[\"']?\s*[=:]\s*[\"']?[^\s,}\]]+|"
    r"://[^/\s:@]+:[^/\s@]+@|AKIA[0-9A-Z]{16})"
)


def redact_stderr_text(text: str) -> str:
    return _STDERR_SECRET_RE.sub("[redacted]", str(text))


def format_backend_exit_summary(
    *,
    returncode: int | None,
    pid: int | None,
    stderr_tail: str,
    stderr_log: Path | None = None,
    max_tail_chars: int = 600,
) -> str:
    """Bounded, single-paragraph summary with exit facts before the tail.

    Head facts stay first so callers that cap message length still keep the exit
    code and the path of the persisted stderr log.
    """
    tail = str(stderr_tail or "").strip()
    if len(tail) > max_tail_chars:
        tail = tail[-max_tail_chars:]
        if "\n" in tail:
            tail = tail.split("\n", 1)[1]
    if returncode is not None:
        head = f"returncode={returncode} pid={pid}"
    else:
        head = f"pid={pid} process_alive=true (pipe closed while process still running)"
    if stderr_log is not None:
        head += f" stderr_log={stderr_log}"
    return f"{head} stderr_tail={tail}" if tail else head


def _schedule_deadline_miss(message: str, written: int) -> HarnessTimeout:
    """限时写在**发起之前**就没时间了，并报出这一帧有多少字节真的交给了内核。

    `written == 0` 表示流还停在帧边界上（这一帧一字节都没出去），调用方可以只结算
    这一条回包；大于零表示前面几段帧已经写出去了，那条流不许再写下一帧。

    只在**确知**字节数时用它。`WriteFile` 已经交给内核之后才超时的那种，字节数不可知
    （取消也不证明完成了多少），那种 `HarnessTimeout` **不带** `written`——调用方据此
    按"可能写了半帧"保守收口，而不是声称 0。
    """
    error = HarnessTimeout(message)
    error.written = written
    return error


class Transport:
    """一个已建立的双向字节流。"""

    kind = "abstract"

    @property
    def started(self) -> bool:
        """是否已经建立连接（重复 start 不许再开一个句柄）。"""
        return False

    def read_available(self, size: int) -> bytes:
        raise NotImplementedError

    def write(self, data: bytes) -> None:
        raise NotImplementedError

    def write_schedule(self, data: bytes, deadline: float, stop: threading.Event) -> None:
        """限时写一帧回包（回执/GUI 线程之外的短命线程用）。

        截止是**同一个**单调时刻。写不完时怎么报，按"这一帧有没有交出去"分两种：

        - **发起之前**就过期：`HarnessTimeout.written` 如实报出前面几段写出的字节数
          （零 = 流仍在帧边界，调用方只结算这一条）；
        - **已经发起**之后才失败：字节数不可知（取消/超时都不证明完成了多少），
          这条 `HarnessTimeout` **不带** `written`，调用方按"可能半帧"收口。
        """
        raise HarnessTransportClosed("transport has no bounded schedule writer")

    def abort_schedule_io(self) -> None:
        """Interrupt I/O without waiting for transport teardown."""

    def close(self) -> None:
        raise NotImplementedError

    @property
    def pid(self) -> int | None:
        return None

    @property
    def diagnostics(self) -> str:
        return ""

    def close_reason(self) -> str:
        """连接结束的**原因**（对端自己说出来的那句话；没有就空串）。

        存在的理由：断线时最有用的事实往往只有子进程的 stderr 上有（例如
        ``pet-harness: lease held by instance:...``）。调用方拿它拼异常文本，
        于是"为什么断了"能跟着 `HarnessTransportClosed` 一起到用户眼前。
        """
        return ""



class StdioTransport(Transport):
    """把 `pet-harness serve --stdio` 当成子进程养着。

    一个连接 = 一个进程 = 一份 store：`serve` 按 store 根持有单写者 lease，所以同一根
    上起第二个只会被拒（stderr: ``lease held by instance:...``）。进程内多个消费者要
    共用同一个服务，走 `HarnessSupervisor` 的共享租约（它负责"只起一个"），不要各自
    `open_stdio`。
    """

    kind = "stdio"

    def __init__(
        self,
        binary: str | Path,
        root: str | Path,
        *,
        profile_id: str | None = None,
        script: str | Path | None = None,
        approval: str = "ask",
        workspace: str | Path | None = None,
        extra_args: Sequence[str] = (),
        env: dict[str, str] | None = None,
        cwd: str | Path | None = None,
        startup_timeout: float = 20.0,
    ):
        self.binary = Path(binary)
        self.root = Path(root)
        self.profile_id = profile_id
        self.script = Path(script) if script is not None else None
        self.approval = approval
        self.workspace = Path(workspace) if workspace is not None else None
        self.extra_args = list(extra_args)
        self.env = dict(env) if env is not None else None
        self.cwd = str(cwd) if cwd is not None else None
        self.startup_timeout = float(startup_timeout)
        self._proc: subprocess.Popen | None = None
        self._stderr: deque[str] = deque(maxlen=200)
        self._stderr_thread: threading.Thread | None = None
        self._starting = False
        self._closed = False
        self._io_lock = threading.Lock()
        self._stream_users: dict[str, int] = {}

    @contextmanager
    def _use_stream(self, name: str):
        with self._io_lock:
            proc = self._proc
            stream = getattr(proc, name, None)
            if self._closed or stream is None:
                raise HarnessTransportClosed("stdio transport is not running")
            users = self._stream_users.get(name, 0)
            if name == "stdin" and users:
                raise HarnessTransportClosed("stdio transport already has a writer")
            self._stream_users[name] = users + 1
        try:
            yield proc, stream
        finally:
            with self._io_lock:
                self._stream_users[name] -= 1
                if self._closed:
                    self._close_idle_stream_locked(name)

    def _close_idle_stream_locked(self, name: str) -> None:
        if not self._stream_users.get(name):
            close_stdio_stream(self._proc, name)

    def _close_idle_stream(self, name: str) -> None:
        with self._io_lock:
            self._close_idle_stream_locked(name)

    def argv(self) -> list[str]:
        """这条连接要执行的命令（`serve --stdio ...`）。

        装配只有一处（`.argv.serve_argv`）：管道形态走同一个函数、只多一个 profile。
        这里不再自己拼一遍，否则"两条路的 flag 是不是一样的"又得靠人眼比。
        """
        return serve_argv(
            self.binary,
            self.root,
            profile=self.profile_id,
            workspace=self.workspace,
            script=self.script,
            approval=self.approval,
            extra=self.extra_args,
            stdio=True,
        )

    @property
    def started(self) -> bool:
        with self._io_lock:
            return self._proc is not None and not self._closed

    def start(self) -> "StdioTransport":
        with self._io_lock:
            if self._closed:
                raise HarnessTransportClosed("stdio transport is closed")
            if self._starting:
                raise HarnessConnectError("stdio transport startup is already in progress")
            if self._proc is not None:
                return self
            self._starting = True
        proc = None
        published = False
        try:
            proc = self._spawn()
            stderr = threading.Thread(
                target=self._drain_stderr, name="pet-harness-stderr", daemon=True
            )
            with self._io_lock:
                if self._closed:
                    raise HarnessTransportClosed("stdio transport is closed")
                stderr.start()
                self._stderr_thread = stderr
                self._proc = proc
                published = True
            if proc.poll() is not None:
                detail = self.close_reason()
                raise HarnessConnectError(
                    "pet-harness exited during startup" + (f": {detail}" if detail else "")
                )
            return self
        except BaseException:
            if published:
                self.close()
            elif proc is not None:
                reap_stdio_child(
                    proc, close_stream=partial(close_stdio_stream, proc), terminate_first=True,
                )
            raise
        finally:
            with self._io_lock:
                self._starting = False

    def _spawn(self) -> subprocess.Popen:
        env = dict(self.env if self.env is not None else os.environ)
        env.setdefault("PYTHONDONTWRITEBYTECODE", "1")
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            return subprocess.Popen(
                self.argv(),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=env,
                cwd=self.cwd,
                bufsize=0,
            )
        except OSError as error:
            raise HarnessConnectError(
                f"cannot start {self.binary}: {error}"
            ) from error

    def _drain_stderr(self) -> None:
        try:
            with self._use_stream("stderr") as (_, stream):
                for raw in iter(stream.readline, b""):
                    line = redact_stderr_text(raw.decode("utf-8", "replace").rstrip())
                    self._stderr.append(line)
        except (HarnessTransportClosed, OSError):
            return

    @property
    def pid(self) -> int | None:
        return self._proc.pid if self._proc is not None else None

    @property
    def diagnostics(self) -> str:
        return "\n".join(self._stderr)

    #: stderr 由独立线程读：判定"子进程为什么结束"时给它一个**有界**宽限。没有这一格，
    #: 最先看到的那一行常常还没落进 deque，异常文本就只剩"连接关了"，真正的原因
    #: （store 的 lease 被别的实例占着）留在没人读的 stderr 里。
    _DIAGNOSTICS_GRACE_S = 2.0

    def close_reason(self) -> str:
        if self._closed:
            # 我们自己关的：原因就是我们关的，不为了"等一句话"拖慢每一次收尾。
            return "\n".join(self._stderr).strip()
        deadline = time.monotonic() + self._DIAGNOSTICS_GRACE_S
        # 子进程已退出时 stderr 里常先有一行启动/元数据 warning：看到第一行就返回会丢掉
        # 排在后面的真实退出原因（如 lease held by）。在预算内等 stderr 读取线程读到 EOF。
        thread = self._stderr_thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=max(0.0, deadline - time.monotonic()))
        while self._proc is not None and not self._stderr and time.monotonic() < deadline:
            time.sleep(0.01)
        return "\n".join(self._stderr).strip()

    def read_available(self, size: int) -> bytes:
        try:
            with self._use_stream("stdout") as (proc, stream):
                chunk = read_available(stream, size)
        except (OSError, ValueError) as error:
            raise HarnessTransportClosed(f"stdio read failed: {error}") from error
        if not chunk and proc.poll() is not None:
            detail = self.close_reason()
            raise HarnessTransportClosed(
                f"pet-harness exited with code {proc.returncode}"
                + (f": {detail}" if detail else "")
            )
        return chunk

    def write(self, data: bytes) -> None:
        try:
            with self._use_stream("stdin") as (_, stream):
                stream.write(data)
                stream.flush()
        except (OSError, ValueError) as error:
            raise HarnessTransportClosed(f"stdio write failed: {error}") from error

    def write_schedule(self, data: bytes, deadline: float, stop: threading.Event) -> None:
        try:
            with self._use_stream("stdin") as (_, stream):
                self._write_schedule_fd(stream.fileno(), data, deadline, stop)
        except (OSError, ValueError) as error:
            raise HarnessTransportClosed(f"stdio schedule write failed: {error}") from error

    def _write_schedule_fd(self, fd: int, data: bytes, deadline: float, stop: threading.Event) -> None:
        _set_fd_blocking(fd, False)
        try:
            remaining = memoryview(data)
            while remaining:
                delay = deadline - time.monotonic()
                if stop.is_set() or self._closed:
                    raise HarnessTransportClosed("schedule write cancelled")
                if delay <= 0:
                    raise _schedule_deadline_miss(
                        "stdio schedule write timed out", len(data) - len(remaining))
                try:
                    written = os.write(fd, remaining[:4096])
                except BlockingIOError:
                    written = 0
                except OSError as write_error:
                    # 部分 Windows CRT/管道驱动把非阻塞管道暂满报成 EBUSY/ENOSPC 而非 EAGAIN。
                    if getattr(write_error, "errno", None) not in _NONBLOCK_WOULD_BLOCK_ERRNOS:
                        raise
                    written = 0
                if written:
                    remaining = remaining[written:]
                else:
                    stop.wait(min(delay, 0.01))
        finally:
            # 收尾时 fd 可能已经随连接一起没了。这一步失败**不许顶掉**正在传播的异常：
            # `HarnessTimeout.written` 是"这条回包到底写了多少字节"的唯一证据，被
            # `OSError` 顶掉就只剩连接级失败（0 字节的语义在收尾窗口里失效）。
            # 恢复阻塞态失败也不可补救：下一次写会自己报错。
            with suppress(OSError):
                if not self._closed:
                    _set_fd_blocking(fd, True)

    def abort_schedule_io(self) -> None:
        proc = self._proc
        if proc is not None and proc.poll() is None:
            proc.terminate()

    def close(self) -> None:
        with self._io_lock:
            if self._closed:
                return
            self._closed = True
            proc, stderr = self._proc, self._stderr_thread
            writing = bool(self._stream_users.get("stdin"))
        if proc is not None:
            reap_stdio_child(
                proc, close_stream=self._close_idle_stream, terminate_first=writing,
                stderr_thread=stderr,
            )

    @property
    def returncode(self) -> int | None:
        return self._proc.poll() if self._proc is not None else None


if platform_facts.is_windows():  # pragma: no cover - 平台分支
    import ctypes
    from ctypes import wintypes

    _GENERIC_READ = 0x80000000
    _GENERIC_WRITE = 0x40000000
    _OPEN_EXISTING = 3
    _FILE_FLAG_OVERLAPPED = 0x40000000
    _INVALID_HANDLE_VALUE = wintypes.HANDLE(-1).value

    _ERROR_IO_INCOMPLETE = 996
    _ERROR_IO_PENDING = 997
    _STATUS_PENDING = 0x103
    _ERROR_BROKEN_PIPE = 109
    _ERROR_PIPE_NOT_CONNECTED = 233
    _ERROR_OPERATION_ABORTED = 995
    _ERROR_INVALID_HANDLE = 6
    _EOF_ERRORS = frozenset(
        {_ERROR_BROKEN_PIPE, _ERROR_PIPE_NOT_CONNECTED, _ERROR_OPERATION_ABORTED, _ERROR_INVALID_HANDLE}
    )
    _INFINITE = 0xFFFFFFFF
    _WAIT_OBJECT_0 = 0
    _WAIT_TIMEOUT = 258

    class _OVERLAPPED(ctypes.Structure):
        _fields_ = [
            ("Internal", ctypes.c_size_t),
            ("InternalHigh", ctypes.c_size_t),
            ("Offset", wintypes.DWORD),
            ("OffsetHigh", wintypes.DWORD),
            ("hEvent", wintypes.HANDLE),
        ]

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _CreateFileW = _kernel32.CreateFileW
    #: `ERROR_PIPE_BUSY(231)` 的有界等待：所有实例都被别的客户端占着时，让内核替我们
    #: 排队，而不是空转 CreateFile。返回值是 BOOL（False 表示等到超时）。
    _WaitNamedPipeW = _kernel32.WaitNamedPipeW
    _CreateFileW.argtypes = (
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    )
    _CreateFileW.restype = wintypes.HANDLE
    _ReadFile = _kernel32.ReadFile
    _ReadFile.argtypes = (
        wintypes.HANDLE,
        wintypes.LPVOID,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.POINTER(_OVERLAPPED),
    )
    _ReadFile.restype = wintypes.BOOL
    _write_submission = threading.local()
    _overlapped_pointer = ctypes.POINTER(_OVERLAPPED)

    class _WriteOverlappedArgument:
        @staticmethod
        def from_param(argument):
            pointer = _overlapped_pointer.from_param(argument)
            mark = getattr(_write_submission, "mark", None)
            if mark is not None:
                mark()
            return pointer

    _WriteFile = _kernel32.WriteFile
    _WriteFile.argtypes = (
        wintypes.HANDLE,
        wintypes.LPCVOID,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        _WriteOverlappedArgument,
    )
    _WriteFile.restype = wintypes.BOOL
    _CloseHandle = _kernel32.CloseHandle
    _CloseHandle.argtypes = (wintypes.HANDLE,)
    _CloseHandle.restype = wintypes.BOOL
    _CancelIoEx = _kernel32.CancelIoEx
    _CancelIoEx.argtypes = (wintypes.HANDLE, ctypes.POINTER(_OVERLAPPED))
    _CancelIoEx.restype = wintypes.BOOL
    _CreateEventW = _kernel32.CreateEventW
    _CreateEventW.argtypes = (wintypes.LPVOID, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR)
    _CreateEventW.restype = wintypes.HANDLE
    _WaitForSingleObject = _kernel32.WaitForSingleObject
    _WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    _WaitForSingleObject.restype = wintypes.DWORD
    _ResetEvent = _kernel32.ResetEvent
    _ResetEvent.argtypes = (wintypes.HANDLE,)
    _ResetEvent.restype = wintypes.BOOL
    _GetOverlappedResult = _kernel32.GetOverlappedResult
    _GetOverlappedResult.argtypes = (
        wintypes.HANDLE,
        ctypes.POINTER(_OVERLAPPED),
        ctypes.POINTER(wintypes.DWORD),
        wintypes.BOOL,
    )
    _GetOverlappedResult.restype = wintypes.BOOL
    _WaitNamedPipeW = _kernel32.WaitNamedPipeW
    _WaitNamedPipeW.argtypes = (wintypes.LPCWSTR, wintypes.DWORD)
    _WaitNamedPipeW.restype = wintypes.BOOL
else:  # pragma: no cover - 平台分支
    ctypes = None  # type: ignore[assignment]


class NamedPipeTransport(Transport):
    """连接一个已存在的 `pet-harness serve`（每 profile 一个端点）。

    连不上就是连不上：`HarnessConnectError` 带端点名与最后一次系统错误，
    不在这里"顺手起一个服务"——启动是 supervisor 的职责。

    为什么不用 `open(path, "r+b")`：Windows 上**同步**句柄一次只允许一个 I/O 在飞，
    读线程阻塞在 ReadFile 时，写线程的 WriteFile 只能排队；服务端在 `helloTimeoutMs`
    之后报 `framing_timeout`，客户端只看到"连接被关掉"，看起来像握手被拒。所以这里用
    `FILE_FLAG_OVERLAPPED` + 每向一个事件：管道上读写本来就该并行（ipc/1 的控制面与
    数据面同时活着）。
    """

    kind = "named-pipe"

    #: `ERROR_FILE_NOT_FOUND`：这个 profile 现在没有任何端点在监听。
    _ERROR_FILE_NOT_FOUND = 2
    #: `ERROR_PIPE_BUSY`：端点存在，但**所有管道实例都被别的客户端占着**。这不是
    #: "服务不在"，而是"排队等一下"——GUI 与 headless 同时连同一个 profile 时必然遇到。
    _BUSY_BACKOFF_START = 0.01
    _BUSY_BACKOFF_MAX = 0.25

    def __init__(
        self,
        profile_id: str,
        *,
        store_root=None,
        connect_timeout: float = 10.0,
        poll_interval: float = 0.05,
        wait_for_server: bool = False,
        busy_timeout: float | None = None,
        close_reason_provider: Callable[[], str] | None = None,
    ):
        self.profile_id = profile_id
        self.store_root = store_root
        self.pipe_name = pipe_name_for(profile_id, store_root)
        self.connect_timeout = float(connect_timeout)
        self.poll_interval = float(poll_interval)
        #: `ERROR_PIPE_BUSY` 的**有界**等待窗口（默认与 connect_timeout 同宽，但至少 1s）：
        #: 超过就如实失败，绝不无限重试、也绝不"抢"别人的连接。
        self.busy_timeout = float(connect_timeout if busy_timeout is None else busy_timeout)
        self.busy_wait = max(1.0, self.busy_timeout)
        #: 真实发生过的 busy 重试次数（诊断/测试用）。
        self.busy_retries = 0
        # 探测（attach 前先看看服务在不在）要**立刻**失败：没有端点就是没有，
        # 在这里空等 connect_timeout 只会让"起服务"多花一整个超时。
        # 刚起完服务的那次连接才需要等端点被创建出来。
        self.wait_for_server = bool(wait_for_server)
        #: 探测时"端点暂时不存在"的**宽限**：服务端重排管道实例的那几毫秒里
        #: `CreateFileW` 会回 `ERROR_FILE_NOT_FOUND`，这不是"没有服务"。宽限 50ms
        #: 盖住这个窗口，又不会让"真的没有服务"多等一整轮超时。
        self.not_found_grace = 0.05 if not self.wait_for_server else 0.0
        self._handle: int | None = None
        self._read_event: int | None = None
        self._write_event: int | None = None
        self._file: Any = None
        self._closed = False
        self._io_lock = threading.Lock()
        self._io_users: set[str] = set()
        self._schedule_write = None
        self.last_error: OSError | None = None
        self._close_reason_provider = close_reason_provider

    @property
    def started(self) -> bool:
        return self._handle is not None or self._file is not None

    @property
    def sealed(self) -> bool:
        return self._closed

    def start(self) -> "NamedPipeTransport":
        if self.started:
            return self
        started = time.monotonic()
        deadline = started + self.connect_timeout
        busy_deadline = started + self.busy_wait
        backoff = self._BUSY_BACKOFF_START
        while True:
            try:
                if platform_facts.is_windows():
                    with self._io_lock:
                        if self._closed:
                            raise HarnessTransportClosed("named pipe is closed")
                        if not self.started:
                            self._open_windows_pipe()
                else:  # pragma: no cover - 本切片只有 Windows 管道
                    self._file = open(self.pipe_name, "r+b", buffering=0)
                return self
            except OSError as error:
                self.last_error = error
                reason = getattr(error, "errno", None)
                if reason == _ERROR_PIPE_BUSY:
                    # 端点存在、实例都在忙：**有界**退避 + `WaitNamedPipeW` 让内核排队。
                    # 退避上限 250ms，总窗口由 `busy_wait` 决定；期间不做任何"踢掉别人"
                    # 的动作（多客户端并存的前提就是谁也不挤掉谁）。
                    self.busy_retries += 1
                    remaining = min(backoff, max(0.0, busy_deadline - time.monotonic()))
                    if platform_facts.is_windows():
                        try:
                            _WaitNamedPipeW(self.pipe_name, int(max(remaining, 0.0) * 1000) or 1)
                        except Exception:  # noqa: BLE001 - 等到 false 也不是错误，下一轮再试
                            pass
                    if time.monotonic() >= busy_deadline or time.monotonic() >= deadline:
                        break
                    time.sleep(remaining)
                    backoff = min(backoff * 2, self._BUSY_BACKOFF_MAX)
                    continue
            if (not self.wait_for_server
                    and getattr(self.last_error, "errno", None) == self._ERROR_FILE_NOT_FOUND
                    and time.monotonic() - started >= self.not_found_grace):
                break
            if time.monotonic() >= deadline:
                break
            time.sleep(self.poll_interval)
        detail = self.last_error
        raise HarnessConnectError(
            f"cannot connect to {self.pipe_name}" + (f": {detail}" if detail is not None else "")
        ) from detail

    def _open_handle(self) -> int:
        handle = _CreateFileW(
            self.pipe_name,
            _GENERIC_READ | _GENERIC_WRITE,
            0,
            None,
            _OPEN_EXISTING,
            _FILE_FLAG_OVERLAPPED,
            None,
        )
        if handle == _INVALID_HANDLE_VALUE:
            error = ctypes.get_last_error()
            # 报错原样交给上层循环：`ERROR_PIPE_BUSY` 由 `start()` 统一做有界退避
            # （这里再等一次只会把两套重试叠在一起）。
            raise OSError(error, f"CreateFileW({self.pipe_name}) failed")
        return handle

    def _open_windows_pipe(self) -> None:
        handle = self._open_handle()
        events = []
        try:
            for direction in ("read", "write"):
                event = _CreateEventW(None, True, False, None)
                if not event:
                    raise OSError(ctypes.get_last_error(), f"CreateEventW({direction}) failed")
                events.append(event)
        except BaseException:
            for event in events:
                _CloseHandle(event)
            _CloseHandle(handle)
            raise
        self._read_event, self._write_event = events
        self._handle = handle

    @contextmanager
    def _use_direction(self, direction: str):
        with self._io_lock:
            if self._closed or not self.started:
                raise HarnessTransportClosed("named pipe is not connected")
            if direction in self._io_users:
                raise HarnessTransportClosed(f"named pipe already has a {direction} operation")
            self._io_users.add(direction)
        try:
            yield
        finally:
            with self._io_lock:
                self._io_users.remove(direction)
                if self._schedule_write is not None and direction == "read":
                    self._schedule_write.reader_released()
                if self._closed and not self._io_users:
                    self._release_handles()

    def _completion_result(self, overlapped, *, block: bool) -> tuple[bool, int, int]:
        transferred = wintypes.DWORD(0)
        ok = _GetOverlappedResult(
            self._handle, ctypes.byref(overlapped), ctypes.byref(transferred), block,
        )
        return bool(ok), int(transferred.value), (0 if ok else ctypes.get_last_error())

    def _drain_pending(self, overlapped) -> None:
        # The issuing thread still owns the buffer and direction lease here. A failed
        # cancellation can require waiting for the peer. Internal is the status used
        # by HasOverlappedIoCompleted, including when the wait API itself fails.
        try:
            if overlapped.Internal == _STATUS_PENDING:
                _CancelIoEx(self._handle, ctypes.byref(overlapped))
        finally:
            interrupted = None
            while True:
                try:
                    self._completion_result(overlapped, block=True)
                    if overlapped.Internal != _STATUS_PENDING:
                        break
                    # Avoid spinning if the API fails immediately on a pending request.
                    time.sleep(0.01)
                except BaseException as error:  # noqa: BLE001 - defer interruption until storage is safe
                    interrupted = error
                    if overlapped.Internal != _STATUS_PENDING:
                        break
            if interrupted is not None:
                raise interrupted

    def _complete(self, overlapped, deadline=None) -> tuple[bool, int, int]:
        """Return only after the kernel has finished accessing native storage."""
        timeout = _INFINITE if deadline is None else max(0, int((deadline - time.monotonic()) * 1000 + 1))
        wait = _WaitForSingleObject(overlapped.hEvent, timeout)
        if wait == _WAIT_TIMEOUT:
            # I/O **已经交给内核**了：它可能已经吃掉半帧，取消/超时都不证明完成了多少。
            # 所以这里**不带** `written`——调用方不能把这条当成"一字节没写、流还在帧边界"。
            raise HarnessTimeout("named pipe schedule write timed out")
        if wait != _WAIT_OBJECT_0:
            raise HarnessTransportClosed(f"named pipe wait failed (win32 error {ctypes.get_last_error()})")
        result = self._completion_result(overlapped, block=False)
        if overlapped.Internal == _STATUS_PENDING or result[2] in (
            _ERROR_IO_INCOMPLETE, _ERROR_IO_PENDING, _ERROR_INVALID_HANDLE,
        ):
            raise HarnessTransportClosed(f"named pipe completion query failed (win32 error {result[2]})")
        return result

    def _submit_io(self, issue, buffer, size, event, *, deadline=None, stop=None):
        # The caller holds the direction lease. Keep the native storage in this frame
        # through submission and drain, even if ctypes never delivers the return value.
        overlapped = self._prepare_io(event)
        transferred = wintypes.DWORD(0)
        needs_result = False
        try:
            with self._io_lock:
                if self._closed or (stop is not None and stop.is_set()):
                    return None
                if deadline is not None and time.monotonic() >= deadline:
                    # 这一段还没发起：这一帧确知一字节都没写出去，可以如实报 0。
                    raise _schedule_deadline_miss("named pipe schedule write timed out", 0)
                ok = issue(self._handle, buffer, size, ctypes.byref(transferred), ctypes.byref(overlapped))
                error = 0 if ok else ctypes.get_last_error()
            if error == _ERROR_IO_PENDING:
                needs_result = True
                result = self._complete(overlapped, deadline)
                needs_result = False
                return result
            return ok, transferred.value, error
        finally:
            if needs_result or overlapped.Internal == _STATUS_PENDING:
                self._drain_pending(overlapped)

    @staticmethod
    def _prepare_io(event):
        if not _ResetEvent(event):
            raise HarnessTransportClosed(f"named pipe ResetEvent failed (win32 error {ctypes.get_last_error()})")
        return _OVERLAPPED(hEvent=event)

    def read_available(self, size: int) -> bytes:
        with self._use_direction("read"):
            return self._read(size)

    def _read(self, size):
        if not platform_facts.is_windows():  # pragma: no cover - 本切片只有 Windows 管道
            try:
                return read_available(self._file, size)
            except (OSError, ValueError) as error:
                raise HarnessTransportClosed(f"named pipe read failed: {error}") from error
        buffer = ctypes.create_string_buffer(int(size))
        result = self._submit_io(_ReadFile, buffer, int(size), self._read_event)
        if result is None:
            return b""
        ok, transferred, error = result
        if not ok:
            if error in _EOF_ERRORS:
                return b""
            raise HarnessTransportClosed(f"named pipe read failed (win32 error {error})")
        return buffer.raw[:transferred]

    def write(self, data: bytes) -> None:
        self._write_owned(data)

    def write_schedule(self, data: bytes, deadline: float, stop: threading.Event) -> None:
        if platform_facts.is_windows():
            from .pipe_schedule_retirement import write_schedule

            write_schedule(self, data, deadline, stop)
            return
        self._write_owned(data, deadline, stop)

    def _write_owned(self, data, deadline=None, stop=None):
        with self._use_direction("write"):
            self._write(data, deadline, stop)

    def _write(self, data, deadline, stop):
        payload = bytes(data)
        if not platform_facts.is_windows():  # pragma: no cover - 本切片只有 Windows 管道
            offset = 0
            try:
                while offset < len(payload):
                    written = self._file.write(payload[offset:])
                    if not written:
                        raise HarnessTransportClosed("named pipe accepted 0 bytes")
                    offset += written
            except (OSError, ValueError) as error:
                raise HarnessTransportClosed(f"named pipe write failed: {error}") from error
            return
        offset = 0
        try:
            while offset < len(payload):
                chunk = payload[offset:]
                buffer = ctypes.create_string_buffer(chunk, len(chunk))
                result = self._submit_io(
                    _WriteFile, buffer, len(chunk), self._write_event, deadline=deadline, stop=stop,
                )
                if result is None:
                    raise HarnessTransportClosed("named pipe write cancelled")
                ok, written, error = result
                if not ok:
                    raise HarnessTransportClosed(f"named pipe write failed (win32 error {error})")
                if written == 0:
                    raise HarnessTransportClosed("named pipe accepted 0 bytes")
                offset += written
        except HarnessTimeout as timeout:
            # 只有**发起之前**就过期的那条带 `written`（此时这一帧确知一字节没写，补上
            # 前面几段）。已经交给内核的那条（`_complete` 抛的）字节数不可知，这里
            # **不**贴 `written`：调用方要按"可能写了半帧"保守收口连接，不能把 0 当成帧边界。
            if getattr(timeout, "written", None) is not None:
                timeout.written = offset + timeout.written
            raise

    def _release_handles(self) -> None:
        handle, self._handle = self._handle, None
        read_event, self._read_event = self._read_event, None
        write_event, self._write_event = self._write_event, None
        file_obj, self._file = self._file, None
        if platform_facts.is_windows():
            for item in (handle, read_event, write_event):
                if item:
                    _CloseHandle(item)
        if file_obj is not None:
            try:
                file_obj.close()
            except OSError:
                pass

    def abort_schedule_io(self) -> None:
        self.close()

    def close_reason(self) -> str:
        if self._closed or self._close_reason_provider is None:
            return ""
        try:
            return str(self._close_reason_provider() or "").strip()
        except Exception:  # noqa: BLE001 - reading diagnostics must not hide the EOF
            return ""

    def close(self) -> None:
        with self._io_lock:
            if self._closed:
                return
            self._closed = True
            if self._schedule_write is not None:
                return
            if self._handle is not None:
                _CancelIoEx(self._handle, None)
            if not self._io_users:
                self._release_handles()
