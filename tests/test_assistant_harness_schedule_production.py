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
from pet.assistant.panel import AssistantPanel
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


@pytest.fixture
def product(qtbot, tmp_path, monkeypatch):
    monkeypatch.delenv(harness_session.ENGINE_ENV, raising=False)
    with ExitStack() as close:
        close.callback(_default_agent_write_root_cached.cache_clear)
        close.enter_context(isolated(tmp_path))
        _default_agent_write_root_cached.cache_clear()
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        config = Config(base=tmp_path / "config")
        config.set("chat_agent_write_root", str(workspace))
        shell = SchedulerAssembly()
        shell.config = config
        shell.win = QWidget()
        shell.win.show()
        shell.assemble_scheduler()
        close.callback(runtime.clear_service)
        close.callback(shell.win.close)

        def stop():
            if (service := shell.scheduler_service) is not None:
                qtbot.waitUntil(lambda: not service._receipt_publisher._running)
                service.stop()

        def panel_for(script=None, *, transport="pipe"):
            if transport == "pipe" and os.name != "nt":
                pytest.skip("Windows named pipe")
            if script is not None:
                config.set("assistant_harness_script", str(write_script(tmp_path, script)))
            if transport == "stdio":
                config.set("assistant_harness_engine", "stdio")
            assert config.save()
            panel = AssistantPanel(config, service=_FakeService())
            close.callback(_pump_deferred)
            close.callback(lambda: panel.deleteLater() if isValid(panel) else None)
            close.callback(harness_lane.close_lane, panel)
            panel.show()
            return panel

        close.callback(stop)
        yield shell, panel_for, store.SchedulerStore(config.dir)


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


@pytest.mark.parametrize("transport", ["pipe", "stdio"])
def test_default_panel_creates_and_lists_via_product_scheduler(product, qtbot, transport):
    shell, panel_for, disk = product
    panel = panel_for([_create(), _tools(("schedule.list", {})), _DONE], transport=transport)
    lane = _send(panel, "Remind me to drink water, then list reminders.")
    assert lane._assistant.transport == transport
    client = lane._assistant.client()
    assert "scheduleHost.v1" in client.hello.features_accepted
    card = _card(qtbot)
    assert "开启定时服务并安排本条" in card.body.toPlainText()
    assert shell.scheduler_service is not None and not shell.scheduler_service.started
    started = perf_counter()
    _click(card)
    view = _idle(panel, qtbot)
    print(f"{transport} click-to-terminal {(perf_counter() - started) * 1000:.1f} ms")
    for _ in range(100):
        if len(disk.load_tasks().value) == 1:
            break
        sleep(0.05)
    task, = disk.load_tasks().value
    qtbot.waitUntil(lambda: not disk.load_tasks().value[0].get("receipt_outbox"))
    assert task["action"]["text"] == "water"
    assert task["host_source"]["turn_id"] == view.turn_id
    workspace = task["host_owner"]["workspace_id"]
    assert workspace == client.hello.instance_facts.workspace_id
    assert _rows(shell.config, "SELECT phase, workspace_id FROM schedule_receipt") == [("created", workspace)]
    assert {row.tool_name: row.outcome for row in view.tools} == {
        "schedule.create": "succeeded", "schedule.list": "succeeded",
    }
    assert shell.scheduler_service.started


