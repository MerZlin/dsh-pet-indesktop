from contextlib import contextmanager
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from pet.scheduler import model, timeline
from pet.scheduler.harness_receipts import MAX_PENDING, publication
from pet.scheduler.service import SchedulerService
from tests.scheduler_harness import FakeDelivery
from tests.test_scheduler_host_operations import qtbot as qtbot

NOW = datetime(2031, 1, 1, tzinfo=timezone.utc)


class Endpoint:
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

    def call(self, method, body):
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

    def kick(client=None):
        service.publish_receipts(client)
        qtbot.waitUntil(lambda: not service._receipt_publisher._running)

    return SimpleNamespace(service=service, disk=service._store, endpoints=endpoints, trace=trace,
                           seed=seed, kick=kick, root=tmp_path)


def _connect(lane, task, epoch=1):
    owner = task["host_owner"]
    client = Endpoint(owner, lane.trace, epoch)
    lane.endpoints[owner["store_id"]] = client
    return client


def test_first_full_kick_maintains_then_drains(lane):
    task = _task(lane.root / "a", "a")
    current = _connect(lane, task)
    lane.seed([task], [_item(task)])
    current.outcome = "receipt_limit"
    lane.kick(current)
    assert lane.trace == [("a", "occurrence"), ("maintain", 1), ("a", "occurrence")]
    assert not lane.disk.load_state().value.get("receipt_outbox")
    assert not lane.service.receipt_delivery_facts()["projection_full"]


def test_only_bound_owner_can_clear_after_restart_and_instance_change(lane):
    a = _task(lane.root / "a", "a")
    b = _task(lane.root / "b", "b")
    first = _connect(lane, a)
    first.outcome = "receipt_limit"
    first.capacity = False
    lane.seed([a, b], [_item(a)])
    lane.kick(first)
    assert lane.disk.load_state().value["receipt_projection_full"]
    # The originating task and pending row may disappear independently of the full fact.
    lane.seed([b])
    lane.service.reload()
    lane.endpoints.clear()
    other = _connect(lane, b, 2)
    lane.trace.clear()
    lane.kick(other)
    assert lane.trace == []
    assert lane.service.receipt_delivery_facts()["projection_full"]
    assert not lane.service._receipt_outbox.creation_blocked(b)
    matching = _connect(lane, a, 3)
    matching.stale = True
    lane.kick(matching)
    assert lane.service._receipt_outbox.creation_blocked(a)
    matching.stale = False
    lane.kick(matching)
    assert lane.trace == [("maintain", 3), ("maintain", 3)]
    assert not lane.disk.load_state().value.get("receipt_projection_full")


@pytest.mark.parametrize("ambiguous", [False, True])
def test_legacy_full_migrates_from_persistent_pending_owners(lane, ambiguous):
    a = _task(lane.root / "a", "a")
    b = _task(lane.root / "b", "b")
    current = _connect(lane, a)
    if ambiguous:
        _connect(lane, b, 2)
    lane.seed([a, b], [_item(a), *([_item(b)] if ambiguous else [])], legacy=True)
    lane.service.reload()
    lane.kick(current)
    facts = lane.service.receipt_delivery_facts()
    assert facts["projection_full"] is ambiguous
    assert facts["projection_full_unattributed"] is ambiguous
    assert not lane.disk.load_state().value.get("receipt_outbox")
    lane.service.reload()
    lane.kick(current)
    assert lane.service.receipt_delivery_facts()["projection_full_unattributed"] is ambiguous
    assert lane.trace.count(("maintain", 1)) == int(not ambiguous)


def test_failed_clear_does_not_retry_and_refusal_remains_pending(lane, monkeypatch):
    a = _task(lane.root / "a", "a")
    client = _connect(lane, a)
    client.outcome = "receipt_limit"
    client.capacity = False
    lane.seed([a], [_item(a)])
    lane.kick(client)
    lane.trace.clear()
    write = lane.disk._atomic_write

    def fail_clear(path, content, **kwargs):
        if path == lane.disk.state_path and '"receipt_projection_full"' not in content:
            raise OSError("disk unavailable during clear")
        return write(path, content, **kwargs)

    monkeypatch.setattr(lane.disk, "_atomic_write", fail_clear)
    client.capacity = True
    lane.kick(client)
    assert lane.trace == [("a", "occurrence"), ("maintain", 1)]
    lane.service.reload()
    assert lane.service.receipt_delivery_facts()["projection_full"]
    assert len(lane.disk.load_state().value["receipt_outbox"]) == 1
    monkeypatch.setattr(lane.disk, "_atomic_write", write)
    client.outcome = "refused"
    client.capacity = False
    lane.kick(client)
    assert len(lane.disk.load_state().value["receipt_outbox"]) == 1
    assert lane.service.receipt_delivery_facts()["projection_full"]


@pytest.mark.parametrize("stopped", [False, True])
def test_global_priority_passes_and_stopped_revocations(lane, stopped):
    ordinary = _task(lane.root / "offline", "ordinary")
    cancel_a = _task(lane.root / "a", "cancel-a")
    cancel_b = _task(lane.root / "a", "cancel-b")
    once = _task(lane.root / "a", "once", kind=timeline.KIND_AFTER)
    other = _task(lane.root / "a", "other")
    _connect(lane, ordinary, 2).outcome = "offline"
    client = _connect(lane, cancel_a)
    for task in (cancel_a, cancel_b):
        task["receipt_outbox"] = [_item(task, "created"), _item(task, "cancelled")]
    for task in (once, other):
        task["receipt_outbox"] = [_item(task, "created")]
    lane.seed([ordinary, cancel_a, cancel_b, other, once],
              [_item(task) for task in (ordinary, cancel_a, other, once)])
    lane.service._started = not stopped
    lane.kick(client)
    expected = [(name, phase) for name in ("cancel-a", "cancel-b") for phase in ("created", "cancelled")]
    if not stopped:
        expected += [("other", "created"), ("once", "created"), ("once", "occurrence"),
                     ("ordinary", "occurrence"), ("cancel-a", "occurrence"), ("other", "occurrence")]
    assert lane.trace == expected
    assert len(lane.disk.load_state().value["receipt_outbox"]) == (4 if stopped else 1)


