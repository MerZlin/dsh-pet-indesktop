import hashlib
import sqlite3
from contextlib import closing
from datetime import timedelta
from time import perf_counter

import pytest

from pet.harness_client import HarnessClient
from pet.scheduler import timeline
from pet.scheduler.harness_receipts import publication
from tests.test_harness_client_schedule import FEATURE, _DONE, _tools
from tests.test_harness_client_support import child_env, harness_binary, make_identity, write_script
from tests.test_scheduler_harness_memory import _host_context, _take_request
from tests.test_scheduler_host_operations import _card, _click, _result
from tests.test_scheduler_host_operations import host as host
from tests.test_scheduler_host_operations import qtbot as qtbot


def _open(host, tmp_path, name, calls, *, retention=10000):
    root = host.disk.dir.parent / "harness" / "store"
    workspace = tmp_path / "workspace"
    workspace.mkdir(exist_ok=True)
    scripts = tmp_path / name
    scripts.mkdir()
    script = write_script(scripts, [*(_tools(call) for call in calls), _DONE])
    binary = harness_binary()
    assert binary is not None
    return closing(HarnessClient.open_stdio(
        str(root), binary=str(binary), script=str(script), workspace=str(workspace),
        extra_args=["--workspace-id", "workspace:proofs", "--retention-events", str(retention)],
        env=child_env(tmp_path), features=[FEATURE],
    ))


def _commit(host, qtbot, client, name):
    root = host.disk.dir.parent / "harness" / "store"
    _, frame = _take_request(client, make_identity(f"session:{name}"), name)
    future = host.ops.submit(_host_context(host, root, client, frame), frame.verb, frame.host_arguments())
    _click(_card(qtbot))
    result = _result(qtbot, future)
    assert result.status == {"create": "created", "cancel": "cancelled"}[frame.verb]
    return frame, result


def _capacity(client):
    return client.call("scheduleHost.maintainProjection", {
        "instanceId": client.instance_id, "instanceEpoch": client.instance_epoch,
    })["capacity"]


@pytest.mark.parametrize("mode", ["once", "missing", "periodic"])
def test_upgrade_reconciles_only_a_proven_terminal_binding(host, qtbot, tmp_path, mode):
    db_path = host.disk.dir.parent / "harness" / "store" / "harness.sqlite3"
    args = {"action": "notify", "text": "legacy definition"}
    args.update({"every": {"period_s": 300}} if mode == "periodic" else {"when": 60})
    with _open(host, tmp_path, "old", [("schedule.create", args)]) as client:
        frame, result = _commit(host, qtbot, client, "create")
        assert client.respond_schedule_host(frame, {"status": "created", "task_id": result.task_id})
        service = host.app.scheduler_service
        service.publish_receipts(client)
        qtbot.waitUntil(lambda: not service._receipt_publisher._running
                        and service.receipt_delivery_facts()["pending"] == 0)
    task = service.task_by_id(result.task_id)
    planned = timeline.format_iso_utc(host.clock() + timedelta(seconds=60 if mode != "periodic" else 300))
    key = hashlib.sha256(f"{result.task_id}|{planned}".encode()).hexdigest()[:16]
    terminal = publication(task, "occurrence", host.clock() + timedelta(minutes=6), key=key,
                           planned=planned, status="delivered")
    with closing(sqlite3.connect(db_path)) as db, db:
        db.execute("DROP TABLE schedule_binding_lifecycle")
    with _open(host, tmp_path, "upgrade", []) as client:
        if mode != "missing":
            assert client.call("scheduleHost.publishReceipt", terminal)["outcome"] == "accepted"
        started = perf_counter()
        capacity = _capacity(client)  # Deliberately do not deliver a P acknowledgement.
        print(f"legacy {mode}: maintenance {(perf_counter() - started) * 1000:.2f} ms")
        assert capacity["bindingSlots"] == (4096 if mode == "once" else 4095)
        if mode != "once":
            assert capacity["legacyUnresolvedBindings"] == 1
    with _open(host, tmp_path, "reopen", []) as client:
        assert _capacity(client) == capacity
        if mode == "once":
            assert client.call("scheduleHost.publishReceipt", terminal)["outcome"] == "replayed"
            changed = terminal | {"receipt": terminal["receipt"] | {"code": "changed"}}
            assert client.call("scheduleHost.publishReceipt", changed)["outcome"] == "conflict"
        elif mode == "periodic":
            assert client.call("scheduleHost.publishReceipt", publication(task, "cancelled", host.clock() + timedelta(minutes=7)))["outcome"] == "accepted"
            assert _capacity(client)["bindingSlots"] == 4096


