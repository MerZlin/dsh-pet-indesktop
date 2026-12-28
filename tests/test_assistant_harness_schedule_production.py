import os
import sqlite3
import subprocess
import sys
from concurrent.futures import Future
from contextlib import ExitStack, closing
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from threading import Event, Lock, Thread, current_thread
from time import perf_counter, sleep
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QWidget
from shiboken6 import isValid

from pet.assistant import harness_lane, harness_session
from pet.assistant.harness_schedule_host import _Binding, _Bridge, _MAX_WORKERS
from pet.config import Config, _default_agent_write_root_cached
from pet.harness_client import HarnessClient, HarnessTransportClosed
from pet.harness_client.identity import SessionIdentity
from pet.harness_client.instance_facts import InstanceFacts
from pet.harness_client.schedule_host import REQUEST_METHOD, ScheduleHostRequest
from pet.harness_client.projection import ProtocolNotice
from pet.scheduler import engine, model, runtime, store, timeline
from pet.scheduler.create_confirm import ScheduleConfirmDialog
from pet.scheduler.host_operations import Receipt
from pet.services.scheduler import SchedulerAssembly
from tests.test_assistant_panel import _FakeService, _pump_deferred
from tests.test_harness_client_schedule import _DONE, _hold_the_ack, _tools
from tests.test_harness_client_support import isolated, write_script
from tests.test_scheduler_host_operations import _card, _click
from tests.test_scheduler_host_operations import qtbot as qtbot


def _send(panel, text):
    panel.set_input_text(text)
    panel.send_message()
    return harness_lane.lane_for(panel)


def _claim(panel, qtbot, message):
    lane = _send(panel, message)
    card = _card(qtbot)
    return lane, card


def _connect(panel):
    return harness_lane.lane_for(panel).assistant().client()


def _create(text="water", action="notify"):
    return _tools(("schedule.create", {"action": action, "text": text, "when": 300}))


def _rows(config, statement, args=()):
    database = harness_session.harness_root(config) / "harness.sqlite3"
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db:
        return db.execute(statement, args).fetchall()


def _idle(panel, qtbot):
    qtbot.waitUntil(lambda: not panel._busy, timeout_ms=30000)
    lane = harness_lane.lane_for(panel)
    assert lane.last_view and lane.last_view.terminal_state, panel.state_text()
    return lane.last_view


def _keep_running(config):
    config.set("assistant_keep_running_on_close", True)
    assert config.save()
    assert config.get("assistant_keep_running_on_close") is True


def _confirm_close(panel):
    """真的点「关窗」再点确认条上那颗键（不是替面板调 `lane.close()`）。"""
    panel.close()
    assert panel.close_confirm.isVisible()
    QTest.mouseClick(panel.close_confirm.confirm_button, Qt.MouseButton.LeftButton)


# --- 回包所有权：每个被接纳的 operation 自带一格回包预留 ----------------------
#
# 这一节用真 `_Bridge` 驱动替身客户端/替身调度器，专门盯住「回执到底有没有发出去」。
# 生产链路上的准入、撤权、排队仍由上面那些真 Harness 用例覆盖；这里要的是确定性：
# 线程可以被按住在传输里，于是「满了以后还发不发得出去」不再靠碰运气。

_ADMITTED = 7    # `_MAX_WORKERS`（8）减去留给「拒绝回执」的那一格
_LIVE_BRIDGES = []   # 测试里的桥要活到进程结束（见 `_bridge`）


def _request(workspace, *, verb="list", arguments=None, tag=""):
    identity = SessionIdentity("profile:host", "backend:host", "session:host", "branch:main")
    correlation = "sha256:" + sha256(tag.encode("utf-8")).hexdigest()
    return ScheduleHostRequest(
        identity=identity, turn_id="turn:host", operation_id="operation:host-" + tag,
        request_id=f"request:schedule-{correlation[7:]}", correlation_id=correlation,
        workspace_id=workspace, verb=verb, arguments=arguments or {},
        deadline=datetime.now(timezone.utc) + timedelta(seconds=30), owner=None,
    )


