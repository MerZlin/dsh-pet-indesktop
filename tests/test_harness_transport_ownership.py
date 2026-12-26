"""Native transport lifetime regressions, without a Harness server binary."""
from __future__ import annotations

import _thread
import json
import os
import subprocess
import sys
import threading
import time
from contextlib import ExitStack
from queue import SimpleQueue
from uuid import uuid4

import pytest

from pet.harness_client.errors import HarnessConnectError, HarnessTransportClosed
from pet.harness_client.transport import NamedPipeTransport, StdioTransport, pipe_name_for
from tests.test_harness_client_support import child_env

_WAIT = 10


def _start_worker(target):
    results = SimpleQueue()

    def run():
        try:
            results.put(target())
        except BaseException as error:  # noqa: BLE001 - propagate to the asserting thread
            results.put(error)

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    return worker, results


def _join(worker):
    worker.join(_WAIT)
    assert worker.native_id is not None
    assert not worker.is_alive(), f"native thread {worker.native_id} did not exit"


def test_stdio_close_cannot_recycle_fd_after_schedule_stop_check(tmp_path, monkeypatch):
    checked, resume = threading.Event(), threading.Event()

    class StopAtCheck(threading.Event):
        def is_set(self):
            stopped = super().is_set()
            checked.set()
            assert resume.wait(_WAIT)
            return stopped

    transport = StdioTransport(sys.executable, tmp_path, env=child_env(tmp_path))
    # Child waits on the harness-side pipes without consuming stdin.
    monkeypatch.setattr(transport, "argv", lambda: [sys.executable, "-c", "import threading; threading.Event().wait()"])
    with ExitStack() as cleanup:
        transport.start()
        cleanup.callback(transport.close)
        proc = transport._proc
        fd = proc.stdin.fileno()
        stop = StopAtCheck()
        worker, outcomes = _start_worker(lambda: transport.write_schedule(b"late", time.monotonic() + 30, stop))
        cleanup.callback(_join, worker)
        cleanup.callback(resume.set)
        assert checked.wait(_WAIT)
        stop.set()
        closer, closed = _start_worker(transport.close)
        _join(closer)
        assert closed.get_nowait() is None
        assert proc.poll() is not None
        with pytest.raises(HarnessTransportClosed):
            transport.write(b"new I/O")
        path = tmp_path / "unrelated.bin"
        path.touch()
        if proc.stdin.closed:
            # Force reuse only when the CRT has given up the original descriptor.
            with path.open("wb", buffering=0) as unrelated:
                if unrelated.fileno() != fd:
                    os.dup2(unrelated.fileno(), fd)
                    cleanup.callback(os.close, fd)
                resume.set()
                _join(worker)
        else:
            resume.set()
            _join(worker)
        assert path.read_bytes() == b"", "late write reached a recycled fd"
        assert isinstance(outcomes.get_nowait(), HarnessTransportClosed)
        assert proc.stdin.closed
        assert proc.stdout.closed and proc.stderr.closed
        assert not transport._stderr_thread.is_alive()
        print(f"stdio writer={worker.native_id} closer={closer.native_id} stderr={transport._stderr_thread.native_id}")


@pytest.fixture
def native_pipe():
    winapi = pytest.importorskip("_winapi")
    from pet.harness_client.transport import NamedPipeTransport

    transport = NamedPipeTransport(uuid4().hex, connect_timeout=0)
    server = winapi.CreateNamedPipe(
        transport.pipe_name, winapi.PIPE_ACCESS_DUPLEX, winapi.PIPE_WAIT,
        1, 4096, 4096, 0, 0,
    )
    try:
        yield transport, winapi, server
    finally:
        winapi.CloseHandle(server)
        transport.close()


def _handle_open(handle):
    import ctypes
    from ctypes import wintypes

    get_info = ctypes.WinDLL("kernel32", use_last_error=True).GetHandleInformation
    get_info.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
    get_info.restype = wintypes.BOOL
    result = bool(get_info(handle, ctypes.byref(wintypes.DWORD())))
    if not result:
        assert ctypes.get_last_error() == 6
    return result


