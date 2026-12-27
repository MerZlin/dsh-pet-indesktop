# -*- coding: utf-8 -*-
"""连接保活：服务端的空闲窗口与断链原因都必须被客户端当真（真实 `pet-harness serve`）。

两个缺陷是同一个现场里量出来的（`evidence/45/d4-packaging-real/P1-EVIDENCE-PACK.md`
与 `D4-PACKAGING-REAL-2026-11-13.md` §14）：

1. **客户端静默超过服务端的 `partialFrameTimeoutMs`（30 000 ms）会被断链。**
   `session.submit` 之后 30.04 s 收到 `{"id": null, "error": {"code": -32032,
   "data": {"framingCode": "framing_incomplete"}}}`：回合里"只收事件、不发请求"的
   那半分钟在服务端看来就是 F8 的空闲窗口。契约 H11 把 `limits` 定为服务端权威，
   所以客户端只能自己别沉默——心跳（`HEARTBEAT_INTERVAL_S`）。
2. **那条断链原因以前被当成"迟到应答"丢掉。** `id: null` 挂不到在飞请求上，客户端
   直接 `return`，于是调用方既看不到原因、也等不到 EOF（对端还开着管道），只能挂到
   自己的外层超时——冻结包产品路径的 32 s 失败就是这样被静默吞掉的。

两个用例都起真进程、真走 NDJSON；没有替身。
"""
from __future__ import annotations

import sys
import threading
import time

import pytest

from pet.harness_client import HarnessClient, HarnessClientError, HarnessProtocolError, HarnessTransportClosed
from pet.harness_client.transport import StdioTransport
from tests.test_harness_transport_ownership import (
    _WAIT,
    _WatchContention,
    _assert_stdio_reaped,
    _assert_worker_stopped,
    _join,
    _pause_thread_creation,
    _start_worker,
)

from tests.test_harness_client_support import (
    child_env,
    harness_binary,
    isolated,
    write_script,
)

pytestmark = pytest.mark.skipif(
    harness_binary() is None, reason="pet-harness is not built on this machine"
)


def _open(tmp_path, **kwargs) -> HarnessClient:
    script = str(write_script(tmp_path, []))
    return HarnessClient.open_stdio(
        str(tmp_path / "root"), env=child_env(tmp_path), script=script, **kwargs
    )


def test_the_closing_fault_reaches_the_caller_instead_of_a_silent_wait(tmp_path):
    """断链错误帧（`id: null`）必须变成一次可读的失败，而不是被 F10 丢掉。"""
    with isolated(tmp_path):
        client = _open(tmp_path)
        try:
            assert client.hello is not None
            # F7：一行非法 JSON ⇒ 一条 `-32700`（`id: null`）后断链。stdin 故意不关，
            # 这才是"服务端先走"的现场（客户端还开着它那一端管道）。
            client.transport.write(b"{not json\n")
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline and client.failure is None:
                time.sleep(0.02)
            failure = client.failure
            assert failure is not None, (
                "the server said why it closed the connection and the client dropped it: "
                "the caller is left waiting for an EOF the peer is not going to send"
            )
            assert isinstance(failure, HarnessTransportClosed), f"{failure!r}"
            text = str(failure)
            assert "the harness closed the connection" in text, text
            # 原因也要带过来：只有"连接关了"这句等于让用户自己去猜。
            assert "framing" in text or "parse" in text.lower(), text
        finally:
            client.close()


def test_an_idle_connection_outlives_the_servers_partial_frame_window(tmp_path):
    """只收不发的连接必须活过服务端的空闲窗口（30 s），且之后仍可用。

    这就是产品路径那次失败的正向形态：回合里客户端在等模型，三十秒没有说话。
    """
    window = 30.0  # 契约 §9.1 `partialFrameTimeoutMs = 30 000`，服务端权威
    with isolated(tmp_path):
        client = _open(tmp_path, heartbeat_interval=5.0)
        try:
            assert client.hello is not None
            assert client.failure is None
            deadline = time.monotonic() + window + 2.0
            while time.monotonic() < deadline:
                assert client.failure is None, (
                    f"the idle connection was reaped inside the server's window: {client.failure}"
                )
                time.sleep(0.25)
            assert client.failure is None, f"{client.failure}"
            pong = client.ping("after-the-window")
            assert pong.get("kind") == "ping", pong
            assert pong.get("nonce") == "after-the-window", pong
        finally:
            client.close()


