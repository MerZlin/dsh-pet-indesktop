# -*- coding: utf-8 -*-
"""回执结算的落盘在**工作线程**上完成，GUI 线程只应用"已经落盘"的事实。

这一族钉住四件事：

1. 结算的 `fsync` 不跑在 GUI 线程上（慢盘下 GUI 心跳照常）；
2. GUI 不许先宣称"已 ack"再写盘——写盘那一刻，内存里那几条回执仍然是待投；
3. 写盘失败保留可恢复状态（内存与磁盘都还有那一条），并且**说得出来**；
4. 结算只落一次：已经 ack 的那条不会被后来的写重新写回磁盘或内存。

替身只放在既有注入面（`store._atomic_write` 的失败/延迟注入、`receipt_lease` 的连接面），
不新增产品开关。
"""

import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QTimer

from pet.scheduler import model, timeline
from pet.scheduler.harness_receipts import publication
from pet.scheduler.service import SchedulerService
from tests.scheduler_harness import FakeDelivery
from tests.test_scheduler_host_operations import qtbot as qtbot

NOW = datetime(2031, 1, 1, tzinfo=timezone.utc)


class Endpoint:
    """连接替身的唯一一份（与 `test_scheduler_capacity_recovery` 同一形状）。"""

    def __init__(self, owner, trace, epoch=1):
        self.instance_id = f"instance:{epoch}"
        self.instance_epoch = epoch
        self.hello = SimpleNamespace(instance_facts=SimpleNamespace(
            profile_id=owner["profile_id"], backend_id=owner["backend_id"], store_root=owner["store_id"],
        ))
        self.trace = trace
        self.outcome = "accepted"
        self.capacity = True
        self.stale = False
        self.delay_s = 0.0

    def call(self, method, body):
        if self.delay_s:
            time.sleep(self.delay_s)
        if method == "scheduleHost.maintainProjection":
            self.trace.append(("maintain", self.instance_epoch))
            if self.capacity:
                self.outcome = "accepted"
            return {"kind": "scheduleProjectionCapacity", **body,
                    "instanceEpoch": self.instance_epoch - int(self.stale),
                    "capacity": {"generation": 1, "receiptSlots": int(self.capacity), "bindingSlots": 1}}
        assert method == "scheduleHost.publishReceipt"
        receipt = body["receipt"]
        self.trace.append((receipt["taskId"], receipt["phase"]))
        if self.outcome == "offline":
            raise OSError("remote disconnected")
        return {"kind": "scheduleReceipt", "outcome": self.outcome}


def _task(root, task_id, *, kind=timeline.KIND_EVERY):
    return {"task_id": task_id, "kind": kind, "state": model.STATE_ENABLED,
            "host_owner": {"store_id": str(root), "profile_id": "profile:test", "backend_id": "backend:test",
                           "product_id": "product:test", "workspace_id": "workspace:test"},
            "host_source": {"session_id": "session:test", "branch_id": "branch:test", "turn_id": "turn:test",
                            "operation_id": "op:test"}, "host_receipt_token": f"token:{task_id}"}


def _item(task, phase="occurrence", key="once"):
    return publication(task, phase, NOW, key=key if phase == "occurrence" else "")


@pytest.fixture
def lane(qtbot, tmp_path):
    endpoints = {}
    trace = []
    delivery = FakeDelivery()

    @contextmanager
    def lease(task):
        active = endpoints.get(task["host_owner"]["store_id"])
        if active is None:
            raise OSError("owner disconnected")
        yield active

    service = SchedulerService(config_dir=tmp_path, instance_id="", delivery=delivery,
                               presence_provider=delivery.presence, enabled_provider=lambda: True,
                               receipt_lease=lease, clock=lambda: NOW)
    service._started = True

    def seed(tasks, items=(), *, legacy=False):
        service._tasks = list(tasks)
        assert service._save_tasks()
        service._state["receipt_outbox"] = {item["receipt"]["sourceEventId"]: item for item in items}
        if legacy:
            service._state["receipt_projection_full"] = True
        assert service._store.save_state(service._state, fsync=True)

    def connect(task, epoch=1):
        owner = task["host_owner"]
        client = Endpoint(owner, trace, epoch)
        endpoints[owner["store_id"]] = client
        return client

    def kick(client=None):
        service.publish_receipts(client)
        qtbot.waitUntil(lambda: not service._receipt_publisher._running)

    return SimpleNamespace(service=service, disk=service._store, endpoints=endpoints, trace=trace,
                           delivery=delivery, seed=seed, connect=connect, kick=kick, root=tmp_path)


def _writes(lane, monkeypatch, *, delay_s=0.0, fail=None):
    """记录每一次 `_atomic_write` 的线程与内容；可选延迟（慢盘）与失败注入。"""
    recorded = []
    original = lane.disk._atomic_write

    def write(path, content, **kwargs):
        recorded.append({"path": path, "content": content, "thread": threading.get_ident(),
                         "fsync": kwargs.get("fsync")})
        if delay_s:
            time.sleep(delay_s)
        if fail is not None and fail(path, content):
            raise OSError("disk unavailable")
        return original(path, content, **kwargs)

    monkeypatch.setattr(lane.disk, "_atomic_write", write)
    return recorded