def _settled(receipt):
    future = Future()
    future.set_result(receipt)
    return future


class _StandInOps:
    """调度器替身：每条提交按脚本回一张回执，不碰真实存储。"""

    def __init__(self, *receipts):
        self.scripted = list(receipts)
        self.submitted = []

    def submit_transport(self, context, verb, args):
        self.submitted.append((verb, dict(args)))
        return _settled(self.scripted.pop(0) if self.scripted else Receipt("listed"))

    def verify(self, context, verb, args):
        return _settled(Receipt("outcome_unknown"))

    def shutdown(self):
        pass


class _StandInClient:
    """客户端替身：记下每一张回执，并且能让某条回执的线程停在传输里。"""

    def __init__(self, facts, *, hold_refusals=False):
        self.hello = SimpleNamespace(instance_facts=facts)
        self.answers = []            # (request_id, status, code)
        self._hold_refusals = hold_refusals
        self._live = set()
        self._held = set()
        self._in_flight = 0
        self._lock = Lock()
        self.release = Event()

    def take(self, request, *, hold=False):
        """按 `receive()` 的方式把一条请求交进来；`hold` 让它的回执线程停在传输里。"""
        with self._lock:
            self._live.add(request.request_id)
            if hold:
                self._held.add(request.request_id)
        return request

    def drop(self, request):
        """请求失效：回合/面板在它还在飞的时候走了。"""
        with self._lock:
            self._live.discard(request.request_id)

    def answers_of(self, status=None):
        with self._lock:
            return [answer for answer in self.answers if status is None or answer[1] == status]

    def in_flight(self):
        """还有几条回执堵在传输里——也就是还占着线程的结局。"""
        with self._lock:
            return self._in_flight

    def schedule_host_is_current(self, request):
        with self._lock:
            return request.request_id in self._live

    def respond_schedule_host(self, request, receipt):
        with self._lock:
            if request.request_id not in self._live:
                return False
            self._live.discard(request.request_id)   # consume：一条请求只回一次
            self.answers.append((request.request_id, receipt["status"], receipt["code"]))
            # 只把真正的结局堵在传输里；拒绝回执本来就该当场走掉（要堵它得显式 `hold_refusals`）。
            held = request.request_id in self._held and (
                self._hold_refusals or receipt["status"] != "busy")
            self._in_flight += 1
        try:
            if held:
                self.release.wait(10)
            return True
        finally:
            with self._lock:
                self._in_flight -= 1


class _Connection(_StandInClient):
    """一条既会"断"也会"关"的连接。

    断线走 `failure` + 观察者（生产里由客户端自己通知）；关闭走 `_closed`——显式 close
    与 `_disconnected` 之间有一段窗口，核对不能等那条通知才认这条连接已经没了。
    """

    failure = None

    def __init__(self, facts, *, generation=1):
        super().__init__(facts)
        self._closed = Event()
        self.schedule_connection_generation = generation

    def observe_schedule_disconnect(self, callback):
        self.callback = callback
        if self.failure is not None:
            callback(self)

    def disconnect(self):
        self.failure = HarnessTransportClosed("test disconnect")
        if hasattr(self, "callback"):
            self.callback(self)

    def close(self):
        self._closed.set()


class _LiveBinding:
    """绑定替身；`write_allowed` 是准入时带进 HostContext 的那一格。"""

    def __init__(self, *, live=True, write_allowed=True):
        self.live = live
        self.write_allowed = write_allowed
        self.withdrawn = 0

    def current(self):
        return self.live

    def withdraw(self):
        self.withdrawn += 1


def _bridge(tmp_path, ops):
    app = SimpleNamespace(config=Config(base=tmp_path / "host-config"), _schedule_host_operations=ops)
    bridge = _Bridge(app)
    _LIVE_BRIDGES.append(bridge)     # 生产里桥由 app 持有；这里不持有就会被 GC 掉在排队信号底下
    return bridge


def _facts(tmp_path):
    return InstanceFacts(
        profile_id="profile:host", store_root=str(tmp_path / "store"),
        workspace_root=str(tmp_path / "workspace"), workspace_id="workspace:host",
        backend_id="backend:host", connection_id="connection:host", server_pid=1,
        server_started_at="",
    )