def test_live_oneshot_reserves_space_from_ordinary_receipts(lane):
    regular = _task(lane.root / "a", "regular")
    once = _task(lane.root / "a", "once", kind=timeline.KIND_AFTER)
    lane.seed([regular, once], [_item(regular, key=str(i)) for i in range(MAX_PENDING - 1)])
    outbox = lane.service._receipt_outbox
    for task in (regular, once):
        outbox.queue_occurrence(task, NOW, key=task["task_id"], planned="", status="delivered", code="")
    assert len(lane.service._state["receipt_outbox"]) == MAX_PENDING
    assert lane.service._state["receipt_gap"]
    assert {row["receipt"]["taskId"] for row in lane.service._state["receipt_outbox"].values()} == {"regular", "once"}


def test_recovery_retries_only_the_cleared_owner_once(lane):
    a = _task(lane.root / "a", "a")
    b = _task(lane.root / "b", "b")
    current = _connect(lane, a)
    other = _connect(lane, b, 2)
    current.outcome = "receipt_limit"
    other.outcome = "refused"
    lane.seed([a, b], [_item(a), _item(b)])
    lane.kick(current)
    assert lane.trace == [("a", "occurrence"), ("b", "occurrence"), ("maintain", 1), ("a", "occurrence")]
    remaining = lane.disk.load_state().value["receipt_outbox"].values()
    assert [row["receipt"]["taskId"] for row in remaining] == ["b"]


def test_retired_occurrence_requires_durable_gap_before_ack(lane, monkeypatch):
    task = _task(lane.root / "a", "a")
    current = _connect(lane, task)
    current.outcome = "retired"
    lane.seed([task], [_item(task)])
    write = lane.disk._atomic_write

    def fail_gap(path, content, **kwargs):
        if path == lane.disk.state_path and '"receipt_gap"' in content:
            raise OSError("disk unavailable during gap write")
        return write(path, content, **kwargs)

    monkeypatch.setattr(lane.disk, "_atomic_write", fail_gap)
    lane.kick(current)
    lane.service.reload()
    before = lane.disk.load_state().value
    assert not before.get("receipt_gap") and len(before["receipt_outbox"]) == 1
    monkeypatch.setattr(lane.disk, "_atomic_write", write)
    lane.kick(current)
    after = lane.disk.load_state().value
    assert after["receipt_gap"] and not after.get("receipt_outbox")


def test_two_full_owners_clear_independently(lane):
    a = _task(lane.root / "a", "a")
    b = _task(lane.root / "b", "b")
    first, second = _connect(lane, a), _connect(lane, b, 2)
    for client in (first, second):
        client.outcome = "receipt_limit"
        client.capacity = False
    lane.seed([a, b], [_item(a), _item(b)])
    lane.kick(first)
    lane.service.reload()
    assert lane.service._receipt_outbox.creation_blocked(a)
    assert lane.service._receipt_outbox.creation_blocked(b)
    lane.endpoints.pop(a["host_owner"]["store_id"])
    second.capacity = True
    lane.kick(second)
    lane.service.reload()
    assert lane.service._receipt_outbox.creation_blocked(a)
    assert not lane.service._receipt_outbox.creation_blocked(b)
    remaining = lane.disk.load_state().value["receipt_outbox"].values()
    assert [row["receipt"]["taskId"] for row in remaining] == ["a"]


def test_capacity_can_fill_again_without_spinning(lane):
    task = _task(lane.root / "a", "a")
    client = _connect(lane, task)
    lane.seed([task], [_item(task)])
    client.outcome = "receipt_limit"
    call = client.call

    def refill(method, body):
        reply = call(method, body)
        client.outcome = "receipt_limit"
        return reply

    client.call = refill
    lane.kick(client)
    assert lane.trace == [("a", "occurrence"), ("maintain", 1), ("a", "occurrence")]
    assert lane.disk.load_state().value["receipt_projection_full"]
    assert len(lane.disk.load_state().value["receipt_outbox"]) == 1


def test_failed_legacy_migration_keeps_attribution_evidence(lane, monkeypatch):
    task = _task(lane.root / "a", "a")
    client = _connect(lane, task)
    lane.seed([task], [_item(task)], legacy=True)
    lane.service.reload()
    write = lane.disk._atomic_write

    def fail_migration(path, content, **kwargs):
        if path == lane.disk.state_path and '"owners"' in content:
            raise OSError("disk unavailable during migration")
        return write(path, content, **kwargs)

    monkeypatch.setattr(lane.disk, "_atomic_write", fail_migration)
    lane.kick(client)
    assert lane.trace == []
    assert len(lane.disk.load_state().value["receipt_outbox"]) == 1
    monkeypatch.setattr(lane.disk, "_atomic_write", write)
    lane.kick(client)
    assert not lane.disk.load_state().value.get("receipt_projection_full")