@pytest.mark.parametrize("failed_event", [1, 2])
def test_named_pipe_closes_partial_start_on_null_event(native_pipe, monkeypatch, failed_event):
    from pet.harness_client import transport as native
    from pet.harness_client.errors import HarnessConnectError

    transport, _, _ = native_pipe
    created = []
    events = []
    open_handle = transport._open_handle
    create_event = native._CreateEventW

    def record_pipe():
        handle = open_handle()
        created.append(handle)
        return handle

    def create(*args):
        if len(events) + 1 == failed_event:
            events.append(None)
            native.ctypes.set_last_error(8)
            return None
        event = create_event(*args)
        assert event
        events.append(event)
        created.append(event)
        return event

    monkeypatch.setattr(transport, "_open_handle", record_pipe)
    monkeypatch.setattr(native, "_CreateEventW", create)
    with pytest.raises(HarnessConnectError, match="CreateEventW"):
        transport.start()
    assert len(events) == failed_event
    assert not transport.started
    assert all(not _handle_open(handle) for handle in created)
    print(f"failed event={failed_event} released={created}")


@pytest.mark.parametrize("fault", ["close", "wait", "result", "peer"])
def test_named_pipe_reaps_native_pending_io(native_pipe, monkeypatch, fault):
    from pet.harness_client import transport as native

    transport, winapi, server = native_pipe
    disconnect = native._kernel32.DisconnectNamedPipe
    disconnect.argtypes = (native.wintypes.HANDLE,)
    disconnect.restype = native.wintypes.BOOL
    transport.start()
    handles = [transport._handle, transport._read_event, transport._write_event]
    write = fault != "peer"
    issue_name = "_WriteFile" if write else "_ReadFile"
    original_issue = getattr(native, issue_name)
    original_wait = native._WaitForSingleObject
    original_result = native._GetOverlappedResult
    original_cancel = native._CancelIoEx
    issued, resume, draining = threading.Event(), threading.Event(), threading.Event()
    wait_calls = 0
    injected_result = False
    genuine_completions = []

    def issue(*args):
        ok = original_issue(*args)
        error = native.ctypes.get_last_error()
        assert not ok and error == winapi.ERROR_IO_PENDING
        issued.set()
        native.ctypes.set_last_error(error)
        return ok

    def wait(event, millis):
        nonlocal wait_calls
        wait_calls += 1
        if wait_calls == 1:
            assert resume.wait(_WAIT)
            if fault == "wait":
                native.ctypes.set_last_error(6)
                return 0xFFFFFFFF
        return original_wait(event, millis)

    def result(handle, ov, count, block):
        nonlocal injected_result
        if fault == "result" and not injected_result:
            injected_result = True
            native.ctypes.set_last_error(6)
            return False
        ok = original_result(handle, ov, count, block)
        error = 0 if ok else native.ctypes.get_last_error()
        if error in (native._ERROR_OPERATION_ABORTED, native._ERROR_PIPE_NOT_CONNECTED, native._ERROR_BROKEN_PIPE):
            assert ov._obj.Internal != native._STATUS_PENDING
            genuine_completions.append(error)
        native.ctypes.set_last_error(error)
        return ok

    def cancel(handle, ov):
        if fault == "wait" and ov is not None:
            draining.set()
            native.ctypes.set_last_error(5)
            return False
        return original_cancel(handle, ov)

    monkeypatch.setattr(native, issue_name, issue)
    monkeypatch.setattr(native, "_WaitForSingleObject", wait)
    monkeypatch.setattr(native, "_GetOverlappedResult", result)
    monkeypatch.setattr(native, "_CancelIoEx", cancel)
    target = (lambda: transport.write(bytes(1024 * 1024))) if write else (
        lambda: transport.read_available(64)
    )
    worker, outcomes = _start_worker(target)
    try:
        assert issued.wait(_WAIT)
        if fault == "peer":
            assert disconnect(server)
        elif fault in ("close", "result"):
            transport.close()
            assert all(_handle_open(handle) for handle in handles)
        resume.set()
        if fault == "wait":
            assert draining.wait(_WAIT), "did not request cancellation after wait/timeout"
            assert worker.is_alive()
            assert all(_handle_open(handle) for handle in handles)
            assert disconnect(server)
        _join(worker)
        outcome = outcomes.get_nowait()
        if write:
            assert isinstance(outcome, HarnessTransportClosed), outcome
        else:
            assert outcome == b"", outcome
        assert genuine_completions, "returned with no observed kernel completion"
        transport.close()
        assert all(not _handle_open(handle) for handle in handles)
        print(f"pipe {fault}: worker={worker.native_id} handles={handles} completion={genuine_completions}")
    finally:
        disconnect(server)
        transport.close()
        resume.set()
        _join(worker)


