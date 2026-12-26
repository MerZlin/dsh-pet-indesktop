# -*- coding: utf-8 -*-
"""回合等待的新契约：产品不按"没有输出/事件"判死，只认显式墙钟与传输失联。

长模型思考、长工具运行、reasoning 缓冲期间都可以长时间没有 turn event；Harness
自身有 stream-idle（300s）与 loop progress/fingerprint 停止，产品侧不再叠加 300s
空闲档或 7200s 默认墙钟。消费者只做两件事：

1. 显式 `terminal_timeout` 到期时发 `turn.cancel`，按服务端确认的终态收口（否则
   以 `HarnessTimeout` 故障上报）；
2. 传输/心跳/进程失联时由 `HarnessClient.failure` / `next_event` 立即抛出故障，
   以 `FAULT_TRANSPORT` 上报而不是无限挂住。
"""
from __future__ import annotations

import json
import threading
import time

from pet.assistant import harness_session as session_mod
from pet.assistant import turn_watchdog as watchdog_mod
from pet.harness_client import HarnessTimeout, HarnessTransportClosed
from pet.harness_client.identity import Submission
from tests.test_harness_turn_scope import (
    SECOND,
    _identity,
    _started_client,
    _terminal,
    _user_intent,
    _wire,
)


class Clock:
    """可推进的单调钟（生产实现是 `time.monotonic`）。"""

    def __init__(self) -> None:
        self.now = 1_000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _durable_frame(envelope):
    return {"class": "durable", "envelope": envelope, "sequence": envelope["sequence"]}


def _progress_frame(note: str):
    """H 在途心跳的原样线缆形状（`DisplaySink::diagnostic(identity, "progress", note)`）。"""
    return {"class": "diagnostic", "identity": _wire(SECOND), "kind": "progress",
            "level": "info", "note": note}


def _turn(client, *, terminal_timeout=None, clock=None, poll_interval=0.01):
    """一个已经认下本回合 turnId 的回合（本文件不跑 `turn.submit` 的 RPC）。"""
    identity = _identity()
    turn = session_mod.HarnessTurn(
        client,
        identity,
        submission=Submission(identity, "submission:liveness", {"text": "跑一条长任务"}),
        terminal_timeout=terminal_timeout,
        clock=clock,
        poll_interval=poll_interval,
    )
    turn.harness_turn_id = SECOND
    return turn


def test_a_long_silent_turn_is_not_cancelled_by_the_product():
    """超过旧 300s 空闲档与旧 7200s 默认墙钟的静默：产品不取消，终态到了就完成。"""
    clock = Clock()
    client = _started_client()
    cancels = []
    client._request = lambda method, params, timeout=None: cancels.append(method)
    turn = _turn(client, clock=clock)
    client._on_event(_durable_frame(_user_intent(SECOND, 1)))

    failures: list = []

    def driver() -> None:
        try:
            time.sleep(0.05)
            clock.advance(301.0)
            time.sleep(0.05)
            clock.advance(7200.0)
            time.sleep(0.05)
            client._on_event(_durable_frame(
                _terminal(SECOND, 2, "completed", [{"code": "completed_verified"}])))
        except BaseException as error:          # noqa: BLE001 - 驱动线程的失败必须可见
            failures.append(error)

    thread = threading.Thread(target=driver, name="fake-silent-harness")
    thread.start()
    try:
        view = turn.wait()
    finally:
        thread.join(10.0)

    assert not failures
    assert clock.now >= 7501.0, "这段等待必须真的越过旧空闲档与旧墙钟档"
    assert cancels == [], "没有显式墙钟就不许因为静默取消回合"
    assert turn.fault is None
    assert view.terminal_state == "completed"


def test_progress_heartbeats_over_a_long_turn_do_not_need_a_clock_limit():
    """长任务每 30 秒有 progress 心跳（600 秒）：照常继续，不取消也不需显式墙钟。"""
    clock = Clock()
    client = _started_client()
    cancels = []
    client._request = lambda method, params, timeout=None: cancels.append(method)
    turn = _turn(client, clock=clock)
    client._on_event(_durable_frame(_user_intent(SECOND, 1)))

    failures: list = []

    def driver() -> None:
        try:
            for step in range(1, 21):
                clock.advance(30.0)
                client._on_event(_progress_frame(
                    f"exec.run is still running ({30 * step} s elapsed); the turn has not stalled"))
                time.sleep(0.005)
            client._on_event(_durable_frame(
                _terminal(SECOND, 2, "completed", [{"code": "completed_verified"}])))
        except BaseException as error:          # noqa: BLE001
            failures.append(error)

    thread = threading.Thread(target=driver, name="fake-progress-harness")
    thread.start()
    try:
        view = turn.wait()
    finally:
        thread.join(10.0)

    assert not failures
    assert clock.now >= 600.0
    assert cancels == []
    assert view.terminal_state == "completed"