def _seats(bridge):
    """(预留, 线程) 两份计数：用来证明令牌恰好归还一次、不泄漏。"""
    return bridge._capacity._held, bridge._capacity._threads


def _memory_request(client, tag="memory"):
    return client.take(_request(client.hello.instance_facts.workspace_id, verb="create", tag=tag,
                                arguments={"action": "remember", "text": "remember this", "when": 300}))


@pytest.mark.parametrize("ready_first", [False, True])
def test_uncertain_verification_waits_for_disconnect_and_new_ready(qtbot, tmp_path, ready_first):
    class Ops(_StandInOps):
        def verify(self, context, verb, args):
            calls.append((context, verb, args))
            return pending

    calls, pending = [], Future()
    bridge = _bridge(tmp_path, Ops())
    old, new = (_Connection(_facts(tmp_path), generation=generation) for generation in (1, 2))
    context, args = object(), {"action": "notify", "text": "water"}
    bridge._ready(old)
    bridge._remember(old, context, "create", args, "correlation")
    first, last = ((lambda: bridge._ready(new)), old.disconnect) if ready_first else (
        old.disconnect, lambda: bridge._ready(new))
    first()
    QCoreApplication.processEvents()
    assert calls == []
    last()
    qtbot.waitUntil(lambda: calls == [(context, "create", args)])
    assert bridge._unconfirmed
    pending.set_result(Receipt("outcome_unknown"))
    QCoreApplication.processEvents()
    assert bridge._unconfirmed
    assert bridge.verification_diagnostics()["unresolved"][0]["status"] == "outcome_unknown"


def test_a_dead_newest_connection_does_not_hide_the_live_one_below_it(qtbot, tmp_path):
    """三条同 scope 连接：1 上有未确认，3 就绪后先死，2 一直活着——核对必须落到 2。

    只保留"最新那一条"时，3 一死核对就被它挡住了；2 再就绪也不会覆盖 3 那条记录，
    于是 1 的未确认永远等不到核对。
    """

    class Ops(_StandInOps):
        def verify(self, context, verb, args):
            calls.append((context, verb, args))
            return pending

    calls, pending = [], Future()
    bridge = _bridge(tmp_path, Ops())
    facts = _facts(tmp_path)
    original, standby, newest = (_Connection(facts, generation=generation) for generation in (1, 2, 3))
    context, args = object(), {"action": "notify", "text": "water"}
    bridge._ready(original)
    bridge._remember(original, context, "create", args, "correlation")
    bridge._ready(standby)
    bridge._ready(newest)
    newest.disconnect()
    QCoreApplication.processEvents()
    assert calls == [], "原连接还活着，谁来了都不该核对"
    original.disconnect()
    qtbot.waitUntil(lambda: calls == [(context, "create", args)])
    assert bridge.verification_diagnostics()["unresolved"][0]["checking"] is True


def test_a_closed_connection_is_never_a_verification_candidate(qtbot, tmp_path):
    """显式 close 已经发布、GUI 还没收到 `_disconnected`：这一条同样不算可用。"""

    class Ops(_StandInOps):
        def verify(self, context, verb, args):
            calls.append((context, verb, args))
            return pending

    calls, pending = [], Future()
    bridge = _bridge(tmp_path, Ops())
    facts = _facts(tmp_path)
    original, closed = _Connection(facts, generation=1), _Connection(facts, generation=2)
    closed.close()
    bridge._ready(original)
    bridge._remember(original, object(), "create", {"action": "notify", "text": "water"}, "correlation")
    bridge._ready(closed)
    original.disconnect()
    QCoreApplication.processEvents()
    assert calls == []
    assert bridge.verification_diagnostics()["unresolved"][0]["status"] == "awaiting_connection"