def test_shared_stdio_panels_take_turns_and_cancel_with_real_source(product, qtbot):
    shell, panel_for, disk = product
    a = panel_for([_create(), _DONE], transport="stdio")
    b = panel_for(transport="stdio")
    shared = _connect(a)
    assert shared is _connect(b)
    _, card = _claim(a, qtbot, "Remind me to drink water.")
    _send(b, "Do not steal the other panel's confirmation.")
    assert not b._busy
    assert QApplication.activeModalWidget() is card
    _click(card)
    created = _idle(a, qtbot)
    for _ in range(100):
        if len(disk.load_tasks().value) == 1:
            break
        sleep(0.05)
    task, = disk.load_tasks().value
    assert task["host_source"]["turn_id"] == created.turn_id
    _connect(a).close()
    shell.config.set("assistant_harness_script", str(write_script(disk.dir.parent, [
        _tools(("schedule.cancel", {"taskId": task["task_id"]})), _DONE,
    ])))
    assert shell.config.save()
    # The new script is a launch fact of the restarted client, not a mutation of its protocol.
    for panel in (a, b):
        assistant = harness_lane.lane_for(panel).assistant()
        assistant.script = shell.config.get("assistant_harness_script")
    _, card = _claim(b, qtbot, "Cancel the reminder.")
    _click(card)
    cancelled = _idle(b, qtbot)
    current, = disk.load_tasks().value
    assert current["state"] == model.STATE_CANCELLED
    assert current["host_cancel_source"]["turn_id"] == cancelled.turn_id != created.turn_id
    assert _connect(a) is _connect(b) and _connect(a) is not shared
    qtbot.waitUntil(lambda: not disk.load_tasks().value[0].get("receipt_outbox"))
    assert _rows(shell.config, "SELECT phase FROM schedule_receipt ORDER BY phase") == [("cancelled",), ("created",)]


@pytest.mark.parametrize("edge", ["hide", "stop", "destroy", "disconnect", "close"])
def test_schedule_card_tracks_product_lifecycle(product, qtbot, edge):
    shell, panel_for, disk = product
    panel = panel_for([_create(), _DONE], transport="stdio")
    lane, card = _claim(panel, qtbot, "Remind me to drink water.")
    if edge == "hide":
        panel.hide()
        assert not panel.isVisible() and shell.win.isVisible()
        assert QApplication.activeModalWidget() is card
        _click(card)
        _idle(panel, qtbot)
        assert len(disk.load_tasks().value) == 1
        return
    if edge == "stop":
        assert lane.cancel()
    elif edge == "disconnect":
        lane.turn.client.close()
        qtbot.waitUntil(lambda: lane.fault is not None)
    elif edge == "destroy":
        panel.deleteLater()
        QCoreApplication.sendPostedEvents(panel, QEvent.Type.DeferredDelete)
        assert not isValid(panel)
    else:
        panel.close()
        assert panel.close_confirm.isVisible()
        QTest.mouseClick(panel.close_confirm.confirm_button, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: not isinstance(QApplication.activeModalWidget(), ScheduleConfirmDialog))
    assert not disk.load_tasks().value
    assert not shell.config.get("scheduler_enabled")


def test_a_submission_that_never_claims_the_connection_retires_its_binding_once(
        product, qtbot, monkeypatch):
    """attach 失败时不许留下 schedule 绑定，也不许累计（P1-03 现行 GUI 绑定语义）。

    终审 P1-03 把 submit_turn/attach 移出 GUI 后，`bind_schedule_binding` 只在
    submit_turn 成功返回 Turn 之后于 GUI 线程建立；attach 抛错时没有 Turn 交回，
    因而没有可退役的绑定。这里保留原有安全断言：反复失败零 `_Binding` 子对象、
    零 retire 调用、零任务落盘。已绑定回合的 claim 失败退役一次由下一条覆盖。
    """
    from pet.harness_client import HarnessRpcError

    shell, panel_for, disk = product
    panel = panel_for([_create(), _DONE])
    retired = []
    original = _Bridge.retire

    def recording_retire(bridge, binding):
        retired.append(binding)
        return original(bridge, binding)

    def refuse_attach(assistant, client, identity):
        raise HarnessRpcError(-32042, "not_attached", "test refuses the attach")

    monkeypatch.setattr(_Bridge, "retire", recording_retire)
    monkeypatch.setattr(harness_session.HarnessAssistant, "_attach_once", refuse_attach)
    for _round_index in range(3):
        _send(panel, "Remind me to drink water.")
        qtbot.waitUntil(lambda: not panel._busy)
        _pump_deferred()
        assert retired == [], retired
        assert not [child for child in panel.children() if isinstance(child, _Binding)], \
            "反复提交失败不许累积绑定"
    assert not disk.load_tasks().value


