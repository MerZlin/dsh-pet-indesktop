import sqlite3
from contextlib import closing
from datetime import timedelta
from time import perf_counter
from unittest.mock import patch

import pytest

from pet.harness_client import HarnessClient
from pet.harness_client.errors import HarnessClientError
from pet.scheduler import engine, timeline
from pet.scheduler.harness_receipts import MAX_PENDING, publication
from tests.test_harness_client_schedule import FEATURE, _DONE, _submit, _tools
from tests.test_harness_client_support import child_env, harness_binary, make_identity, write_script
from tests.test_scheduler_harness_memory import _host_context, _take_request
from tests.test_scheduler_host_operations import _card, _click, _result
from tests.test_scheduler_host_operations import host as host
from tests.test_scheduler_host_operations import qtbot as qtbot


PROJECTION_LIMIT = 16_384


@pytest.mark.parametrize("pending_count", [MAX_PENDING - 1, MAX_PENDING])
def test_live_projection_and_offline_outbox_high_water(host, qtbot, tmp_path, pending_count):
    binary = harness_binary()
    assert binary is not None, "a built pet-harness is required"
    root = host.disk.dir.parent / "harness" / "store"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    args = {"action": "notify", "text": "bounded reminders", "every": {"period_s": 300}}
    script = write_script(tmp_path, [_tools(("schedule.create", args)), _DONE])
    identity = make_identity("session:schedule-watermark")
    with closing(HarnessClient.open_stdio(str(root), binary=str(binary), script=str(script), workspace=str(workspace),
                                          extra_args=["--workspace-id", "workspace:watermark"],
                                          env=child_env(tmp_path), features=[FEATURE])) as client:
        inbox, frame = _take_request(client, identity, "watermark")
        ctx = _host_context(host, root, client, frame)
        future = host.ops.submit(ctx, frame.verb, frame.host_arguments())
        _click(_card(qtbot))
        created = _result(qtbot, future)
        assert created.status == "created"
        assert client.respond_schedule_host(frame, {"status": "created", "task_id": created.task_id})
        assert inbox.empty()
        service = host.app.scheduler_service
        publisher = service._receipt_publisher
        qtbot.waitUntil(lambda: not publisher._running)
        service.receipt_connection_ready.emit(client)
        qtbot.waitUntil(lambda: service.receipt_delivery_facts()["pending"] == 0 and not publisher._running)
        task = service.task_by_id(created.task_id)
        database = root / "harness.sqlite3"
        with closing(sqlite3.connect(database)) as db, db:
            db.executemany("INSERT INTO schedule_receipt SELECT ?,digest,?,'',phase,profile_id,backend_id,product_id,"
                           "workspace_id,session_id,branch_id,turn_id,operation_id,planned_at,recorded_at,status,code "
                           "FROM schedule_receipt WHERE task_id=?", ((f"{i:064x}", f"{i:032x}", created.task_id)
                                                                     for i in range(PROJECTION_LIMIT - 2)))
        rows = []
        for i in range(pending_count):
            planned = timeline.format_iso_utc(host.clock() + timedelta(seconds=i))
            rows.append(publication(task, "occurrence", host.clock(),
                                    key=timeline.occurrence_key(task["task_id"], planned), planned=planned,
                                    status="delivered"))
        for item in rows[:2]:
            expected = "accepted" if item is rows[0] else "receipt_limit"
            assert client.call("scheduleHost.publishReceipt", item)["outcome"] == expected
        assert client.call("scheduleHost.publishReceipt", rows[0])["outcome"] == "replayed"
        with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db:
            assert db.execute("SELECT count(*) FROM schedule_receipt").fetchone() == (PROJECTION_LIMIT,)
        seeded = {row["receipt"]["sourceEventId"]: row for row in rows[:MAX_PENDING]}
        service._state["receipt_outbox"] = seeded.copy()
        assert host.disk.save_state(service._state, fsync=True)
        displayed = []
        service._delivery.bubble = lambda text, **_: not displayed.append(text)
        service._presence_provider = lambda: engine.Presence()
        host.clock.advance(300)
        start = perf_counter()
        # Freeze transport for the offline accumulation step. The single kick below
        # is the first one allowed to reach the engine at capacity.
        with patch.object(publisher, "_lease_for", side_effect=OSError("offline")):
            service.replan_now()
            replan_ms = (perf_counter() - start) * 1000
            qtbot.waitUntil(lambda: not publisher._running)
        assert len(displayed) == 1
        frozen = host.disk.load_state().value
        full = pending_count >= MAX_PENDING
        assert len(frozen["receipt_outbox"]) == MAX_PENDING
        assert set(seeded) <= set(frozen["receipt_outbox"])
        assert bool(frozen.get("receipt_gap")) == full
        instance = {"instanceId": client.instance_id, "instanceEpoch": client.instance_epoch}
        with pytest.raises(HarnessClientError, match="instance changed"):
            client.call("scheduleHost.maintainProjection", instance | {"instanceEpoch": client.instance_epoch + 1})
        with closing(sqlite3.connect(database)) as db:
            assert db.execute("SELECT count(*) FROM schedule_receipt").fetchone() == (PROJECTION_LIMIT,)
        service.publish_receipts(client)
        qtbot.waitUntil(lambda: not publisher._running and service.receipt_delivery_facts()["pending"] == 0)
        persisted = host.disk.load_state().value
        assert not persisted.get("receipt_projection_full")
        assert not persisted.get("receipt_outbox")
        proof = client.call("scheduleHost.maintainProjection", instance)["capacity"]
        assert proof["generation"] > 0 and proof["receiptSlots"] > 0
        changed = rows[0] | {"receipt": rows[0]["receipt"] | {"code": "changed"}}
        assert client.call("scheduleHost.publishReceipt", rows[0])["outcome"] == "retired"
        assert client.call("scheduleHost.publishReceipt", changed)["outcome"] == "retired"
        assert len(displayed) == 1
        print(f"WATERMARK pending={pending_count} projection={PROJECTION_LIMIT} replan_ms={replan_ms:.2f} "
              f"elapsed_ms={(perf_counter()-start)*1000:.2f}")
    with closing(HarnessClient.open_stdio(str(root), binary=str(binary), script=str(script), workspace=str(workspace),
                                          extra_args=["--workspace-id", "workspace:watermark"],
                                          env=child_env(tmp_path), features=[FEATURE])) as reopened:
        with pytest.raises(HarnessClientError, match="instance changed"):
            reopened.call("scheduleHost.maintainProjection", instance)
        fresh = {"instanceId": reopened.instance_id, "instanceEpoch": reopened.instance_epoch}
        assert reopened.call("scheduleHost.maintainProjection", fresh)["capacity"]["generation"] >= proof["generation"]
        assert reopened.call("scheduleHost.publishReceipt", rows[0])["outcome"] == "retired"
        assert reopened.call("scheduleHost.publishReceipt", changed)["outcome"] == "retired"