def test_bridge_shutdown_seals_delivery_and_joins_actual_worker(qtbot, tmp_path, caplog):
    bridge = _bridge(tmp_path, _StandInOps())
    entered, release = Event(), Event()
    worker = []

    def block(_seat):
        worker.append(current_thread())
        entered.set()
        release.wait(10)

    assert bridge._start("assistant-schedule-shutdown-probe", block)
    try:
        assert entered.wait(5)
        started = perf_counter()
        bridge.shutdown(timeout=0.05)
        assert 0.04 <= perf_counter() - started < 1
        assert worker[0].is_alive() and worker[0].native_id is not None
        assert "assistant-schedule-shutdown-probe" in caplog.text
        assert not bridge._start("assistant-schedule-no-admission", block)
    finally:
        release.set()
        if worker:
            worker[0].join(5)
    bridge.shutdown(timeout=0.05)
    assert not worker[0].is_alive()
    assert not bridge._workers


@pytest.mark.parametrize("quit_during_write", [False, True])
def test_stalled_stdio_schedule_writer_has_a_deadline_and_is_reaped(tmp_path, monkeypatch, quit_during_write):
    from pet import app
    from pet.harness_client.errors import HarnessTimeout
    from pet.harness_client.transport import StdioTransport

    bridge = _bridge(tmp_path, _StandInOps())
    transport = StdioTransport(sys.executable, tmp_path)
    entered, done = Event(), Event()
    failures, threads = [], []
    config_shell = SimpleNamespace(_schedule_host_bridge=bridge)
    monkeypatch.setattr(app.app_exit, "close_application", lambda shell: None)
    with subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                          stdin=subprocess.PIPE, bufsize=0) as child:
        transport._proc = child
        client = HarnessClient(transport)

        def send(_seat):
            threads.append(current_thread())
            entered.set()
            try:
                client._write_schedule(bytes(1024 * 1024), perf_counter() + (10 if quit_during_write else 0.15))
            except (HarnessTimeout, HarnessTransportClosed) as error:
                failures.append(error)
            finally:
                done.set()

        try:
            assert bridge._start("assistant-schedule-stalled-stdio", send, client=client)
            assert entered.wait(5)
            start = perf_counter()
            if quit_during_write:
                app.AppShell._on_about_to_quit(config_shell)
                assert not threads[0].is_alive()
                assert not bridge._workers
            else:
                assert done.wait(3)
                bridge.shutdown()
            print(f"stalled stdio quit={quit_during_write} native={threads[0].native_id} "
                  f"elapsed={(perf_counter() - start) * 1000:.1f} ms")
            assert failures and isinstance(failures[0], HarnessTransportClosed if quit_during_write else HarnessTimeout)
            assert child.wait(timeout=5) is not None
        finally:
            if child.poll() is None:
                child.kill()
            bridge.shutdown()


def test_the_capacity_ceiling_is_eight_threads_and_seven_reservations():
    """结构上限：这条桥任何时刻最多 8 条线程，被接纳的 operation 最多 7 个，票只还一次。"""
    from pet.assistant.harness_schedule_host import _Capacity

    capacity = _Capacity()
    leases = [capacity.grant() for _ in range(_MAX_WORKERS)]
    assert sum(lease is not None for lease in leases) == _ADMITTED
    assert capacity.grant() is None

    seats = [capacity.seat() for _ in range(_MAX_WORKERS)]
    assert all(seat is not None for seat in seats)
    assert capacity.seat() is None          # 第九条线程不存在
    for seat in seats:
        assert seat.release() is True
        assert seat.release() is False
    for lease in leases:
        if lease is not None:
            assert lease.release() is True
            assert lease.release() is False
    assert (capacity._held, capacity._threads) == (0, 0)
    assert capacity.refusal().release() is True