def test_a_claim_that_fails_retires_the_binding_without_the_caller_closing(
        product, qtbot, monkeypatch):
    """占连接这一步失败也是绑定的终点：`submit()` 自己退役，不等调用方 `close()`。

    管道拓扑下 claim 第一次发生在 `submit()` 里，所以只要它抛，就必须当场退役。这里把
    `close()` 换成空操作来代表"不关回合的调用方"（此时 `_claimed` 为假，`close()` 除了
    退役本来什么都不做），于是这条用例只量 `submit()` 自己的保证。
    """
    shell, panel_for, disk = product
    panel = panel_for([_create(), _DONE])
    retired = []
    original = _Bridge.retire

    def recording_retire(bridge, binding):
        retired.append(binding)
        return original(bridge, binding)

    def refuse_claim(turn):
        raise harness_session.HarnessUnavailable("test refuses the shared connection")

    monkeypatch.setattr(_Bridge, "retire", recording_retire)
    monkeypatch.setattr(harness_session.HarnessTurn, "_claim_connection", refuse_claim)
    monkeypatch.setattr(harness_session.HarnessTurn, "close", lambda turn: None)
    _send(panel, "Remind me to drink water.")
    qtbot.waitUntil(lambda: not panel._busy)
    _pump_deferred()
    assert len(retired) == 1, retired
    assert not isValid(retired[0]), "绑定必须由 GUI 真的删掉"
    assert not [child for child in panel.children() if isinstance(child, _Binding)], \
        "claim 失败不许留下绑定"
    assert not disk.load_tasks().value


@pytest.mark.parametrize("phase", ["read", "archive", "enable", "commit"])
def test_reader_disconnect_at_final_confirmation_barrier(product, qtbot, monkeypatch, phase):
    shell, panel_for, disk = product
    panel = panel_for([_create(), _DONE], transport="stdio")
    lane, card = _claim(panel, qtbot, "Remind me to drink water.")
    client = lane.turn.client
    ops = shell._schedule_host_operations
    entered, release, drained = Event(), Event(), Event()
    order = []
    from pet.scheduler import host_operations

    targets = {
        "read": (ops, "_document"),
        "archive": (ops, "_archive_lookup"),
        "enable": (host_operations, "set_scheduler_enabled"),
        "commit": (store.SchedulerStore, "commit_create"),
    }
    target, name = targets[phase]
    original = getattr(target, name)

    def hold(*args, **kwargs):
        entered.set()
        assert release.wait(10)
        return original(*args, **kwargs)

    monkeypatch.setattr(target, name, hold)
    fail_and_close = client._fail_and_close_transport

    def reader_drained(error):
        fail_and_close(error)
        if current_thread() is client._reader:
            drained.set()

    monkeypatch.setattr(client, "_fail_and_close_transport", reader_drained)

    def disconnect():
        try:
            if entered.wait(10):
                client.transport.close()
                order.append(drained.wait(5))
        finally:
            release.set()

    worker = Thread(target=disconnect)
    worker.start()
    try:
        _click(card)
        qtbot.waitUntil(lambda: ops._pending is None)
    finally:
        release.set()
        worker.join(12)
    assert not worker.is_alive()
    assert entered.is_set() and order == [True], "reader must drain while GUI I/O is held"
    qtbot.waitUntil(lambda: lane.fault is not None)
    assert QApplication.activeModalWidget() is None
    committed = phase in {"enable", "commit"}
    assert len(disk.load_tasks().value) == int(committed)
    assert bool(shell.config.persisted_get("scheduler_enabled")) is committed


def _keep_running(config):
    config.set("assistant_keep_running_on_close", True)
    assert config.save()
    assert config.get("assistant_keep_running_on_close") is True


def _confirm_close(panel):
    """真的点「关窗」再点确认条上那颗键（不是替面板调 `lane.close()`）。"""
    panel.close()
    assert panel.close_confirm.isVisible()
    QTest.mouseClick(panel.close_confirm.confirm_button, Qt.MouseButton.LeftButton)