def test_cancel_first_projection_after_retention_and_restart(host, qtbot, tmp_path, monkeypatch):
    root = host.disk.dir.parent / "harness" / "store"
    db_path = root / "harness.sqlite3"
    with _open(host, tmp_path, "create", [("schedule.create", {"action": "notify", "text": "retain",
                                                               "every": {"period_s": 300}})]) as client:
        frame, result = _commit(host, qtbot, client, "create")
        task_id = result.task_id
        assert client.respond_schedule_host(frame, {"status": "created", "task_id": task_id})
        service = host.app.scheduler_service
        service.publish_receipts(client)
        qtbot.waitUntil(lambda: not service._receipt_publisher._running
                        and service.receipt_delivery_facts()["pending"] == 0)

    def dispatch_only(session, target):
        with _open(host, tmp_path, session, [("schedule.cancel", {"taskId": target})]) as client:
            _, alternate = _take_request(client, make_identity(f"session:{session}"), session)
            status = "denied" if target == task_id else "outcome_unknown"
            assert client.respond_schedule_host(alternate, {"status": status})
            qtbot.waitUntil(lambda: _cancel_turn_settled(db_path, alternate.turn_id))
            return {"sessionId": alternate.identity.session_id, "branchId": alternate.identity.branch_id,
                    "turnId": alternate.turn_id, "operationId": alternate.operation_id,
                    "deliveryProof": alternate.host_arguments()["deliveryProof"]}

    same_target = dispatch_only("alternate", task_id)
    wrong_target = dispatch_only("other-target", "0" * 32)

    # Keep the real P commit and outbox write, withhold the transport until restart.
    with monkeypatch.context() as offline:
        offline.setattr(service, "publish_receipts", lambda *a, **kw: None)
        with _open(host, tmp_path, "cancel", [("schedule.cancel", {"taskId": task_id})], retention=1) as client:
            frame, result = _commit(host, qtbot, client, "cancel")
            assert client.respond_schedule_host(frame, {"status": "cancelled", "task_id": task_id})
            qtbot.waitUntil(lambda: _cancel_turn_settled(db_path, frame.turn_id))
            assert service.receipt_delivery_facts()["pending"] == 1

    persisted = host.disk.load_tasks()
    assert persisted.status == "ok"
    saved = next(task for task in persisted.value if task["task_id"] == task_id)["receipt_outbox"][0]
    assert saved["receipt"]["schemaVersion"] == 2
    proof = saved["receipt"]["cancelSource"]
    assert proof["deliveryProof"] == frame.host_arguments()["deliveryProof"]
    with _open(host, tmp_path, "reopen", [], retention=1) as client:
        assert _cancel_event_pruned(db_path, frame.operation_id)
        for field, value in [("sessionId", "session:wrong"), ("operationId", "operation:wrong"),
                             ("deliveryProof", "0" * 64)]:
            alternate = saved | {"receipt": saved["receipt"] | {"cancelSource": proof | {field: value}}}
            assert client.call("scheduleHost.publishReceipt", alternate)["outcome"] == "refused"
        for alternate_source in (same_target, same_target | {"deliveryProof": proof["deliveryProof"]},
                                 wrong_target):
            alternate = saved | {"receipt": saved["receipt"] | {"cancelSource": alternate_source}}
            assert client.call("scheduleHost.publishReceipt", alternate)["outcome"] == "refused"
        unproven = saved | {"receipt": saved["receipt"] | {"cancelSource": {
            key: value for key, value in proof.items() if key != "deliveryProof"
        }}}
        assert client.call("scheduleHost.publishReceipt", unproven)["outcome"] == "cancel_proof_missing"
        started = perf_counter()
        assert client.call("scheduleHost.publishReceipt", saved)["outcome"] == "accepted"
        print(f"cancel first projection after restart {(perf_counter() - started) * 1000:.2f} ms")
        assert _capacity(client)["bindingSlots"] == 4096
        assert client.call("scheduleHost.publishReceipt", saved)["outcome"] == "replayed"
        service = host.app.scheduler_service
        service.publish_receipts(client)
        qtbot.waitUntil(lambda: not service._receipt_publisher._running
                        and service.receipt_delivery_facts()["pending"] == 0)


def _cancel_event_pruned(path, operation):
    with closing(sqlite3.connect(path)) as db:
        terminal = db.execute("SELECT state FROM operations WHERE operation_id=?", (operation,)).fetchone()
        return (terminal is not None and terminal[0] == "committed"
                and not db.execute("SELECT 1 FROM events WHERE operation_id=? AND category='tool_call'",
                                   (operation,)).fetchone())


def _cancel_turn_settled(path, turn):
    with closing(sqlite3.connect(path)) as db:
        return db.execute("SELECT 1 FROM turns WHERE turn_id=? AND terminal_state IS NOT NULL",
                          (turn,)).fetchone() is not None