def test_saturation_is_answered_with_busy_and_never_with_silence(qtbot, tmp_path):
    """线程全占满、回执都堵在传输里时，后面进来的请求也必须有答复（`busy`），不许沉默。

    旧实现在一个 `_workers` 上同时记工作线程与回包线程：第 8 条回包一占满，后面 `_respond`
    的 `_spawn` 直接失败并走 `remember()`——而 `busy` 不是可核对状态，`remember()` 对它
    什么都不做，这条确定拒绝当场消失，H 只能等到 deadline。现在被接纳的 operation 从收案
    起自带一格回包预留，`busy` 还用专门留出来的那一格。
    """
    client = _StandInClient(_facts(tmp_path))
    bridge = _bridge(tmp_path, _StandInOps(*([Receipt("listed")] * _MAX_WORKERS)))

    def answered(request):
        return any(answer[0] == request.request_id for answer in client.answers_of())

    for index in range(_MAX_WORKERS + 3):
        request = client.take(_request(client.hello.instance_facts.workspace_id, tag=f"burst-{index}"),
                              hold=True)
        bridge.requested.emit(client, request, _LiveBinding())
        qtbot.waitUntil(lambda: answered(request))
        if index >= _ADMITTED:
            # 拒绝回执用留出来的第八格：等它把线程还回去，下一条再进来（量的是接缝）。
            qtbot.waitUntil(lambda: client.in_flight() <= _ADMITTED)

    assert len(client.answers_of()) == _MAX_WORKERS + 3
    assert len(client.answers_of("listed")) == _ADMITTED
    assert len(client.answers_of("busy")) == _MAX_WORKERS + 3 - _ADMITTED
    client.release.set()
    qtbot.waitUntil(lambda: _seats(bridge) == (0, 0))


def test_the_last_seat_carries_one_refusal_and_the_one_after_it_is_named(qtbot, tmp_path, caplog):
    """8 格用尽（7 张预留 + 1 张拒绝在飞）时，第 9 条只能被记下来——这个边界是写明的。

    不靠「悄悄丢了」：`_respond` 拿不到线程时打 WARNING 并点名 correlationId。
    """
    client = _StandInClient(_facts(tmp_path), hold_refusals=True)
    bridge = _bridge(tmp_path, _StandInOps(*(Receipt("listed") for _ in range(_ADMITTED))))
    workspace = client.hello.instance_facts.workspace_id
    for index in range(_ADMITTED):
        request = client.take(_request(workspace, tag=f"held-{index}"), hold=True)
        bridge.requested.emit(client, request, _LiveBinding())
    qtbot.waitUntil(lambda: len(client.answers_of("listed")) == _ADMITTED)
    refusal = client.take(_request(workspace, tag="refusal"), hold=True)
    bridge.requested.emit(client, refusal, _LiveBinding())
    qtbot.waitUntil(lambda: len(client.answers_of("busy")) == 1)

    caplog.set_level("WARNING", logger="pet.assistant.harness_schedule_host")
    beyond = client.take(_request(workspace, tag="beyond"))
    bridge.requested.emit(client, beyond, _LiveBinding())
    qtbot.waitUntil(lambda: beyond.correlation_id in caplog.text)
    assert "回执未送出" in caplog.text and beyond.correlation_id in caplog.text
    assert client.answers_of()[-1][0] == refusal.request_id and len(client.answers_of()) == _ADMITTED + 1

    client.release.set()
    qtbot.waitUntil(lambda: _seats(bridge) == (0, 0))


@pytest.mark.parametrize("receipt", [
    Receipt("listed"),
    Receipt("denied"),
    Receipt("invalid", code="workspace_not_registered"),
    Receipt("created", task_id="a" * 32, next_at="2031-01-01T09:00:00+08:00"),
    Receipt("cancelled", task_id="b" * 32),
], ids=["listed", "denied", "invalid", "created", "cancelled"])
def test_each_verdict_reaches_the_client_once_and_hands_its_token_back(qtbot, tmp_path, receipt):
    """每一种确定结局都只送一次，并把自己的令牌还回去（20 轮 > 池子，泄漏会当场变成 busy）。"""
    client = _StandInClient(_facts(tmp_path))
    bridge = _bridge(tmp_path, _StandInOps(*([receipt] * 20)))
    workspace = client.hello.instance_facts.workspace_id
    for round_index in range(20):
        request = client.take(_request(workspace, tag=f"round-{round_index}"))
        bridge.requested.emit(client, request, _LiveBinding())
        qtbot.waitUntil(lambda: len(client.answers_of()) == round_index + 1)
        assert client.answers_of()[-1] == (request.request_id, receipt.status, receipt.code)
    assert _seats(bridge) == (0, 0)