@pytest.mark.parametrize("worker_name,boundary", [
    ("reader", "construct"), ("reader", "start"), ("heartbeat", "construct"),
    ("heartbeat", "start"), ("heartbeat", "hello-return"),
])
def test_client_close_publishes_only_started_workers(tmp_path, monkeypatch, worker_name, boundary):
    transport = StdioTransport(harness_binary(), tmp_path / "store",
                               script=write_script(tmp_path, []), env=child_env(tmp_path))
    client = HarnessClient(transport)
    entered, resume = threading.Event(), threading.Event()
    lock = _WatchContention(client._lifecycle_lock)
    monkeypatch.setattr(client, "_lifecycle_lock", lock)
    logical_name = f"harness-client-{worker_name}"
    if boundary == "hello-return":
        handshake = client._handshake

        def hold_valid_hello(**kwargs):
            result = handshake(**kwargs)
            assert result.instance_id and result.instance_epoch > 0
            entered.set()
            assert resume.wait(_WAIT)
            return result

        monkeypatch.setattr(client, "_handshake", hold_valid_hello)
        workers = []
        start_thread = threading.Thread.start

        def record_start(thread):
            if thread.name == logical_name:
                workers.append(thread)
            start_thread(thread)

        monkeypatch.setattr(threading.Thread, "start", record_start)
    else:
        workers = _pause_thread_creation(monkeypatch, logical_name, boundary, entered, resume)

    def close():
        lock.watch_current_thread()
        client.close()

    starter, started = _start_worker(client.start)
    closer = proc = None
    try:
        assert entered.wait(_WAIT)
        proc = transport._proc
        assert proc.poll() is None
        closer, closed = _start_worker(close)
        if boundary == "start":
            assert lock.contended.wait(_WAIT), "close never contended for the publication lock"
            assert getattr(client, f"_{worker_name}") is None, "published worker before native start"
            resume.set()
        _join(closer)
        assert closed.get_nowait() is None
        _assert_client_reaped(client, proc)
        resume.set()
        _join(starter)
        outcome = started.get_nowait()
        if boundary != "start":
            assert isinstance(outcome, HarnessTransportClosed), outcome
            assert client.hello is None and not client._started
            assert getattr(client, f"_{worker_name}") is None
            assert all(worker.native_id is None for worker in workers)
        elif worker_name == "heartbeat":
            assert outcome is client.hello and client._started
            assert client._heartbeat is workers[0]
        else:
            if not isinstance(outcome, HarnessTransportClosed):
                assert outcome is client.hello and client._started, outcome
            assert client._reader is workers[0]
        client.close()
    finally:
        resume.set()
        try:
            _join(starter)
            if closer is not None:
                _join(closer)
        finally:
            _rescue_client(client, proc, workers)


def _assert_client_reaped(client, proc):
    _assert_stdio_reaped(proc)
    for worker in (client.transport._stderr_thread, client._reader, client._heartbeat):
        if worker is not None:
            _assert_worker_stopped(worker)


def _rescue_client(client, proc=None, workers=()):
    proc = proc or client.transport._proc
    if proc is not None:
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=_WAIT)
    try:
        client.close()
    finally:
        client.transport.close()
        for worker in set((*workers, client._reader, client._heartbeat)) - {None}:
            if worker.native_id is not None:
                _join(worker)


def _new_client(tmp_path, **kwargs):
    return HarnessClient(StdioTransport(
        harness_binary(), tmp_path / "store", script=write_script(tmp_path, []), env=child_env(tmp_path),
    ), **kwargs)