@pytest.mark.parametrize("interrupt_at", ["issue-return", "completion-entry"])
def test_named_pipe_submission_interrupt_keeps_both_pending_owners(native_pipe, monkeypatch, interrupt_at):
    from weakref import ref

    from pet.harness_client import transport as native

    transport, winapi, server = native_pipe
    disconnect = native._kernel32.DisconnectNamedPipe
    disconnect.argtypes = (native.wintypes.HANDLE,)
    disconnect.restype = native.wintypes.BOOL
    transport.start()
    handles = (transport._handle, transport._read_event, transport._write_event)
    directions = ("read", "write")
    storage = {}
    submitted = {direction: threading.Event() for direction in directions}
    query_failed = {direction: threading.Event() for direction in directions}
    targeted = {}
    terminal = {}
    deliver_interrupt = threading.Event()
    read_reaped, release_reader = threading.Event(), threading.Event()
    original_result = native._GetOverlappedResult

    def issue(direction, call):
        def submit(handle, buffer, size, count, ov):
            ok = call(handle, buffer, size, count, ov)
            assert not ok and native.ctypes.get_last_error() == winapi.ERROR_IO_PENDING
            assert ov._obj.Internal == native._STATUS_PENDING
            storage[direction] = (ref(buffer), ref(count._obj), ref(ov._obj), native.ctypes.addressof(ov._obj))
            submitted[direction].set()
            if interrupt_at == "issue-return":
                # Drop the hook's own arguments before raising, even in its traceback.
                del buffer, count, ov
                raise KeyboardInterrupt(direction)
            native.ctypes.set_last_error(winapi.ERROR_IO_PENDING)
            return ok

        return submit

    def enter_complete(ov, deadline=None):
        assert deliver_interrupt.wait(_WAIT)
        raise KeyboardInterrupt("completion entry")

    def direction_for(ov):
        direction = directions[handles[1:].index(ov._obj.hEvent)]
        assert native.ctypes.addressof(ov._obj) == storage[direction][3]
        return direction

    def cancel(handle, ov):
        assert handle == handles[0]
        if ov is not None:
            direction = direction_for(ov)
            assert ov._obj.Internal == native._STATUS_PENDING
            targeted[direction] = native.ctypes.addressof(ov._obj)
        # Model cancellation failing while the kernel really still owns both requests.
        native.ctypes.set_last_error(5)
        return False

    def result(handle, ov, count, block):
        assert block and handle == handles[0]
        direction = direction_for(ov)
        if not query_failed[direction].is_set():
            assert ov._obj.Internal == native._STATUS_PENDING
            query_failed[direction].set()
            native.ctypes.set_last_error(native._ERROR_INVALID_HANDLE)
            return False
        ok = original_result(handle, ov, count, block)
        error = 0 if ok else native.ctypes.get_last_error()
        terminal[direction] = (error, ov._obj.Internal)
        if direction == "read":
            read_reaped.set()
            assert release_reader.wait(_WAIT)
        native.ctypes.set_last_error(error)
        return ok

    monkeypatch.setattr(native, "_ReadFile", issue("read", native._ReadFile))
    monkeypatch.setattr(native, "_WriteFile", issue("write", native._WriteFile))
    if interrupt_at == "completion-entry":
        monkeypatch.setattr(transport, "_complete", enter_complete)
    monkeypatch.setattr(native, "_CancelIoEx", cancel)
    monkeypatch.setattr(native, "_GetOverlappedResult", result)
    workers = dict(zip(directions, (
        _start_worker(lambda: transport.read_available(64)),
        _start_worker(lambda: transport.write(bytes(1024 * 1024))),
    ), strict=True))
    disconnected = False
    try:
        assert all(event.wait(_WAIT) for event in submitted.values())
        deliver_interrupt.set()
        assert all(event.wait(_WAIT) for event in query_failed.values()), "submission interrupt bypassed the reaper"
        assert targeted == {direction: storage[direction][3] for direction in directions}
        assert transport._io_users == set(directions)
        assert all(worker.is_alive() for worker, _ in workers.values())
        for direction, event in zip(directions, handles[1:], strict=True):
            buffer_ref, count_ref, ov_ref, _ = storage[direction]
            assert buffer_ref() is not None and count_ref() is not None
            assert ov_ref() is not None and ov_ref().Internal == native._STATUS_PENDING
            assert ov_ref().hEvent == event
            with pytest.raises(HarnessTransportClosed, match=f"already has a {direction}"):
                if direction == "read":
                    transport.read_available(64)
                else:
                    transport.write(b"new write")
        transport.close()
        assert all(_handle_open(handle) for handle in handles)
        assert disconnect(server)
        disconnected = True
        assert read_reaped.wait(_WAIT)
        _join(workers["write"][0])
        assert transport._io_users == {"read"}
        assert all(_handle_open(handle) for handle in handles)
        release_reader.set()
        _join(workers["read"][0])
        for direction, (_, outcomes) in workers.items():
            outcome = outcomes.get_nowait()
            assert isinstance(outcome, KeyboardInterrupt), outcome
            outcome.__traceback__ = None
            error, status = terminal[direction]
            assert error in (native._ERROR_PIPE_NOT_CONNECTED, native._ERROR_BROKEN_PIPE)
            assert status != native._STATUS_PENDING
        assert not transport._io_users
        assert all(not _handle_open(handle) for handle in handles)
        assert all(pointer() is None for record in storage.values() for pointer in record[:3])
        print(f"pipe {interrupt_at}: threads={[worker.native_id for worker, _ in workers.values()]} "
              f"handles={handles} terminal={terminal}")
    finally:
        if not disconnected:
            disconnect(server)
        deliver_interrupt.set()
        release_reader.set()
        for worker, _ in workers.values():
            _join(worker)
        transport.close()


