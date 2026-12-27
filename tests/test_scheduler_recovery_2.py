from contextlib import contextmanager
from datetime import timedelta
from threading import Event
from types import SimpleNamespace

import pytest

from pet.scheduler import engine, model, timeline
from pet.scheduler.harness_receipts import publication
from pet.services.scheduler import set_scheduler_enabled
from tests.test_scheduler_host_operations import _card, _click, _create, _result
from tests.test_scheduler_host_operations import host as host
from tests.test_scheduler_host_operations import qtbot as qtbot


def _create_task(host, qtbot, index, *, token=False, when=60):
    from dataclasses import replace

    context = replace(host.ctx, turn_id=f"turn:{index}", operation_id=f"operation:{index}",
                      receipt_token="a" * 64 if token else "")
    future = host.ops.submit(context, "create", _create(when, text=f"reminder {index}"))
    _click(_card(qtbot))
    receipt = _result(qtbot, future)
    assert receipt.status == "created"
    return receipt.task_id


def test_disable_reenable_keeps_a_single_writer_through_late_ack(host, qtbot, monkeypatch):
    from pet.scheduler.harness_receipts import ReceiptPublisher

    entered, release = Event(), Event()

    def call(method, _item):
        assert method == "scheduleHost.publishReceipt"
        entered.set()
        assert release.wait(20)
        return {"kind": "scheduleReceipt", "outcome": "accepted"}

    @contextmanager
    def lease(task):
        owner = task["host_owner"]
        facts = SimpleNamespace(profile_id=owner["profile_id"], backend_id=owner["backend_id"],
                                store_root=owner["store_id"])
        yield SimpleNamespace(call=call, hello=SimpleNamespace(instance_facts=facts))

    original = ReceiptPublisher.kick

    def held(self, client=None):
        self._lease_for = lease
        return original(self, client)

    monkeypatch.setattr(ReceiptPublisher, "kick", held)
    first = _create_task(host, qtbot, "before", token=True)
    old = host.app.scheduler_service
    try:
        assert entered.wait(15)
        assert set_scheduler_enabled(host.app.config, False, host.app._ensure_scheduler_service)
        host.app._sync_scheduler_service()
        assert not old.timer.isActive()
        assert set_scheduler_enabled(host.app.config, True, host.app._ensure_scheduler_service)
        current = host.app.scheduler_service
        second = _create_task(host, qtbot, "after", when=120)
        assert current.timer.isActive()
    finally:
        release.set()
    qtbot.waitUntil(lambda: not old._receipt_publisher._running)
    assert {t["task_id"] for t in host.disk.load_tasks().value} == {first, second}
    assert current.receipt_delivery_facts()["pending"] == 0
    assert current is old


@pytest.mark.parametrize("accept", [True, False])
def test_over_quota_reports_defer_not_display(host, qtbot, accept):
    ids = [_create_task(host, qtbot, i) for i in range(model.MAX_BUBBLES_PER_REPLAN + 1)]
    service = host.app.scheduler_service
    visible, deferred = [], []
    service._presence_provider = lambda: engine.Presence()
    service._delivery.bubble = lambda text, **_: not visible.append(text)

    def defer(text):
        deferred.append(text)
        return accept

    service._delivery.defer = defer
    host.clock.advance(60)
    service.replan_now()
    endings = [service.runtime_of(task)["last_end"] for task in ids]
    assert len(visible) == model.MAX_BUBBLES_PER_REPLAN
    assert len(deferred) == 1 and "reminder" in deferred[0]
    assert (endings[-1]["status"], endings[-1]["code"]) == (
        ("deferred", "notification_deferred") if accept else ("outcome_unknown", "notification_outcome_unknown"))


