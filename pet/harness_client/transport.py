# -*- coding: utf-8 -*-
"""传输层：Windows named pipe（生产）与 stdio（开发/测试）（Qt-free）。

两个形态共用同一份 NDJSON 协议与同一份 `HarnessClient`；差别只在"谁拥有这个
进程"。命名管道名由 profileId 派生（`sha256(profileId)` 前 16 hex），与
`crates/pet-rpc/src/transport.rs::pipe_name_for` 逐字节同构——用别的方式拼名字
就连不到自己刚起的服务，只能靠"试试看"，那是猜不是接口。

这里**不**启动任何 provider：`serve` 只接受 `--script` 或 `--provider` 声明的模型
（参数由调用方给，凭据只走环境变量）。真实模型调用属于 Harness 侧，Python 侧不另跑一份。
"""
from __future__ import annotations

import hashlib
import os
import subprocess
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any, Sequence

from .. import platform_facts
from .argv import serve_argv
from .errors import HarnessConnectError, HarnessTransportClosed
from .protocol import read_available

PIPE_PREFIX = r"\\.\pipe\pet-harness-"


def pipe_name_for(profile_id: str) -> str:
    """`\\\\.\\pipe\\pet-harness-<16 hex of sha256(profileId)>`。"""
    if not profile_id:
        raise ValueError("profile_id must not be empty")
    digest = hashlib.sha256(profile_id.encode("utf-8")).hexdigest()
    return f"{PIPE_PREFIX}{digest[:16]}"