@pytest.mark.parametrize("boundary", ["construct", "native-start", "invalid-hello"])
def test_direct_client_start_failure_reaps_before_retry(tmp_path, monkeypatch, boundary):
    client = _new_client(tmp_path)
    transport = client.transport
    readers = []
    valid_hello = []
    failure = RuntimeError("injected heartbeat startup failure")
    start_thread = threading.Thread.start
    construct = threading.Thread.__init__
    handshake = client._handshake
    native_entry = "_start_joinable_thread" if hasattr(threading, "_start_joinable_thread") else "_start_new_thread"

    def record_hello(**kwargs):
        result = handshake(**kwargs)
        valid_hello.append(result)
        return result

    def start(thread):
        if thread.name == "harness-client-reader":
            start_thread(thread)
            readers.append(thread)
        elif thread.name == "harness-client-heartbeat" and boundary == "native-start":
            def fail_native(*args, **kwargs):
                raise failure

            with monkeypatch.context() as native:
                native.setattr(threading, native_entry, fail_native)
                start_thread(thread)
        else:
            start_thread(thread)

    def construct_thread(thread, *args, **kwargs):
        if kwargs.get("name") == "harness-client-heartbeat":
            raise failure
        construct(thread, *args, **kwargs)

    monkeypatch.setattr(threading.Thread, "start", start)
    monkeypatch.setattr(client, "_handshake", record_hello)
    if boundary == "construct":
        monkeypatch.setattr(threading.Thread, "__init__", construct_thread)

        def observer(_):
            raise ValueError("rollback observer failed")

        client.observe_schedule_disconnect(observer)
    if boundary == "invalid-hello":
        monkeypatch.setattr(transport, "argv", lambda: [sys.executable, "-u", "-c", (
            "import json, sys; request = json.loads(sys.stdin.readline()); "
            "print(json.dumps({'id': request['id'], 'result': {'kind': 'not-hello'}})); sys.stdin.read()"
        )])

    try:
        if boundary == "invalid-hello":
            with pytest.raises(HarnessProtocolError, match="kind=hello"):
                client.start()
        else:
            with pytest.raises(RuntimeError) as caught:
                client.start()
            assert caught.value is failure
            assert len(valid_hello) == 1 and valid_hello[0].instance_id
        proc = transport._proc
        assert len(readers) == 1 and client._reader is readers[0]
        assert client.hello is None and not client._started and client._heartbeat is None
        _assert_client_reaped(client, proc)
        if boundary == "construct":
            assert isinstance(caught.value.__cause__, ValueError)
            assert str(caught.value.__cause__) == "rollback observer failed"
        with pytest.raises(HarnessTransportClosed, match="client is closed"):
            client.start()
        assert len(readers) == 1 and transport._proc is proc
        client.close()
    finally:
        _rescue_client(client, workers=readers)


def test_first_client_close_reaps_even_if_observer_throws_before_reader_publication(tmp_path, monkeypatch):
    client = _new_client(tmp_path)
    entered, resume = threading.Event(), threading.Event()
    workers = _pause_thread_creation(monkeypatch, "harness-client-reader", "construct", entered, resume)
    observed = RuntimeError("disconnect observer failed")

    def observer(_):
        raise observed

    client.observe_schedule_disconnect(observer)
    starter, started = _start_worker(client.start)
    try:
        assert entered.wait(_WAIT)
        proc = client.transport._proc
        assert proc.poll() is None and client._reader is None
        with pytest.raises(HarnessClientError, match="already started or starting"):
            client.start()
        assert proc.poll() is None and len(workers) == 1
        with pytest.raises(RuntimeError) as caught:
            client.close()
        assert caught.value is observed
        _assert_client_reaped(client, proc)
        assert workers[0].native_id is None
        resume.set()
        _join(starter)
        assert isinstance(started.get_nowait(), HarnessTransportClosed)
        assert workers[0].native_id is None and client._reader is None
        client.close()
    finally:
        resume.set()
        try:
            _join(starter)
        finally:
            _rescue_client(client, workers=workers)


def test_reader_transport_failure_reaps_even_if_disconnect_observer_throws(tmp_path, monkeypatch):
    client = _new_client(tmp_path, heartbeat_interval=None)
    transport = client.transport
    monkeypatch.setattr(transport, "argv", lambda: [sys.executable, "-u", "-c", (
        "import json, os, sys; hello = json.loads(sys.stdin.readline()); "
        "print(json.dumps({'id': hello['id'], 'result': {'kind': 'hello', "
        "'protocolVersion': 'ipc/1', 'instanceId': 'instance:test', 'instanceEpoch': 1}})); "
        "sys.stdin.readline(); os.close(sys.stdout.fileno()); sys.stdin.read()"
    )])
    observed = ValueError("reader disconnect observer failed")
    worker_errors = []
    excepthook = threading.excepthook

    def observer(_):
        raise observed

    def capture(args):
        if args.thread is client._reader:
            worker_errors.append(args.exc_value)
        else:
            excepthook(args)

    monkeypatch.setattr(threading, "excepthook", capture)
    try:
        client.start()
        proc = transport._proc
        client.observe_schedule_disconnect(observer)
        with pytest.raises(HarnessTransportClosed, match="closed the connection") as caught:
            client.ping(timeout=5)
        assert caught.value is client.failure
        _join(client._reader)
        assert worker_errors == [observed]
        _assert_client_reaped(client, proc)
        client.close()
    finally:
        _rescue_client(client)