@pytest.fixture
def stdio_child(tmp_path, monkeypatch):
    transport = StdioTransport(sys.executable, tmp_path, env=child_env(tmp_path))
    monkeypatch.setattr(transport, "argv", lambda: [
        sys.executable, "-c", "import threading; threading.Event().wait()",
    ])
    spawn = subprocess.Popen
    children = []

    def record(*args, **kwargs):
        proc = spawn(*args, **kwargs)
        children.append(proc)
        return proc

    monkeypatch.setattr(subprocess, "Popen", record)
    try:
        yield transport, children, record
    finally:
        for proc in children:
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=_WAIT)
        transport.close()
        for proc in children:
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                stream.close()


def _assert_stdio_reaped(proc):
    assert proc.poll() is not None, f"PID {proc.pid} survived"
    assert proc.stdin.closed and proc.stdout.closed and proc.stderr.closed
    print(f"stdio pid={proc.pid} exit={proc.returncode} stdin/stdout/stderr closed")


@pytest.mark.parametrize("close_wins", [True, False], ids=["close-wins", "duplicate-start"])
def test_stdio_reserves_process_before_publication(stdio_child, monkeypatch, close_wins):
    transport, children, spawn = stdio_child
    created, resume = threading.Event(), threading.Event()

    def pause_first_spawn(*args, **kwargs):
        proc = spawn(*args, **kwargs)
        if len(children) == 1:
            created.set()
            assert resume.wait(_WAIT)
        return proc

    monkeypatch.setattr(subprocess, "Popen", pause_first_spawn)
    with ExitStack() as cleanup:
        starter, started = _start_worker(transport.start)
        cleanup.callback(_join, starter)
        cleanup.callback(resume.set)
        assert created.wait(_WAIT)
        assert not transport.started
        proc = children[0]
        assert proc.poll() is None
        contender, other = _start_worker(transport.close if close_wins else transport.start)
        _join(contender)
        other_result = other.get_nowait()
        if close_wins:
            assert transport.pid is None
        resume.set()
    if close_wins:
        assert other_result is None
        outcome = started.get_nowait()
        assert isinstance(outcome, HarnessTransportClosed), outcome
        assert not transport.started and transport._stderr_thread is None
    else:
        assert isinstance(other_result, HarnessConnectError), other_result
        assert started.get_nowait() is transport
        assert transport.start() is transport
        transport.close()
        _assert_worker_stopped(transport._stderr_thread)
    assert len(children) == 1
    _assert_stdio_reaped(proc)
    transport.close()