@pytest.mark.parametrize("transport", ["pipe", "stdio"])
def test_confirmed_keep_running_close_withdraws_the_pending_schedule_card(product, qtbot, transport):
    """确认「关窗继续跑」之后，屏上那张 schedule 确认卡要跟着这一轮一起撤。

    只撤**授权**：回合照跑、共享连接的占用不还、卡不发出去、盘上什么都不落。
    """
    shell, panel_for, disk = product
    panel = panel_for([_create(), _DONE], transport=transport)
    _keep_running(shell.config)
    lane, card = _claim(panel, qtbot, "Remind me to drink water.")
    turn, client = lane.turn, _connect(panel)
    _confirm_close(panel)
    qtbot.waitUntil(lambda: not isinstance(QApplication.activeModalWidget(), ScheduleConfirmDialog))
    assert QApplication.activeModalWidget() is not card
    assert not panel.isVisible()
    # 回合还在跑：没 stop、没 detach、共享连接仍归这一轮
    assert lane.turn is turn and not turn.terminal and turn._claimed
    assert client.failure is None and not client._closed.is_set()
    assert not disk.load_tasks().value and not shell.config.get("scheduler_enabled")


def test_schedule_frame_arriving_after_confirmed_close_is_neither_carded_nor_submitted(
        product, qtbot, monkeypatch):
    """关窗之后才到的**定向** schedule 帧：不挂卡、不提交。

    帧由真实 H 生成，只在传输接缝上压住、确认关窗之后再放行——不是手搓一条
    `scheduleHost.request`，也不是把整条应答路径换掉。
    """
    shell, panel_for, disk = product
    panel = panel_for([_create(), _DONE], transport="stdio")
    _keep_running(shell.config)
    client = _connect(panel)
    held = []
    dispatch = client._dispatch

    def hold(frame):
        if frame.get("method") == REQUEST_METHOD:
            held.append(frame)
            return
        dispatch(frame)

    monkeypatch.setattr(client, "_dispatch", hold)
    lane = _send(panel, "Remind me to drink water.")
    qtbot.waitUntil(lambda: bool(held))
    assert held[0]["params"]["verb"] == "create" and QApplication.activeModalWidget() is None
    _confirm_close(panel)
    assert not panel.isVisible()
    monkeypatch.setattr(client, "_dispatch", dispatch)
    for frame in held:
        client._dispatch(frame)
    # 通道当场就把它挡在外面（不是"卡还没画出来"）：关窗撤权之后连活动请求都不留
    assert client._schedule_host._active == {}
    QCoreApplication.processEvents()
    assert QApplication.activeModalWidget() is None
    assert not disk.load_tasks().value and not shell.config.get("scheduler_enabled")
    assert _rows(shell.config, "SELECT phase FROM schedule_receipt") == []
    assert lane.turn is not None and not lane.turn.terminal


def test_destroyed_panel_before_late_schedule_and_turn_terminal(product, qtbot, monkeypatch):
    shell, panel_for, disk = product
    panel = panel_for([_create(), _DONE], transport="stdio")
    client = _connect(panel)
    held = []
    dispatch = client._dispatch

    def hold(frame):
        if frame.get("method") == REQUEST_METHOD:
            held.append(frame)
        else:
            dispatch(frame)

    monkeypatch.setattr(client, "_dispatch", hold)
    lane = _send(panel, "Remind me to drink water.")
    qtbot.waitUntil(lambda: bool(held))
    turn = lane.turn
    binding = turn._schedule_binding
    assert isValid(binding)
    panel.deleteLater()
    QCoreApplication.sendPostedEvents(panel, QEvent.Type.DeferredDelete)
    assert not isValid(panel) and not isValid(binding)
    for frame in held:
        dispatch(frame)
    assert not client._schedule_host._active
    client.cancel(turn.identity, turn_id=turn.harness_turn_id)
    qtbot.waitUntil(lambda: not turn._thread.is_alive())
    assert turn.error is None
    assert turn.terminal
    assert QApplication.activeModalWidget() is None
    assert not disk.load_tasks().value and not shell.config.get("scheduler_enabled")