def test_settlement_persistence_never_runs_on_the_gui_thread(lane, monkeypatch):
    task = _task(lane.root / "a", "a")
    client = lane.connect(task)
    lane.seed([task], [_item(task)])
    recorded = _writes(lane, monkeypatch)
    gui_ident = threading.get_ident()
    lane.kick(client)
    assert recorded, "这一轮结算必须真的写过盘"
    assert [row for row in recorded if row["thread"] == gui_ident] == []
    # 搬出 GUI 线程不等于降低强度：结算的每一次写仍然是 fsync。
    assert all(row["fsync"] is True for row in recorded)
    assert not lane.disk.load_state().value.get("receipt_outbox")
    assert lane.service.receipt_delivery_facts()["pending"] == 0


def test_gui_heartbeat_keeps_beating_while_the_disk_is_slow(lane, qtbot, monkeypatch):
    task = _task(lane.root / "a", "a")
    client = lane.connect(task)
    lane.seed([task], [_item(task)])
    _writes(lane, monkeypatch, delay_s=0.30)
    beats = []
    timer = QTimer()
    timer.setInterval(10)
    timer.timeout.connect(lambda: beats.append(time.perf_counter()))
    timer.start()
    try:
        started = time.perf_counter()
        lane.kick(client)
        elapsed = time.perf_counter() - started
    finally:
        timer.stop()
    assert elapsed >= 0.30, "这一轮必须真的碰上慢盘"
    assert len(beats) >= 3
    gaps = [later - earlier for earlier, later in zip(beats, beats[1:])]
    assert max(gaps) < 0.15, f"GUI 线程在慢盘结算期间被卡住了 {max(gaps):.3f}s"


def test_legacy_migration_waits_for_disk_while_gui_keeps_beating(lane, qtbot, monkeypatch):
    task = _task(lane.root / "a", "a")
    client = lane.connect(task)
    lane.seed([task], [_item(task)], legacy=True)
    entered, release = threading.Event(), threading.Event()
    original = lane.disk._atomic_write
    writes = []

    def gated_write(path, content, *, fsync):
        writes.append((threading.get_ident(), fsync))
        if not entered.is_set():
            entered.set()
            if not release.wait(3):
                raise OSError("GUI did not release migration")
        return original(path, content, fsync=fsync)

    monkeypatch.setattr(lane.disk, "_atomic_write", gated_write)
    beats = []
    timer = QTimer()
    timer.timeout.connect(lambda: beats.append(time.perf_counter()) if entered.is_set() else None)
    timer.start(10)
    try:
        lane.service.publish_receipts(client)
        qtbot.waitUntil(lambda: len(beats) >= 3)
        (ident, sync), = writes
        assert sync and ident != threading.get_ident()
        assert not lane.trace, "归属持久化之前不能投递、消耗归属证据"
        assert lane.service._state["receipt_projection_full"] is True
        assert lane.disk.peek_state().value["receipt_projection_full"] is True
        assert lane.service.receipt_delivery_facts()["pending"] == 1
    finally:
        timer.stop()
        release.set()
        qtbot.waitUntil(lambda: not lane.service._receipt_publisher._running)
    assert lane.trace == [("a", "occurrence"), ("maintain", 1)]
    assert lane.service.receipt_delivery_facts()["pending"] == 0
    for state in (lane.service._state, lane.disk.peek_state().value):
        assert not state.get("receipt_outbox") and not state.get("receipt_projection_full")
    assert all(ident != threading.get_ident() and sync for ident, sync in writes)


def test_no_inline_migration_when_worker_cannot_start(lane, monkeypatch):
    task = _task(lane.root / "a", "a")
    client = lane.connect(task)
    lane.seed([task], [_item(task)], legacy=True)
    writes = _writes(lane, monkeypatch)

    def unavailable(name, target):
        raise RuntimeError("no worker")

    with monkeypatch.context() as patch:
        patch.setattr(lane.service._receipt_outbox.settlements, "_spawn", unavailable)
        lane.kick(client)
    assert not writes and not lane.trace
    assert lane.service._state["receipt_projection_full"] is True
    assert lane.disk.peek_state().value["receipt_projection_full"] is True
    lane.kick(client)
    assert lane.service.receipt_delivery_facts()["pending"] == 0


def test_failed_settlement_audits_off_gui(lane, qtbot, monkeypatch):
    task = _task(lane.root / "a", "a")
    client = lane.connect(task)
    lane.seed([task], [_item(task)])
    _writes(lane, monkeypatch, fail=lambda path, content: True)
    original = lane.disk.append_audit
    writes = []

    def audit(line):
        saved = original(line)
        writes.append((threading.get_ident(), saved))
        return saved

    monkeypatch.setattr(lane.disk, "append_audit", audit)
    lane.kick(client)
    qtbot.waitUntil(lambda: bool(writes))
    ident, saved = writes[0]
    assert saved and ident != threading.get_ident()
    assert lane.disk.read_audit_tail()[-1]["code"] == "receipt_write_failed"