def endpoint_id_for(profile_id: str) -> str:
    digest = hashlib.sha256(profile_id.encode("utf-8")).hexdigest()
    return f"endpoint:{digest[:16]}"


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
        self._closed = False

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
        return self._proc is not None

    def start(self) -> "StdioTransport":
        if self._proc is not None:
            return self
        env = dict(self.env if self.env is not None else os.environ)
        env.setdefault("PYTHONDONTWRITEBYTECODE", "1")
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            self._proc = subprocess.Popen(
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
        self._stderr_thread = threading.Thread(
            target=self._drain_stderr, name="pet-harness-stderr", daemon=True
        )
        self._stderr_thread.start()
        if self._proc.poll() is not None:
            detail = self.close_reason()
            raise HarnessConnectError(
                "pet-harness exited during startup" + (f": {detail}" if detail else "")
            )
        return self

    def _drain_stderr(self) -> None:
        proc = self._proc
        if proc is None or proc.stderr is None:
            return
        for raw in iter(proc.stderr.readline, b""):
            try:
                self._stderr.append(raw.decode("utf-8", "replace").rstrip())
            except Exception:  # noqa: BLE001 - stderr draining must never kill the reader
                continue

    @property
    def pid(self) -> int | None:
        return self._proc.pid if self._proc is not None else None

    @property
    def diagnostics(self) -> str:
        return "\n".join(self._stderr)

    #: stderr 由独立线程读：判定"子进程为什么结束"时给它一个**有界**宽限。没有这一格，
    #: 最先看到的那一行常常还没落进 deque，异常文本就只剩"连接关了"，真正的原因
    #: （store 的 lease 被别的实例占着）留在没人读的 stderr 里。
    _DIAGNOSTICS_GRACE_S = 0.5

    def close_reason(self) -> str:
        if self._closed:
            # 我们自己关的：原因就是我们关的，不为了"等一句话"拖慢每一次收尾。
            return "\n".join(self._stderr).strip()
        deadline = time.monotonic() + self._DIAGNOSTICS_GRACE_S
        while self._proc is not None and not self._stderr and time.monotonic() < deadline:
            time.sleep(0.01)
        return "\n".join(self._stderr).strip()

    def read_available(self, size: int) -> bytes:
        proc = self._proc
        if proc is None or proc.stdout is None:
            raise HarnessTransportClosed("stdio transport is not running")
        try:
            chunk = read_available(proc.stdout, size)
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
        proc = self._proc
        if proc is None or proc.stdin is None:
            raise HarnessTransportClosed("stdio transport is not running")
        try:
            proc.stdin.write(data)
            proc.stdin.flush()
        except (OSError, ValueError) as error:
            raise HarnessTransportClosed(f"stdio write failed: {error}") from error

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        proc = self._proc
        if proc is None:
            return
        try:
            if proc.stdin is not None:
                proc.stdin.close()
        except Exception:  # noqa: BLE001 - closing a dead pipe is not an error
            pass
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
        for stream in (proc.stdout, proc.stderr):
            try:
                if stream is not None:
                    stream.close()
            except Exception:  # noqa: BLE001
                pass
        if self._stderr_thread is not None:
            self._stderr_thread.join(timeout=2)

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
    _ERROR_PIPE_BUSY = 231
    _ERROR_IO_PENDING = 997
    _ERROR_BROKEN_PIPE = 109
    _ERROR_PIPE_NOT_CONNECTED = 233
    _ERROR_OPERATION_ABORTED = 995
    _ERROR_INVALID_HANDLE = 6
    _EOF_ERRORS = frozenset(
        {_ERROR_BROKEN_PIPE, _ERROR_PIPE_NOT_CONNECTED, _ERROR_OPERATION_ABORTED, _ERROR_INVALID_HANDLE}
    )
    _INFINITE = 0xFFFFFFFF
    _WAIT_OBJECT_0 = 0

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
    _WriteFile = _kernel32.WriteFile
    _WriteFile.argtypes = (
        wintypes.HANDLE,
        wintypes.LPCVOID,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.POINTER(_OVERLAPPED),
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
        connect_timeout: float = 10.0,
        poll_interval: float = 0.05,
        wait_for_server: bool = False,
        busy_timeout: float | None = None,
    ):
        self.profile_id = profile_id
        self.pipe_name = pipe_name_for(profile_id)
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
        # OVERLAPPED 结构必须比"在飞的那次 I/O"活得久：I/O 完成时内核会写回它。
        # 每次调用现开一个局部结构，在 close() 取消 I/O 之后就可能留下悬空写，
        # 所以这里每个方向固定一块，生命周期跟 transport 相同。
        self._read_ov: Any = None
        self._write_ov: Any = None
        self._file: Any = None
        self._closed = False
        self.last_error: OSError | None = None

    @property
    def started(self) -> bool:
        return self._handle is not None or self._file is not None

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
                    self._handle = self._open_handle()
                    self._read_event = _CreateEventW(None, True, False, None)
                    self._write_event = _CreateEventW(None, True, False, None)
                    self._read_ov = _OVERLAPPED()
                    self._read_ov.hEvent = self._read_event
                    self._write_ov = _OVERLAPPED()
                    self._write_ov.hEvent = self._write_event
                else:  # pragma: no cover - 本切片只有 Windows 管道
                    self._file = open(self.pipe_name, "r+b", buffering=0)
                return self
            except OSError as error:
                self.last_error = error
                self._release_handles()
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

    def _complete(self, overlapped, event, handle) -> tuple[bool, int, int]:
        """等一次重叠操作完成；返回 (成功, 字节数, 错误码)。"""
        wait = _WaitForSingleObject(event, _INFINITE)
        if wait != _WAIT_OBJECT_0:
            return False, 0, _ERROR_OPERATION_ABORTED
        transferred = wintypes.DWORD(0)
        ok = _GetOverlappedResult(handle, ctypes.byref(overlapped), ctypes.byref(transferred), False)
        return bool(ok), int(transferred.value), (0 if ok else ctypes.get_last_error())

    def read_available(self, size: int) -> bytes:
        if not self.started:
            raise HarnessTransportClosed("named pipe is not connected")
        if not platform_facts.is_windows():  # pragma: no cover - 本切片只有 Windows 管道
            try:
                return read_available(self._file, size)
            except (OSError, ValueError) as error:
                raise HarnessTransportClosed(f"named pipe read failed: {error}") from error
        buffer = ctypes.create_string_buffer(int(size))
        overlapped = self._read_ov
        ctypes.memset(ctypes.byref(overlapped), 0, ctypes.sizeof(overlapped))
        overlapped.hEvent = self._read_event
        _ResetEvent(self._read_event)
        transferred = wintypes.DWORD(0)
        ok = _ReadFile(
            self._handle, buffer, int(size), ctypes.byref(transferred), ctypes.byref(overlapped)
        )
        if not ok:
            error = ctypes.get_last_error()
            if error == _ERROR_IO_PENDING:
                ok, transferred.value, error = self._complete(overlapped, self._read_event, self._handle)
            if not ok:
                if error in _EOF_ERRORS:
                    return b""
                raise HarnessTransportClosed(f"named pipe read failed (win32 error {error})")
        return buffer.raw[: transferred.value]

    def write(self, data: bytes) -> None:
        if not self.started:
            raise HarnessTransportClosed("named pipe is not connected")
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
        while offset < len(payload):
            chunk = payload[offset:]
            buffer = ctypes.create_string_buffer(chunk, len(chunk))
            overlapped = self._write_ov
            ctypes.memset(ctypes.byref(overlapped), 0, ctypes.sizeof(overlapped))
            overlapped.hEvent = self._write_event
            _ResetEvent(self._write_event)
            written = wintypes.DWORD(0)
            ok = _WriteFile(
                self._handle, buffer, len(chunk), ctypes.byref(written), ctypes.byref(overlapped)
            )
            if not ok:
                error = ctypes.get_last_error()
                if error == _ERROR_IO_PENDING:
                    ok, written.value, error = self._complete(
                        overlapped, self._write_event, self._handle
                    )
                if not ok:
                    raise HarnessTransportClosed(f"named pipe write failed (win32 error {error})")
            if written.value == 0:
                raise HarnessTransportClosed("named pipe accepted 0 bytes")
            offset += written.value

    def _release_handles(self) -> None:
        handle, self._handle = self._handle, None
        read_event, self._read_event = self._read_event, None
        write_event, self._write_event = self._write_event, None
        file_obj, self._file = self._file, None
        if handle is not None and platform_facts.is_windows():
            # 取消在飞的读/写；被取消的那次调用会在 reader 线程里自己返回。
            _CancelIoEx(handle, None)
            _CloseHandle(handle)
        for event in (read_event, write_event):
            if event:
                _CloseHandle(event)
        # OVERLAPPED 的引用留在 self 上（由 transport 对象的生命周期保证），
        # 不在这里显式释放——取消是异步的，提前 free 就是悬空写。
        if file_obj is not None:
            try:
                file_obj.close()
            except OSError:
                pass

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._release_handles()