def test_reconnect_verifies_uncertain_ack_without_a_second_card(product, qtbot, monkeypatch, caplog):
    from pet.scheduler.harness_receipts import ReceiptPublisher

    # Isolate the independent outbox ACK, which legitimately rewrites the task file.
    monkeypatch.setattr(ReceiptPublisher, "kick", lambda self, client=None: None)
    shell, panel_for, disk = product
    panel = panel_for([_create(), _DONE], transport="stdio")
    replies = Event()
    threads = []
    original = HarnessClient.respond_schedule_host

    def disconnect_before_ack(client, request, receipt):
        threads.append((current_thread().name, client._reader.name))
        assert receipt["status"] == "created"
        client.close()
        replies.set()
        raise HarnessTransportClosed("test detaches after product commit")

    monkeypatch.setattr(HarnessClient, "respond_schedule_host", disconnect_before_ack)
    lane, card = _claim(panel, qtbot, "Remind me to drink water.")
    before = lane.turn.client
    event_args = (lane.turn.identity.session_id,)
    _click(card)
    qtbot.waitUntil(replies.is_set)
    qtbot.waitUntil(lambda: lane.fault is not None)
    for _ in range(100):
        if len(disk.load_tasks().value) == 1:
            break
        sleep(0.05)
    task, = disk.load_tasks().value
    monkeypatch.setattr(HarnessClient, "respond_schedule_host", original)
    caplog.set_level("INFO", logger="pet.assistant.harness_schedule_host")
    files = (disk.tasks_path, shell.config.path)
    saved = tuple(path.read_bytes() for path in files)
    events_sql = "SELECT envelope FROM events WHERE session_id=? ORDER BY row_id"
    events = _rows(shell.config, events_sql, event_args)
    after = lane.assistant().client()
    assert (after.instance_id, after.instance_epoch) != (before.instance_id, before.instance_epoch)
    qtbot.waitUntil(lambda: "created / scheduled" in caplog.text)
    assert tuple(path.read_bytes() for path in files) == saved
    assert _rows(shell.config, events_sql, event_args) == events
    assert threads == [("assistant-schedule-reply", "harness-client-reader")]
    assert disk.load_tasks().value[0]["task_id"] == task["task_id"]
    assert QApplication.activeModalWidget() is None
    assert lane.fault is not None


@pytest.mark.parametrize("ack_first", [True, False], ids=["ack-first", "failure-first"])
def test_created_reply_write_failure_only_verifies_an_unknown_ack(product, qtbot, monkeypatch, ack_first):
    from pet.scheduler.harness_receipts import ReceiptPublisher

    monkeypatch.setattr(ReceiptPublisher, "kick", lambda self, client=None: None)
    shell, panel_for, disk = product
    panel = panel_for([_create(), _DONE], transport="stdio")
    lane, card = _claim(panel, qtbot, "Remind me to drink water.")
    before = lane.turn.client
    bridge = shell._schedule_host_bridge
    ops = shell._schedule_host_operations
    real_verify = ops.verify
    checks = []

    def verify(context, verb, args):
        checks.append(verb)
        return real_verify(context, verb, args)

    monkeypatch.setattr(ops, "verify", verify)
    seen, released, dispatched = _hold_the_ack(before, monkeypatch)
    real_write = before.transport.write_schedule
    writes = []

    def lose_write_receipt(frame, deadline, stop):
        writes.append(frame)
        real_write(frame, deadline, stop)
        assert seen.wait(10), "H did not ACK the created receipt"
        if ack_first:
            released.set()
            assert dispatched.wait(10)
        raise OSError("lost the local write receipt")

    monkeypatch.setattr(before.transport, "write_schedule", lose_write_receipt)
    try:
        _click(card)
        qtbot.waitUntil(lambda: before.failure is not None and _seats(bridge) == (0, 0))
        assert isinstance(before.failure.__cause__, OSError)
        released.set()
        assert dispatched.wait(10)
        qtbot.waitUntil(lambda: lane.fault is not None)
        assert not before.connection_usable and not before._pending
        assert len(writes) == len(disk.load_tasks().value) == 1
        after = lane.assistant().client()
        assert after is not before and after.connection_usable
        assert after.schedule_connection_generation > before.schedule_connection_generation
        if not ack_first:
            qtbot.waitUntil(lambda: checks == ["create"] and not bridge._unconfirmed)
        QCoreApplication.processEvents()
        assert checks == ([] if ack_first else ["create"])
        assert not bridge._unconfirmed
        assert len(writes) == len(disk.load_tasks().value) == 1
        assert QApplication.activeModalWidget() is None
    finally:
        released.set()