def test_the_workspace_check_hands_its_work_share_back_before_the_refusal(qtbot, tmp_path):
    """未登记工作区的 `invalid` 也走自己的预留；工作份额在线程交还后就结清，不留残账。"""
    client = _StandInClient(_facts(tmp_path))
    ops = _StandInOps()
    bridge = _bridge(tmp_path, ops)
    request = _memory_request(client)
    bridge.requested.emit(client, request, _LiveBinding())
    qtbot.waitUntil(lambda: len(client.answers_of()) == 1)

    assert client.answers_of()[0] == (request.request_id, "invalid", "workspace_not_registered")
    assert not ops.submitted
    assert _seats(bridge) == (0, 0)


def test_a_broken_workspace_check_still_answers_and_keeps_the_token(qtbot, tmp_path, monkeypatch):
    """校验本身炸了也要有回执（`busy`，可重试），而且不许漏掉那份工作份额。"""
    def boom(_root):
        raise OSError("execution document unreadable")

    monkeypatch.setattr("pet.assistant.workspace_registry.read_execution_document", boom)
    client = _StandInClient(_facts(tmp_path))
    bridge = _bridge(tmp_path, _StandInOps())
    request = _memory_request(client)
    bridge.requested.emit(client, request, _LiveBinding())
    qtbot.waitUntil(lambda: len(client.answers_of()) == 1)
    assert client.answers_of()[0] == (request.request_id, "busy", "")
    assert _seats(bridge) == (0, 0)


def test_a_worker_thread_that_cannot_start_still_answers_busy(qtbot, tmp_path, monkeypatch):
    """工作线程起不来时，结论用这张 operation 自己的预留发出去，之后池子照常可用。"""
    from pet.scheduler import actions

    original = actions._spawn

    def refuse_work(name, target):
        if name == "assistant-schedule-workspace":
            raise RuntimeError("thread refused")
        return original(name, target)

    monkeypatch.setattr(actions, "_spawn", refuse_work)
    client = _StandInClient(_facts(tmp_path))
    bridge = _bridge(tmp_path, _StandInOps())
    request = _memory_request(client, tag="refused")
    bridge.requested.emit(client, request, _LiveBinding())
    qtbot.waitUntil(lambda: len(client.answers_of()) == 1)
    assert client.answers_of()[0] == (request.request_id, "busy", "")
    assert _seats(bridge) == (0, 0)

    monkeypatch.setattr(actions, "_spawn", original)
    again = _memory_request(client, tag="after-refusal")
    bridge.requested.emit(client, again, _LiveBinding())
    qtbot.waitUntil(lambda: len(client.answers_of()) == 2)
    assert client.answers_of()[1] == (again.request_id, "invalid", "workspace_not_registered")
    assert _seats(bridge) == (0, 0)


def test_a_request_that_dies_during_its_check_hands_the_token_back(qtbot, tmp_path, monkeypatch):
    """请求失效也是令牌的终点：不发回执，但那一格必须还回池子。"""
    from pet.assistant import workspace_registry

    gate = Event()
    original = workspace_registry.read_execution_document

    def slow(root):
        assert gate.wait(10)
        return original(root)

    monkeypatch.setattr(workspace_registry, "read_execution_document", slow)
    client = _StandInClient(_facts(tmp_path))
    bridge = _bridge(tmp_path, _StandInOps())
    request = _memory_request(client, tag="dying")
    bridge.requested.emit(client, request, _LiveBinding())
    qtbot.waitUntil(lambda: bridge._capacity._threads == 1)
    client.drop(request)
    gate.set()
    qtbot.waitUntil(lambda: _seats(bridge) == (0, 0))

    assert not client.answers_of()
    monkeypatch.setattr(workspace_registry, "read_execution_document", original)
    after = _memory_request(client, tag="after-death")
    bridge.requested.emit(client, after, _LiveBinding())
    qtbot.waitUntil(lambda: len(client.answers_of()) == 1)
    assert client.answers_of()[0] == (after.request_id, "invalid", "workspace_not_registered")
    assert _seats(bridge) == (0, 0)