def test_stdio_start_after_close_does_not_spawn(stdio_child):
    transport, children, _ = stdio_child
    transport.close()
    with pytest.raises(HarnessTransportClosed):
        transport.start()
    assert children == []


@pytest.mark.parametrize("boundary", ["construct", "start"])
def test_stdio_publishes_only_a_started_stderr_worker(stdio_child, monkeypatch, boundary):
    transport, children, _ = stdio_child
    entered, resume = threading.Event(), threading.Event()
    workers = _pause_thread_creation(monkeypatch, "pet-harness-stderr", boundary, entered, resume)
    lock = _WatchContention(transport._io_lock)
    monkeypatch.setattr(transport, "_io_lock", lock)

    def close():
        lock.watch_current_thread()
        transport.close()

    with ExitStack() as cleanup:
        starter, started = _start_worker(transport.start)
        cleanup.callback(_join, starter)
        cleanup.callback(resume.set)
        assert entered.wait(_WAIT)
        assert len(children) == 1
        proc = children[0]
        try:
            closer, closed = _start_worker(close)
            if boundary == "construct":
                _join(closer)
            else:
                assert lock.contended.wait(_WAIT), "close never contended for the publication lock"
                assert transport._stderr_thread is None, "published stderr before native start"
        finally:
            resume.set()
            _join(closer)
    assert closed.get_nowait() is None
    outcome = started.get_nowait()
    if boundary == "construct":
        assert isinstance(outcome, HarnessTransportClosed), outcome
        assert workers[0].native_id is None
    else:
        assert outcome is transport or (
            isinstance(outcome, HarnessConnectError) and "exited during startup" in str(outcome)
        ), outcome
        _assert_worker_stopped(workers[0])
    _assert_stdio_reaped(proc)
    transport.close()


class _WatchContention:
    def __init__(self, lock):
        self._lock = lock
        self._watched = None
        self.contended = threading.Event()

    def watch_current_thread(self):
        self._watched = threading.current_thread()

    def __enter__(self):
        if threading.current_thread() is self._watched:
            if self._lock.acquire(blocking=False):
                return
            self.contended.set()
        self._lock.acquire()

    def __exit__(self, *exc):
        self._lock.release()


def _assert_worker_stopped(worker):
    assert worker.native_id is not None
    assert not worker.is_alive(), f"native thread {worker.native_id} survived the first close"
    print(f"{worker.name} native_id={worker.native_id} stopped")


def _pause_thread_creation(monkeypatch, name, boundary, entered, resume):
    thread_type = threading.Thread
    create = thread_type.__init__
    start = thread_type.start
    workers = []

    def pause(thread):
        if thread.name == name:
            workers.append(thread)
            entered.set()
            assert resume.wait(_WAIT)

    def construct(thread, *args, **kwargs):
        create(thread, *args, **kwargs)
        pause(thread)

    def start_thread(thread):
        pause(thread)
        start(thread)

    if boundary == "construct":
        monkeypatch.setattr(thread_type, "__init__", construct)
    else:
        monkeypatch.setattr(thread_type, "start", start_thread)
    return workers


def test_stdio_reaps_child_when_native_stderr_start_fails(stdio_child, monkeypatch):
    transport, children, _ = stdio_child

    def fail_native_start(*args, **kwargs):
        raise _thread.error("injected native thread start failure")

    with monkeypatch.context() as native:
        # Thread.start uses this OS entry point on Python 3.12 and 3.13.
        entry = "_start_joinable_thread" if hasattr(threading, "_start_joinable_thread") else "_start_new_thread"
        native.setattr(threading, entry, fail_native_start)
        with pytest.raises(RuntimeError, match="injected native thread start failure"):
            transport.start()
    assert len(children) == 1
    _assert_stdio_reaped(children[0])
    assert not transport.started
    assert transport._stderr_thread is None
    transport.close()