def test_an_explicit_wall_timeout_still_cancels_and_returns_the_confirmed_terminal():
    """显式 `terminal_timeout` 仍是墙钟：到点取消，服务端确认静止后返回该终态。"""
    client = _started_client()
    cancels: list = []

    def fake_request(method, params, timeout=None):
        assert method == "turn.cancel", method
        cancels.append(dict(params))
        client._on_event(_durable_frame(_terminal(SECOND, 2, "cancelled", [])))
        return {"kind": "cancel", "turnId": SECOND, "cancelRequested": True,
                "ackSequence": 4, "quiescent": True}

    client._request = fake_request
    turn = _turn(client, terminal_timeout=0.05)
    client._on_event(_durable_frame(_user_intent(SECOND, 1)))
    turn.start()
    turn.join(5.0)

    assert not turn._thread.is_alive(), "消费线程必须已经收口"  # noqa: SLF001
    assert cancels == [{
        "identity": {**client._identity_wire(_identity()), "turnId": SECOND},  # noqa: SLF001
        "reason": "system_timeout",
    }], cancels
    assert turn.fault is None
    assert turn.error is None
    assert turn.view().terminal_state == "cancelled"


def test_an_explicit_wall_timeout_without_confirmation_reports_terminal_timeout():
    """显式墙钟到期但服务端没确认取消：抛 `HarnessTimeout`，不冒充已静止。"""
    clock = Clock()
    client = _started_client()
    cancelled = threading.Event()
    cancels: list = []

    def fake_request(method, params, timeout=None):
        assert method == "turn.cancel", method
        cancels.append(dict(params))
        cancelled.set()
        return {"kind": "cancel", "turnId": SECOND, "cancelRequested": True,
                "ackSequence": 4, "quiescent": False}

    client._request = fake_request
    turn = _turn(client, terminal_timeout=0.05, clock=clock)
    client._on_event(_durable_frame(_user_intent(SECOND, 1)))
    turn.start()
    try:
        deadline = time.monotonic() + 5.0
        while not cancelled.is_set() and time.monotonic() < deadline:
            clock.advance(0.01)
            time.sleep(0.005)
        assert cancelled.is_set(), "显式墙钟到期必须发起取消"
        clock.advance(6.0)
        turn.join(5.0)
    finally:
        if turn._thread is not None:  # noqa: SLF001
            turn._closed = True
            turn.join(5.0)

    assert not turn._thread.is_alive()  # noqa: SLF001
    assert len(cancels) == 1
    assert isinstance(turn.error, HarnessTimeout), turn.error
    assert "wall-clock" in str(turn.error), turn.error
    assert turn.fault is not None
    assert turn.fault.kind == session_mod.FAULT_TERMINAL_TIMEOUT


def test_transport_loss_faults_quickly_without_any_wall_clock():
    """传输/进程失联：没有显式墙钟也要快速退出并上报 `FAULT_TRANSPORT`。"""
    client = _started_client()
    cancels = []
    client._request = lambda method, params, timeout=None: cancels.append(method)
    faults = []
    turn = _turn(client)
    turn._on_fault = faults.append  # noqa: SLF001 - 只为断言故障出口
    turn.start()
    time.sleep(0.05)
    started = time.monotonic()
    client._fail_and_close_transport(HarnessTransportClosed(  # noqa: SLF001
        "the harness did not answer a heartbeat in 10s"))
    turn.join(2.0)
    elapsed = time.monotonic() - started

    assert not turn._thread.is_alive(), "失联之后消费线程必须快速收口"  # noqa: SLF001
    assert elapsed < 1.0, elapsed
    assert isinstance(turn.error, HarnessTransportClosed), turn.error
    assert faults and faults[0].kind == session_mod.FAULT_TRANSPORT
    assert cancels == [], "断链是未确认故障，不是发 turn.cancel"