def test_recovery_exports_unknown_and_does_not_consume_second_task(host, qtbot, monkeypatch):
    from tests.test_scheduler_host_operations import _reopen

    ids = [_create_task(host, qtbot, i, token=True) for i in range(2)]
    service = host.app.scheduler_service
    service._presence_provider = lambda: engine.Presence()
    calls = []
    real_dispatch = service._notify.dispatch

    class Interrupted(BaseException):
        pass

    def cut(task, decision, *, on_done):
        calls.append(task["task_id"])
        raise Interrupted

    monkeypatch.setattr(service._notify, "dispatch", cut)
    host.clock.advance(60)
    with pytest.raises(Interrupted):
        service.replan_now()
    assert calls == ids[:1]
    disk = host.disk.load_state().value
    assert disk["tasks"].get(ids[1], {}).get("fired", []) == []
    _, assembly = _reopen(host)
    restarted = assembly.scheduler_service
    restarted._clock = host.clock
    restarted._presence_provider = lambda: engine.Presence()
    displayed = []
    restarted._delivery.bubble = lambda text, **_: not displayed.append(text)
    restarted.start()
    restarted.timer.stop()
    assert len(displayed) == 1 and "reminder 1" in displayed[0]
    assert restarted.runtime_of(ids[0])["last_end"]["code"] == "crash_after_dispatch"
    assert restarted.runtime_of(ids[1])["last_end"]["status"] == "delivered"
    assert [restarted.task_by_id(task)["state"] for task in ids] == [model.STATE_FINISHED] * 2
    rows = host.disk.load_state().value["receipt_outbox"]
    assert {(v["receipt"]["taskId"], v["receipt"]["status"]) for v in rows.values()} == {
        (ids[0], "outcome_unknown"), (ids[1], "delivered")}
    monkeypatch.setattr(service._notify, "dispatch", real_dispatch)


@pytest.mark.parametrize("failure", ["spawn", "worker"])
def test_publisher_exception_leaves_committed_receipt_retryable(host, qtbot, monkeypatch, failure):
    from pet.scheduler import actions
    from pet.scheduler.harness_receipts import ReceiptPublisher

    original = actions._spawn

    def broken(name, action):
        if name == "scheduler-receipts" and failure == "spawn":
            raise RuntimeError("worker did not start")
        return original(name, action)

    @contextmanager
    def lease(_task):
        raise RuntimeError("connection worker failed")
        yield

    kick = ReceiptPublisher.kick

    def injected(self, client=None):
        self._lease_for = lease
        return kick(self, client)

    monkeypatch.setattr(actions, "_spawn", broken)
    monkeypatch.setattr(ReceiptPublisher, "kick", injected)
    task_id = _create_task(host, qtbot, "publisher", token=True)
    service = host.app.scheduler_service
    qtbot.waitUntil(lambda: not service._receipt_publisher._running)
    assert service.receipt_delivery_facts()["pending"] == 1
    assert host.disk.load_tasks().host_receipts == service._host_receipts
    assert host.disk.load_tasks().value[0]["task_id"] == task_id


def test_cancel_publishes_despite_earlier_occurrence_rejection(host, qtbot, monkeypatch):
    from pet.scheduler.harness_receipts import ReceiptPublisher

    published = []

    def call(_method, item):
        phase = item["receipt"]["phase"]
        published.append(phase)
        outcome = "refused" if phase == "occurrence" else "accepted"
        return {"kind": "scheduleReceipt", "outcome": outcome}

    @contextmanager
    def lease(task):
        owner = task["host_owner"]
        facts = SimpleNamespace(profile_id=owner["profile_id"], backend_id=owner["backend_id"],
                                store_root=owner["store_id"])
        yield SimpleNamespace(call=call, hello=SimpleNamespace(instance_facts=facts))

    kick = ReceiptPublisher.kick

    def injected(self, client=None):
        self._lease_for = lease
        return kick(self, client)

    monkeypatch.setattr(ReceiptPublisher, "kick", injected)
    task_id = _create_task(host, qtbot, "cancel", token=True)
    service = host.app.scheduler_service
    qtbot.waitUntil(lambda: not service._receipt_publisher._running)
    task = service.task_by_id(task_id)
    stamp = timeline.format_iso_utc(host.clock())
    row = publication(task, "occurrence", host.clock(), key="b" * 16, planned=stamp, status="delivered")
    service._state["receipt_outbox"] = {row["receipt"]["sourceEventId"]: row}
    assert service.cancel_task(task_id)
    qtbot.waitUntil(lambda: not service._receipt_publisher._running)
    assert published == ["created", "cancelled", "occurrence"]
    assert service.receipt_delivery_facts()["pending"] == 1