def test_stdio_reports_stderr_when_child_exits_before_popen_returns(stdio_child, monkeypatch):
    transport, children, spawn = stdio_child
    monkeypatch.setattr(transport, "argv", lambda: [sys.executable, "-c", "raise SystemExit('early diagnostic')"])

    def exited(*args, **kwargs):
        proc = spawn(*args, **kwargs)
        assert proc.wait(timeout=_WAIT) == 1
        return proc

    monkeypatch.setattr(subprocess, "Popen", exited)
    with pytest.raises(HarnessConnectError, match="exited during startup: early diagnostic"):
        transport.start()
    _assert_stdio_reaped(children[0])
    transport.close()


if os.name == "nt":
    import contextlib
    import ctypes
    import json
    import msvcrt
    from ctypes import wintypes

    from pet.harness_client import protocol


def _wait_file(path, timeout=_WAIT):
    deadline = time.monotonic() + timeout
    while not path.exists() and time.monotonic() < deadline:
        time.sleep(0.02)
    return path.exists()


def _hello_reply(request_id, profile_id):
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "result": {
            "kind": "hello",
            "protocolVersion": "ipc/1",
            "minProtocolVersion": "ipc/1",
            "maxProtocolVersion": "ipc/1",
            "instanceId": "instance:diagnostics-e2e",
            "instanceEpoch": 1,
            "profileId": profile_id,
            "endpointId": "endpoint:diagnostics-e2e",
            "endpointMode": "named-pipe",
            "featuresAccepted": [],
            "featuresRejected": [],
            "limits": {"maxFrameBytes": 16 * 1024 * 1024},
        },
    }


class _RealNamedPipeEndpoint:
    """Minimal real Windows named pipe peer: answers hello, then closes on command."""

    def __init__(self, pipe_name, profile_id):
        self.pipe_name = pipe_name
        self.profile_id = profile_id
        self.listening = threading.Event()
        self.replied = threading.Event()
        self.release = threading.Event()
        self.errors = []
        self._thread = threading.Thread(target=self._serve, daemon=True)

    def start(self):
        self._thread.start()
        assert self.listening.wait(_WAIT), "named pipe server did not start"

    def close(self):
        self.release.set()
        self._thread.join(_WAIT)

    def _serve(self):
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateNamedPipeW.restype = wintypes.HANDLE
        k32.CreateNamedPipeW.argtypes = (
            wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
            wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
        )
        k32.ConnectNamedPipe.argtypes = (wintypes.HANDLE, ctypes.c_void_p)
        k32.ConnectNamedPipe.restype = wintypes.BOOL
        handle = k32.CreateNamedPipeW(
            self.pipe_name, 0x00000003, 0x00000000, 1,
            65536, 65536, 0, None,
        )
        if int(handle or 0) == int(ctypes.c_void_p(-1).value):
            self.errors.append(OSError(ctypes.get_last_error(), "CreateNamedPipeW"))
            self.listening.set()
            return
        fd = None
        try:
            self.listening.set()
            connected = k32.ConnectNamedPipe(wintypes.HANDLE(handle), None)
            if not connected and ctypes.get_last_error() != 535:
                raise OSError(ctypes.get_last_error(), "ConnectNamedPipeW")
            fd = msvcrt.open_osfhandle(int(handle), os.O_RDWR)
            handle = None
            reader = protocol.NdjsonReader(lambda size: os.read(fd, size))
            request = reader.read_frame()
            assert request is not None and request.get("method") == "hello"
            frame = (json.dumps(_hello_reply(request["id"], self.profile_id)) + "\n").encode("utf-8")
            view = memoryview(frame)
            while view:
                written = os.write(fd, view)
                view = view[written:]
            self.replied.set()
            self.release.wait(_WAIT * 2)
        except BaseException as error:  # noqa: BLE001 - surfaced to asserting test thread
            self.errors.append(error)
        finally:
            if fd is not None:
                with contextlib.suppress(OSError):
                    os.close(fd)
            if handle is not None:
                k32.CloseHandle(wintypes.HANDLE(handle))