def test_next_event_wakes_on_connection_failure_even_without_a_timeout():
    """事件流阻塞等待（timeout=None）也必须被连接失联立即唤醒，不能无限挂住。"""
    client = _started_client()
    outcome: list = []

    def waiter() -> None:
        try:
            client.next_event()
        except BaseException as error:      # noqa: BLE001 - 断言异常本身
            outcome.append(error)

    thread = threading.Thread(target=waiter, name="event-waiter")
    thread.start()
    try:
        time.sleep(0.05)
        started = time.monotonic()
        client._fail_and_close_transport(HarnessTransportClosed("reader failed"))  # noqa: SLF001
        thread.join(2.0)
    finally:
        if thread.is_alive():
            client.close()
            thread.join(2.0)
    assert not thread.is_alive()
    assert time.monotonic() - started < 1.0
    assert len(outcome) == 1 and isinstance(outcome[0], HarnessTransportClosed), outcome


def test_a_heartbeat_timeout_marks_the_connection_failed_without_reading_model_output():
    """心跳只探测 IPC（`ping`）：超时把连接标死，不读模型内容也不伪造回合终态。"""
    from pet.harness_client import HarnessClient

    class SilentTransport:
        kind = "fake"
        started = True

        def __init__(self):
            self.writes: list = []
            self.closed = False

        def write(self, frame) -> None:
            self.writes.append(frame)

        def close(self) -> None:
            self.closed = True

        def close_reason(self) -> str:
            return ""

    transport = SilentTransport()
    client = HarnessClient(transport, heartbeat_interval=0.01, heartbeat_timeout=0.05)
    started = time.monotonic()
    client._heartbeat_loop(0.01, 0.05)  # noqa: SLF001 - 单线程驱动一次心跳判定
    elapsed = time.monotonic() - started

    assert elapsed < 2.0, elapsed
    assert isinstance(client.failure, HarnessTransportClosed), client.failure
    assert "3 heartbeats" in str(client.failure)
    assert transport.closed is True
    assert len(transport.writes) == 3
    for frame in transport.writes:
        ping = json.loads(frame.decode("utf-8"))
        assert ping["method"] == "ping", ping
        assert ping["params"] == {"nonce": "heartbeat"}, ping


def test_a_finished_turn_stays_quiet_instead_of_turning_into_a_timeout():
    """正常空闲（回合已落终态）：终态优先，事后也不许改判成超时。"""
    clock = Clock()
    client = _started_client()
    cancels = []
    client._request = lambda method, params, timeout=None: cancels.append(method)
    client._on_event(_durable_frame(_user_intent(SECOND, 1)))
    client._on_event(_durable_frame(
        _terminal(SECOND, 2, "completed", [{"code": "completed_verified"}])))
    turn = _turn(client, clock=clock)

    view = turn.wait()
    assert view.terminal_state == "completed"

    clock.advance(24 * 3600.0)
    assert turn.wait(timeout=1.0).terminal_state == "completed"
    assert cancels == []


def test_the_default_turn_wait_has_no_wall_or_idle_timeout():
    """产品默认不设墙钟、不设空闲档：`HarnessTurn.terminal_timeout` 默认 `None`。"""
    turn = session_mod.HarnessTurn(_started_client(), _identity(), submission=None)
    assert turn.terminal_timeout is None
    assert not hasattr(watchdog_mod, "TERMINAL_IDLE_TIMEOUT")
    assert not hasattr(watchdog_mod, "TERMINAL_WALL_LIMIT")


def test_a_slow_heartbeat_reply_is_tolerated_before_the_connection_is_called_dead():
    """重负载下 ping 排队十几秒是常事：连续错过上限次才判死，单次超时不许砍回合。"""
    client = _started_client()
    client.heartbeat_interval = 0.001
    calls = []

    def fake_request(method, params, timeout=None):
        calls.append(method)
        if len(calls) < 3:
            raise HarnessTimeout("ping slow")
        client._closed.set()
        return {"kind": "ping"}

    client._request = fake_request
    client._heartbeat_loop(0.001, 0.05)
    assert client.failure is None
    assert len(calls) == 3


def test_consecutive_missed_heartbeats_fail_the_connection_with_the_count():
    client = _started_client()
    calls = []

    def fake_request(method, params, timeout=None):
        calls.append(method)
        raise HarnessTimeout("ping slow")

    client._request = fake_request
    client._heartbeat_loop(0.001, 0.05)
    assert isinstance(client.failure, HarnessTransportClosed)
    assert "3 heartbeats" in str(client.failure)
    assert len(calls) == 3
