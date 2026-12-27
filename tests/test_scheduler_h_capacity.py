import sqlite3
from contextlib import closing

import pytest

from pet.harness_client import HarnessClient
from pet.scheduler.harness_receipts import publication
from tests.test_harness_client_schedule import FEATURE, _DONE, _tools
from tests.test_harness_client_support import child_env, harness_binary, make_identity, write_script
from tests.test_scheduler_harness_memory import _host_context, _take_request
from tests.test_scheduler_host_operations import _card, _click, _result
from tests.test_scheduler_host_operations import host as host
from tests.test_scheduler_host_operations import qtbot as qtbot


@pytest.mark.parametrize("full", [False, True])
def test_cancel_has_its_own_harness_source_at_capacity(host, qtbot, tmp_path, full):
    root = host.disk.dir.parent / "harness" / "store"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    binary = harness_binary()
    assert binary is not None

    def open_for(name, args):
        scripts = tmp_path / name
        scripts.mkdir()
        script = write_script(scripts, [_tools((f"schedule.{name}", args)), _DONE])
        return closing(HarnessClient.open_stdio(
            str(root), binary=str(binary), script=str(script), workspace=str(workspace),
            extra_args=["--workspace-id", "workspace:capacity"], env=child_env(tmp_path), features=[FEATURE],
        ))

    with open_for("create", {"action": "notify", "text": "capacity", "every": {"period_s": 300}}) as client:
        _, frame = _take_request(client, make_identity("session:creator"), "create-capacity")
        future = host.ops.submit(_host_context(host, root, client, frame), "create", frame.host_arguments())
        _click(_card(qtbot))
        created = _result(qtbot, future)
        assert created.status == "created"
        assert client.respond_schedule_host(frame, {"status": "created", "task_id": created.task_id})
        service = host.app.scheduler_service
        service.publish_receipts(client)
        qtbot.waitUntil(lambda: not service._receipt_publisher._running
                        and service.receipt_delivery_facts()["pending"] == 0)

    database = root / "harness.sqlite3"
    if full:
        with closing(sqlite3.connect(database)) as db, db:
            db.executemany("""INSERT INTO schedule_receipt
                (source_event_id,digest,task_id,occurrence_key,phase,profile_id,backend_id,product_id,
                 workspace_id,session_id,branch_id,turn_id,operation_id,planned_at,recorded_at,status,code)
                SELECT ?,digest,task_id,?,'occurrence',profile_id,backend_id,product_id,workspace_id,
                       session_id,branch_id,turn_id,operation_id,planned_at,recorded_at,'delivered',code
                  FROM schedule_receipt WHERE task_id=? AND phase='created'""",
                ((f"{i:064x}", f"{i:016x}", created.task_id) for i in range(16_383)))

    with open_for("cancel", {"taskId": created.task_id}) as client:
        _, frame = _take_request(client, make_identity("session:canceller"), "cancel-capacity")
        future = host.ops.submit(_host_context(host, root, client, frame), "cancel", frame.host_arguments())
        _click(_card(qtbot))
        assert _result(qtbot, future).status == "cancelled"
        assert client.respond_schedule_host(frame, {"status": "cancelled", "task_id": created.task_id})
        task = service.task_by_id(created.task_id)
        item = publication(task, "cancelled", host.clock())
        result = client.call("scheduleHost.publishReceipt", item)
        assert result["outcome"] in ("accepted", "replayed")
        wrong_source = item["receipt"]["cancelSource"] | {"sessionId": "session:creator"}
        changed = item | {"receipt": item["receipt"] | {"cancelSource": wrong_source}}
        assert client.call("scheduleHost.publishReceipt", changed)["outcome"] == "conflict"
        assert item["receipt"]["cancelSource"]["deliveryProof"] == frame.host_arguments()["deliveryProof"]
        assert {key: value for key, value in item["receipt"]["cancelSource"].items()
                if key != "deliveryProof"} == {
            "sessionId": "session:canceller", "branchId": frame.identity.branch_id,
            "turnId": frame.turn_id, "operationId": frame.operation_id,
        }
        with closing(sqlite3.connect(database)) as db:
            assert db.execute("SELECT session_id FROM schedule_receipt WHERE task_id=? AND phase='cancelled'",
                              (created.task_id,)).fetchone() == ("session:creator",)
            assert db.execute("SELECT session_id,turn_id,operation_id FROM schedule_cancel_source WHERE task_id=?",
                              (created.task_id,)).fetchone() == ("session:canceller", frame.turn_id, frame.operation_id)