def test_quiet_queue_full_does_not_displace_another_reminder(host, qtbot, monkeypatch):
    from pet import quiet_mode

    quiet = quiet_mode.QuietState(queue_limit=1)
    monkeypatch.setattr(quiet_mode, "shared_quiet_state", lambda: quiet)
    quiet.remember("already waiting")
    task_id = _create_task(host, qtbot, "quiet")
    service = host.app.scheduler_service
    service._presence_provider = lambda: engine.Presence(quiet=True)
    host.clock.advance(60)
    service.replan_now()
    assert quiet.drain() == ["already waiting"]
    assert service.runtime_of(task_id)["last_end"]["status"] == "outcome_unknown"


def test_outbox_pressure_blocks_new_definition_but_not_revocation(host, qtbot):
    from dataclasses import replace

    from pet.scheduler.harness_receipts import MAX_PENDING

    first = _create_task(host, qtbot, "seed", token=True)
    service = host.app.scheduler_service
    qtbot.waitUntil(lambda: not service._receipt_publisher._running)
    task = service.task_by_id(first)
    stamp = timeline.format_iso_utc(host.clock())
    seeded = [publication(task, "occurrence", host.clock(), key=f"{i:016x}", planned=stamp,
                          status="delivered") for i in range(MAX_PENDING)]
    service._state["receipt_outbox"] = {r["receipt"]["sourceEventId"]: r for r in seeded}
    assert host.disk.save_state(service._state, fsync=True)
    ctx = replace(host.ctx, turn_id="turn:pressure", receipt_token="a" * 64)
    pending = host.ops.submit(ctx, "create", _create(90, text="must not be scheduled"))
    _click(_card(qtbot))
    result = _result(qtbot, pending)
    assert result.status == "task_failed"
    assert {t["task_id"] for t in host.disk.load_tasks().value} == {first}
    assert service.cancel_task(first)
    assert service.task_by_id(first)["state"] == model.STATE_CANCELLED
    assert len(host.disk.load_state().value["receipt_outbox"]) == MAX_PENDING
    assert [r["receipt"]["phase"] for r in service.task_by_id(first)["receipt_outbox"]] == ["created", "cancelled"]
    qtbot.waitUntil(lambda: not service._receipt_publisher._running)


def test_due_writes_reserve_last_outbox_slot_before_starting_worker(host, qtbot, monkeypatch):
    from dataclasses import replace

    from pet.scheduler.harness_receipts import MAX_PENDING

    ids = []
    for i in range(2):
        ctx = replace(host.ctx, turn_id=f"turn:mem-{i}", receipt_token="a" * 64)
        future = host.ops.submit(ctx, "create", _create(action="remember", text=f"fact {i}"))
        _click(_card(qtbot))
        ids.append(_result(qtbot, future).task_id)
    service = host.app.scheduler_service
    qtbot.waitUntil(lambda: not service._receipt_publisher._running)
    launched = []
    monkeypatch.setattr(service._memory, "dispatch", lambda task, *a, **k: launched.append((task["task_id"], k)))
    stamp = timeline.format_iso_utc(host.clock())
    seeded = [publication(service.task_by_id(ids[0]), "occurrence", host.clock(), key=f"{i:016x}",
                          planned=stamp, status="delivered") for i in range(MAX_PENDING - 1)]
    service._state["receipt_outbox"] = {r["receipt"]["sourceEventId"]: r for r in seeded}
    service._presence_provider = lambda: engine.Presence()
    host.clock.advance(60)
    service.replan_now()
    assert [task for task, _ in launched] == ids[:1]
    assert service.runtime_of(ids[1])["last_end"]["code"] == "receipt_backpressure"
    from pet.scheduler.actions import ActionReport

    launched[0][1]["on_done"](ActionReport(engine.END_EXECUTED, "ok"))
    state = host.disk.load_state().value
    assert len(state["receipt_outbox"]) == MAX_PENDING
    assert state["receipt_gap"]
    assert {v["receipt"]["status"] for v in state["receipt_outbox"].values()} == {"delivered", "executed"}
    qtbot.waitUntil(lambda: not service._receipt_publisher._running)