def test_unregistered_workspace_does_not_accept_a_memory_it_cannot_write(product, qtbot):
    _, panel_for, disk = product
    panel = panel_for([_create("unregistered workspace", action="remember"), _DONE], transport="stdio")
    _send(panel, "Remember this later.")
    view = _idle(panel, qtbot)
    assert any(row.tool_name == "schedule.create" and row.outcome != "succeeded" for row in view.tools)
    assert QApplication.activeModalWidget() is None and not disk.load_tasks().value


def test_default_panel_schedules_one_workspace_memory(product, qtbot):
    shell, panel_for, disk = product
    from pet.assistant.workspace_menu import save_workspace

    panel = panel_for([_create("the project uses olive ink", action="remember"), _DONE], transport="stdio")
    assert save_workspace(panel, shell.config.get("chat_agent_write_root")), panel.state_text()
    _, card = _claim(panel, qtbot, "In five minutes, remember the project uses olive ink.")
    assert "the project uses olive ink" in card.body.toPlainText()
    _click(card)
    _idle(panel, qtbot)
    for _ in range(100):
        if len(disk.load_tasks().value) == 1:
            break
        sleep(0.05)
    task, = disk.load_tasks().value
    assert task["action"]["class"] == model.ACTION_HARNESS_MEMORY
    service = shell.scheduler_service
    qtbot.waitUntil(lambda: not service._receipt_publisher._running)
    panel.hide()
    service._presence_provider = engine.Presence
    planned = timeline.next_planned_after(task, service._clock(), tz=service._tz)
    assert planned is not None
    service._clock = lambda: planned
    service.replan_now()
    qtbot.waitUntil(lambda: bool(service.runtime_of(task["task_id"])["last_end"]))
    assert service.runtime_of(task["task_id"])["last_end"]["status"] == "executed"
    assert _rows(shell.config, "SELECT scope_id,text FROM memory_entries") == [
        (task["host_owner"]["workspace_id"], "the project uses olive ink"),
    ]


@pytest.mark.parametrize("transport", ["pipe", "stdio"])
def test_schedule_receives_without_pump_and_deduplicates_with_queued_events(product, qtbot, monkeypatch, transport):
    from pet.assistant.harness_session import HarnessTurn

    _, panel_for, disk = product
    panel = panel_for([_create(), _DONE], transport=transport)
    client = _connect(panel)
    monkeypatch.setattr(HarnessTurn, "start", lambda turn: turn)
    client._queue.put_nowait(ProtocolNotice("pending unrelated event", {}))
    dispatch = client._dispatch
    duplicated = Event()

    def deliver(frame):
        if frame.get("method") == REQUEST_METHOD:
            params = frame["params"]
            stale = params["identity"] | {"instanceEpoch": client.instance_epoch - 1}
            dispatch(frame | {"params": params | {"identity": stale}})
            dispatch(frame)
            dispatch(frame)
            duplicated.set()
        else:
            dispatch(frame)

    monkeypatch.setattr(client, "_dispatch", deliver)
    lane, card = _claim(panel, qtbot, "Create a reminder without a consumer pump.")
    assert duplicated.is_set() and lane.turn._thread is None and client._queue.qsize() > 0
    _click(card)
    qtbot.waitUntil(lambda: lane.turn.terminal)
    assert len(disk.load_tasks().value) == 1
    assert QApplication.activeModalWidget() is None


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