def test_a_receipt_is_not_reported_delivered_before_its_ack_is_durable(lane, monkeypatch):
    task = _task(lane.root / "a", "a")
    client = lane.connect(task)
    lane.seed([task], [_item(task)])
    token = _item(task)["receipt"]["sourceEventId"]
    observed = []
    original = lane.disk._atomic_write

    def watch(path, content, **kwargs):
        if path == lane.disk.state_path and token not in content:
            observed.append(lane.service.receipt_delivery_facts()["pending"])
        return original(path, content, **kwargs)

    monkeypatch.setattr(lane.disk, "_atomic_write", watch)
    lane.kick(client)
    assert observed, "这一轮必须真的写过一次「去掉待投项」的状态"
    assert observed == [1], "写盘那一刻 GUI 已经在说「没有待投回执」了（先宣称、后写盘）"
    assert lane.service.receipt_delivery_facts()["pending"] == 0
    assert not lane.disk.load_state().value.get("receipt_outbox")


def test_failed_settlement_write_keeps_the_receipt_and_says_so(lane, monkeypatch):
    task = _task(lane.root / "a", "a")
    client = lane.connect(task)
    lane.seed([task], [_item(task)])
    token = _item(task)["receipt"]["sourceEventId"]
    recorded = _writes(lane, monkeypatch,
                       fail=lambda path, content: path == lane.disk.state_path and token not in content)
    lane.kick(client)
    assert recorded
    assert lane.service.receipt_delivery_facts()["pending"] == 1
    assert lane.service._receipt_outbox.write_failed
    assert len(lane.disk.load_state().value["receipt_outbox"]) == 1
    assert lane.delivery.total() >= 1, "写盘失败必须有一次看得见的说法"
    monkeypatch.undo()
    lane.kick(client)
    assert lane.service.receipt_delivery_facts()["pending"] == 0
    assert not lane.service._receipt_outbox.write_failed
    assert not lane.disk.load_state().value.get("receipt_outbox")


def test_settled_receipts_are_never_written_back(lane, qtbot, monkeypatch):
    task = _task(lane.root / "a", "a")
    client = lane.connect(task)
    items = [_item(task, key=str(index)) for index in range(3)]
    lane.seed([task], items)
    recorded = _writes(lane, monkeypatch, delay_s=0.03)
    client.delay_s = 0.03
    lane.service.publish_receipts(client)
    lane.service.publish_receipts(client)  # 第一次结算还在飞，第二次照常受理
    qtbot.waitUntil(lambda: not lane.service._receipt_publisher._running
                    and lane.service.receipt_delivery_facts()["pending"] == 0)
    state_writes = [row["content"] for row in recorded if row["path"] == lane.disk.state_path]
    for item in items:
        token = item["receipt"]["sourceEventId"]
        present = [token in content for content in state_writes]
        assert present[-1] is False, "ack 之后的状态文件里不应该还有这一条"
        assert present == sorted(present, reverse=True), "已经 ack 的回执被后来的写重新写回磁盘了"
    tasks = lane.disk.load_tasks().value
    assert not [row for row in tasks if row.get("receipt_outbox")]
    assert lane.service.receipt_delivery_facts()["pending"] == 0


def test_stop_never_writes_a_settled_receipt_back_into_the_state(lane, qtbot, monkeypatch):
    """停用/退出与在飞结算撞上时：既不许把已 ack 的写回去，也不许把它当成没写。

    时间窗用一个确定的办法钉住——测试线程先占住那把写锁，结算线程就停在"要写"之前。
    这一拍里 `stop()` 只允许有两种结局：等到了（写一次一致的状态）或等不到（**不写**）。
    两种结局都不许让盘上退回到"还有这条回执"。
    """
    task = _task(lane.root / "a", "a")
    client = lane.connect(task)
    task["receipt_outbox"] = [_item(task, "created"), _item(task, "cancelled")]
    lane.seed([task], [_item(task)])
    token = task["receipt_outbox"][1]["receipt"]["sourceEventId"]
    _writes(lane, monkeypatch, delay_s=0.01)
    held = lane.disk.write_transaction()
    held.__enter__()
    try:
        lane.service.publish_receipts(client)
        deadline = time.monotonic() + 2.0
        while not lane.service._receipt_outbox.settlements.busy() and time.monotonic() < deadline:
            time.sleep(0.005)
        assert lane.service._receipt_outbox.settlements.busy()
        lane.service.stop(cause="scheduler_disabled")
        assert token in [row["receipt"]["sourceEventId"] for row in lane.disk.load_tasks().value[0]["receipt_outbox"]]
    finally:
        held.__exit__(None, None, None)
    qtbot.waitUntil(lambda: not lane.service._receipt_publisher._running
                    and lane.service.receipt_delivery_facts()["pending"] == 0)
    assert token not in lane.disk.load_state().value.get("receipt_outbox", {})
    assert not [row for row in lane.disk.load_tasks().value if row.get("receipt_outbox")]