@pytest.mark.parametrize("point", ["before-delivery", "after-delivery"])
def test_two_due_reminders_recover_in_a_fresh_product_process(host, qtbot, tmp_path, point):
    import os
    import site
    import subprocess
    import sys
    from pathlib import Path

    from tests.test_harness_client_support import child_env

    ids = [_create_task(host, qtbot, i, token=True) for i in range(2)]
    host.app.scheduler_service.timer.stop()
    qtbot.waitUntil(lambda: not host.app.scheduler_service._receipt_publisher._running)
    project = Path(__file__).resolve().parents[1]
    env = child_env(tmp_path) | {"QT_QPA_PLATFORM": "offscreen", "PYTHONPATH": str(project),
                                 "PYTHONUSERBASE": site.getuserbase()}
    if binary := os.environ.get("PET_HARNESS_BIN"):
        env["PET_HARNESS_BIN"] = binary
    stamp = host.disk.load_tasks().value[0]["schedule"]["at_utc"]
    displayed = tmp_path / "displayed.txt"
    command = [sys.executable, "-m", "tests.test_scheduler_recovery_2", str(host.disk.dir), stamp, str(displayed)]
    for phase, expected in ((point, 79), ("restart", 0)):
        done = subprocess.run([*command, phase], cwd=project, env=env, timeout=90, capture_output=True, text=True,
                              check=False)
        assert done.returncode == expected, (phase, done.stdout, done.stderr)
        print(f"RECOVERY phase={phase} process={done.stdout.strip()} exit={done.returncode}")
    lines = displayed.read_text(encoding="utf-8").splitlines()
    assert lines == (ids if point == "after-delivery" else ids[1:])
    assert [task["state"] for task in host.disk.load_tasks().value] == [model.STATE_FINISHED] * 2
    state = host.disk.load_state().value
    assert all(not state["tasks"][task].get("dispatched") for task in ids)
    assert {(v["receipt"]["taskId"], v["receipt"]["status"]) for v in state["receipt_outbox"].values()} == {
        (ids[0], "outcome_unknown"), (ids[1], "delivered")}


def _crash_child(directory, moment, displayed, phase):
    import os
    from pathlib import Path

    from PySide6.QtWidgets import QApplication

    from pet.scheduler.service import SchedulerService

    app = QApplication([])
    delivery = SimpleNamespace(bubble=lambda _text: True, defer=lambda _text: False)
    service = SchedulerService(config_dir=directory, clock=lambda: timeline.parse_iso_utc(moment), delivery=delivery,
                               presence_provider=lambda: engine.Presence())
    original = service._notify.dispatch

    def dispatch(task, decision, *, on_done):
        if phase == "before-delivery":
            os._exit(79)
        with Path(displayed).open("a", encoding="utf-8") as output:
            output.write(task["task_id"] + "\n")
            output.flush()
            os.fsync(output.fileno())
        if phase == "after-delivery":
            os._exit(79)
        return original(task, decision, on_done=on_done)

    service._notify.dispatch = dispatch
    print(os.getpid(), flush=True)
    service.start()
    service.stop()
    app.quit()
    return 0 if phase == "restart" else 98


if __name__ == "__main__":
    import sys

    sys.exit(_crash_child(*sys.argv[1:]))