@pytest.mark.parametrize("missing_binding", [False, True])
def test_goal_continuation_schedule_request_has_a_definite_receipt(product, qtbot, monkeypatch, missing_binding):
    from pet.assistant import harness_schedule_host
    from pet.assistant.goal_continue import submit
    from pet.assistant.goal_page import GoalCard

    shell, panel_for, disk = product
    panel = panel_for([_create(), _DONE], transport="stdio")
    client = _connect(panel)
    goal_id = client.call("goal.create", {
        "objective": "设置提醒", "confirmedBy": "user_clicked_continue_until_done", "mutationId": "create-schedule-goal",
        "acceptance": {"mode": "all", "criteria": [{
            "id": "manual", "kind": "manual", "statement": "确认提醒", "required": True,
            "independence": "user_attested", "evidence": {},
        }]},
    })["goalId"]
    goal = GoalCard.of(client.call("goal.read", {"goalId": goal_id}))
    receipts = []
    respond = client.respond_schedule_host

    def capture(request, receipt):
        accepted = respond(request, receipt)
        receipts.append((request.turn_id, receipt, accepted))
        return accepted

    monkeypatch.setattr(client, "respond_schedule_host", capture)
    if missing_binding:
        monkeypatch.setattr(harness_schedule_host, "assembly_for", lambda _config: None)
    ok, reason = submit(panel, SimpleNamespace(client=lambda: client), goal)
    assert ok, reason
    if not missing_binding:
        _click(_card(qtbot))
    view = _idle(panel, qtbot)
    task_rows = disk.load_tasks().value
    qtbot.waitUntil(lambda: bool(receipts))
    (turn_id, receipt, accepted), = receipts
    assert accepted and turn_id == view.turn_id
    if missing_binding:
        assert not task_rows
        assert receipt == {"status": "invalid", "code": "host_not_bound"}
        assert all(row.outcome != "outcome_unknown" for row in view.tools_all)
    else:
        assert receipt["status"] == "created"
        task, = task_rows
        assert task["host_source"]["turn_id"] == view.turn_id
        # scheduleHost.respond ACK 只到工具回执；schedule_receipt 由持久 outbox 投递落账后清空。
        qtbot.waitUntil(lambda: not disk.load_tasks().value[0].get("receipt_outbox"))
        assert _rows(shell.config, "SELECT phase FROM schedule_receipt") == [("created",)]
        assert {row.tool_name: row.outcome for row in view.tools_all}["schedule.create"] == "succeeded"

def test_a_workspace_less_connection_still_binds_the_schedule_host(product):
    """无工作区的会话照样要有宿主：它能落的只有 `scope=global` 的纯提醒。

    拒绝放在 HostOperations 的 `_parse`（`workspace_required`），不在这里整条弃权——
    整条弃权会让"提醒我十二点喝水"连确认卡都到不了。
    """
    from pet.assistant import harness_schedule_host

    _shell, panel_for, _disk = product
    panel = panel_for([_create()], transport="stdio")
    client = _connect(panel)
    lane = harness_lane.lane_for(panel)
    assistant = lane.assistant()
    facts = client.hello.instance_facts
    client.hello = replace(client.hello, instance_facts=replace(facts, workspace_id=""))

    class _Turn:
        pass

    turn = _Turn()
    turn.client = client
    turn.submission = SimpleNamespace(payload={"sourceKind": "ui", "intentKind": "user_message"})
    turn.context = SimpleNamespace(structured={})
    binding = harness_schedule_host.bind_turn(assistant, turn, write_allowed=True)
    try:
        assert isinstance(binding, _Binding), type(binding)
    finally:
        if binding is not None:
            binding.withdraw()
        client.hello = replace(client.hello, instance_facts=facts)


def test_a_budget_top_up_turn_can_bind_the_schedule_host(product):
    """追加预算那一轮也是续作：宿主能绑就绑，回执由真实 binding 给，不因缺原话直接弃权。"""
    from pet.assistant import harness_schedule_host

    _shell, panel_for, _disk = product
    panel = panel_for([_create()], transport="stdio")
    client = _connect(panel)
    lane = harness_lane.lane_for(panel)
    assistant = lane.assistant()
    class _Turn:
        pass

    turn = _Turn()
    turn.client = client
    turn.submission = SimpleNamespace(payload={
        "sourceKind": "ui",
        "intentKind": "user_message",
        "budgetTopUp": {"requests": 8, "wallClockMs": 600000,
                        "stoppedTurnId": "turn:spent", "requestedBy": "user"},
    })
    turn.context = SimpleNamespace(structured={})
    binding = harness_schedule_host.bind_turn(assistant, turn, write_allowed=True)
    try:
        assert isinstance(binding, _Binding), type(binding)
    finally:
        if binding is not None:
            binding.withdraw()