_CRASH_CHILD = r"""
import os, sys, time
from pathlib import Path

ready = Path(sys.argv[1])
crash = Path(sys.argv[2])
for index in range(400):
    sys.stderr.write("filler-line-%d %s\n" % (index, "x" * 220))
sys.stderr.write("token=sk-FAKESECRET0123456789ABCDEFGHIJ\n")
sys.stderr.write("Authorization: Bearer fake-bearer-token-987654321\n")
sys.stderr.write("fatal runtime error: stack overflow crash-marker-7841\n")
sys.stderr.flush()
ready.touch()
deadline = time.monotonic() + 20.0
while not crash.exists() and time.monotonic() < deadline:
    time.sleep(0.01)
os._exit(37)
"""


@pytest.mark.skipif(os.name != "nt", reason="named pipe transport requires Windows")
def test_backend_stderr_tail_and_exit_code_reach_disconnect_exception_and_disk(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from pet import agent_headless
    from pet.assistant import harness_session
    from pet.harness_client import HarnessClient
    from pet.harness_client.supervisor import HarnessSupervisor, _OwnedProcess

    profile = "profile:diag-crash-e2e"
    root = tmp_path / "store-root"
    root.mkdir()
    state_dir = tmp_path / "supervisor-state"
    supervisor = HarnessSupervisor(state_dir, binary=sys.executable)
    key = supervisor._instance_key(profile, root)
    token = supervisor._instance_token(profile, root)
    ready = tmp_path / "child-stderr-ready"
    crash = tmp_path / "child-crash-now"

    process = _OwnedProcess(
        [sys.executable, "-u", "-c", _CRASH_CHILD, str(ready), str(crash)],
        diagnostics_dir=state_dir / "diagnostics",
        instance_token=token,
    )
    with supervisor._lock:
        supervisor._owned[key] = process

    pipe_name = pipe_name_for(profile, root)
    server = _RealNamedPipeEndpoint(pipe_name, profile)
    client = None
    transport = None
    try:
        server.start()
        assert _wait_file(ready), "child never wrote its stderr lines"
        assert process.alive(), "capturing stderr must not cut a healthy live child"

        transport = NamedPipeTransport(
            profile,
            store_root=root,
            connect_timeout=5.0,
            close_reason_provider=lambda: supervisor._pipe_close_reason(key, token),
        )
        client = HarnessClient(transport, profile_id=profile, request_timeout=5.0)
        client.start()
        assert server.replied.is_set()

        crash.touch()
        assert process.proc.wait(timeout=15) == 37
        server.release.set()

        with pytest.raises(HarnessTransportClosed) as excinfo:
            client.next_event(timeout=10)
        message = str(excinfo.value)
        log_path = state_dir / "diagnostics" / f"{token}.stderr.log"
        exit_path = state_dir / "diagnostics" / f"{token}.exit.json"
        assert "returncode=37" in message, message
        assert "crash-marker-7841" in message, message
        assert str(log_path) in message, message
        assert "sk-FAKESECRET0123456789ABCDEFGHIJ" not in message, message
        assert "fake-bearer-token-987654321" not in message, message
        crash_error = excinfo.value
    finally:
        if client is not None:
            client.close()
        server.close()
        process.stop()
        with supervisor._lock:
            supervisor._owned.pop(key, None)
        supervisor.close()

    assert server.errors == []
    log_path = state_dir / "diagnostics" / f"{token}.stderr.log"
    exit_path = state_dir / "diagnostics" / f"{token}.exit.json"
    assert log_path.is_file() and log_path.stat().st_size <= 64 * 1024
    log_text = log_path.read_text(encoding="utf-8")
    assert "crash-marker-7841" in log_text
    assert "sk-FAKESECRET0123456789ABCDEFGHIJ" not in log_text
    assert "fake-bearer-token-987654321" not in log_text
    assert "filler-line-0\n" not in log_text, "log tail must stay bounded instead of growing forever"
    exit_info = json.loads(exit_path.read_text(encoding="utf-8"))
    assert exit_info["returncode"] == 37
    assert exit_info["pid"] == process.pid
    assert exit_info["stopRequested"] is False

    # Even after the owning _OwnedProcess is gone from memory, persisted files still explain the crash.
    persisted = supervisor._persisted_close_reason(token)
    assert "returncode=37" in persisted and "crash-marker-7841" in persisted
    assert supervisor.read_state(profile, root) == {}

    class _CrashTurn:
        def submit(self):
            return SimpleNamespace(receipt={"receiptId": "receipt:crash"})

        def wait(self, timeout):
            raise crash_error

        def cancel(self, reason=""):
            return None

    class _CrashAssistant:
        def __init__(self, *args, **kwargs):
            pass

        def available(self):
            return True

        def submit_turn(self, *args, **kwargs):
            return _CrashTurn()

        def close(self):
            return None

    monkeypatch.setattr(harness_session, "HarnessAssistant", _CrashAssistant)
    headless_config = SimpleNamespace(
        get=lambda key, default=None: "stdio" if key == "assistant_harness_engine" else default
    )
    events = []
    result = agent_headless._run_agent_harness(
        "任务", workspace=root, config=headless_config, turn_id="t-crash", session_id="s-crash",
        emit=events.append,
    )
    assert result.code == "harness_transport_closed"
    assert result.exit_code == agent_headless.EXIT_FAILED
    assert "returncode=37" in result.trace["error"], result.trace["error"]
    assert "crash-marker-7841" in result.trace["error"], result.trace["error"]
    assert log_path.name in result.trace["error"], result.trace["error"]
    error_events = [event for event in events if event["type"] == "error"]
    assert error_events[-1]["code"] == "harness_transport_closed"
    finished = [event for event in events if event["type"] == "turn_finished"]
    assert finished[-1]["code"] == "harness_transport_closed"


@pytest.mark.skipif(os.name != "nt", reason="named pipe transport requires Windows")
def test_normal_stop_and_transport_close_do_not_report_backend_crash(tmp_path):
    from pet.harness_client.supervisor import HarnessSupervisor, _OwnedProcess

    profile = "profile:diag-clean-stop"
    root = tmp_path / "store-root"
    root.mkdir()
    state_dir = tmp_path / "supervisor-state"
    supervisor = HarnessSupervisor(state_dir, binary=sys.executable)
    token = supervisor._instance_token(profile, root)
    process = _OwnedProcess(
        [sys.executable, "-u", "-c", "import sys,time; print('ready on stderr', file=sys.stderr, flush=True); time.sleep(30)"],
        diagnostics_dir=state_dir / "diagnostics",
        instance_token=token,
    )
    transport = NamedPipeTransport(
        profile, store_root=root, close_reason_provider=process.close_reason,
    )
    try:
        transport.close()
        assert transport.close_reason() == ""
        process.stop()
        assert process.alive() is False
        assert process.close_reason() == ""
        exit_info = json.loads(
            (state_dir / "diagnostics" / f"{token}.exit.json").read_text(encoding="utf-8")
        )
        assert exit_info["stopRequested"] is True
    finally:
        transport.close()
        process.stop()
        supervisor.close()


def test_persisted_close_reason_suppresses_intentional_stop_and_redacts_json_secrets(tmp_path):
    from pet.agent_headless import _safe_error
    from pet.harness_client.supervisor import HarnessSupervisor
    from pet.harness_client.transport import redact_stderr_text

    supervisor = HarnessSupervisor(tmp_path / "state", binary=sys.executable)
    token = "intentional-stop"
    diagnostics = tmp_path / "state" / "diagnostics"
    diagnostics.mkdir(parents=True)
    exit_path = diagnostics / f"{token}.exit.json"
    exit_path.write_text(json.dumps({
        "pid": 123,
        "returncode": -15,
        "stopRequested": True,
    }), encoding="utf-8")
    (diagnostics / f"{token}.stderr.log").write_text("normal shutdown", encoding="utf-8")
    assert supervisor._persisted_close_reason(token) == ""

    exit_path.write_text(json.dumps({
        "pid": 123,
        "returncode": 37,
        "stopRequested": False,
    }), encoding="utf-8")
    assert "returncode=37" in supervisor._persisted_close_reason(token)
    supervisor.close()

    secret = "deadbeefcafe123456"
    for text in (
        f'{{"api_key": "{secret}"}}',
        f"{{'token': '{secret}'}}",
        f'password = "{secret}"',
    ):
        assert secret not in redact_stderr_text(text)
        assert secret not in _safe_error(RuntimeError(text))
