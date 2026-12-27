from contextlib import ExitStack, closing
from queue import SimpleQueue
from time import monotonic

import pytest
from PySide6.QtWidgets import QApplication

from pet.harness_client import HarnessClient, HarnessClientError, HarnessRpcError, Submission
from pet.harness_client.supervisor import HarnessSupervisor
from tests.test_harness_client_schedule import FEATURE, _DONE, _tools
from tests.test_harness_client_support import child_env, harness_binary, make_identity, write_script
from tests.test_scheduler_harness_memory import _host_context, _take_request
from tests.test_scheduler_host_operations import _card, _click, _result
from tests.test_scheduler_host_operations import host as host
from tests.test_scheduler_host_operations import qtbot as qtbot


def test_shared_stdio_two_consumers_alternate_without_stealing_inflight_turn(host, qtbot, tmp_path):
    binary = harness_binary()
    assert binary is not None, "a built pet-harness is required"
    root = host.disk.dir.parent / "harness" / "store"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    args = [{"action": "notify", "text": f"reminder from {name}", "when": 300} for name in "ABab"]
    script = write_script(tmp_path, [r for a in args for r in (_tools(("schedule.create", a)), _DONE)])
    identities = [make_identity(f"session:stdio-{name}") for name in "AB"]
    supervisor = HarnessSupervisor(tmp_path / "supervisor", binary=binary, client_kwargs={"features": [FEATURE]})
    with ExitStack() as close:
        close.callback(supervisor.close)
        leases = [close.enter_context(closing(supervisor.acquire(
            identity.profile_id, root=root, workspace=workspace, script=script, transport="stdio",
            env=child_env(tmp_path), extra_args=("--workspace-id", "workspace:stdio"),
        ))) for identity in identities]
        client = leases[0].client
        assert client is leases[1].client and leases[0].pid == leases[1].pid
        assert FEATURE["name"] in client.hello.features_accepted
        owners = [object(), object()]
        inbox = SimpleQueue()
        client.set_schedule_host_handler(inbox.put)
        ids = []
        for index, expected in enumerate(args):
            active, other = index % 2, 1 - index % 2
            owner = owners[active]
            identity = identities[active]
            client.attach(identity)
            assert client.claim_consumer(owner)
            turn = client.submit(Submission(identity, f"submission:stdio-{index}", {"text": "notify", "sourceKind": "ui"}),
                                 schedule_owner=owner)
            frame = inbox.get(timeout=15)
            assert (frame.owner, frame.identity, frame.turn_id, frame.host_arguments()) == (
                owner, identity, turn.turn_id, expected)
            assert client.schedule_host_is_current(frame)
            assert not leases[other].client.claim_consumer(owners[other])
            with pytest.raises(HarnessClientError, match="current consumer"):
                leases[other].client.submit(Submission(identities[other], "submission:stolen", {"text": "steal"}),
                                            schedule_owner=owners[other])
            future = host.ops.submit(_host_context(host, root, client, frame), frame.verb, frame.host_arguments())
            _click(_card(qtbot))
            result = _result(qtbot, future)
            assert result.status == "created"
            ids.append(result.task_id)
            assert client.respond_schedule_host(frame, {"status": "created", "task_id": result.task_id})
            deadline = monotonic() + 60
            while True:
                event = client.next_event(timeout=max(0, deadline - monotonic()))
                if getattr(event, "category", None) == "turn_terminal" and event.identity.turn_id == turn.turn_id:
                    break
            client.release_consumer(owner)
            assert not client.schedule_host_is_current(frame) and inbox.empty()
        assert len(set(ids)) == 4
        assert {t["task_id"] for t in host.disk.load_tasks().value} == set(ids)
        service = host.app.scheduler_service
        qtbot.waitUntil(lambda: not service._receipt_publisher._running)


def test_real_reconnect_old_epoch_cannot_admit_request_or_respond_to_new_one(host, qtbot, tmp_path):
    binary = harness_binary()
    assert binary is not None, "a built pet-harness is required"
    root = host.disk.dir.parent / "harness" / "store"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    args = {"action": "notify", "text": "old epoch reminder", "when": 300}
    script = write_script(tmp_path, [_tools(("schedule.create", args)), _DONE])
    identity = make_identity("session:old-schedule-epoch")

    def connect():
        return closing(HarnessClient.open_stdio(str(root), binary=str(binary), script=str(script), workspace=str(workspace),
                                               extra_args=["--workspace-id", "workspace:reconnect"],
                                               env=child_env(tmp_path), features=[FEATURE]))

    with connect() as before:
        _, frame = _take_request(before, identity, "old-epoch")
        old = _host_context(host, root, before, frame)
        future = host.ops.submit(old, frame.verb, frame.host_arguments())
        card = _card(qtbot)
    with connect() as after:
        assert (after.instance_id, after.instance_epoch) != (before.instance_id, before.instance_epoch)
        inbox, current = _take_request(after, identity, "new-epoch")
        before_wire = frame.identity.to_wire(instance_id=before.instance_id, instance_epoch=before.instance_epoch,
                                             turn_id=frame.turn_id, operation_id=frame.operation_id,
                                             request_id=frame.request_id)
        after_wire = current.identity.to_wire(instance_id=after.instance_id, instance_epoch=after.instance_epoch,
                                               turn_id=current.turn_id, operation_id=current.operation_id,
                                               request_id=current.request_id)
        late_dimensions = {"instanceId": before.instance_id, "instanceEpoch": after.instance_epoch - 1,
                           "turnId": frame.turn_id, "operationId": frame.operation_id, "requestId": frame.request_id,
                           "profileId": "profile:stale", "backendId": "backend:stale",
                           "sessionId": "session:stale", "branchId": "branch:stale"}
        for wire in (before_wire, *({**after_wire, key: value} for key, value in late_dimensions.items())):
            assert wire != after_wire
            with pytest.raises(HarnessRpcError) as rejected:
                after.call("scheduleHost.respond", {"identity": wire, "receipt": {"status": "denied"}})
            assert int(rejected.value.code) == -32042
            assert after.schedule_host_is_current(current)
        assert not before.respond_schedule_host(frame, {"status": "denied"})
        assert _result(qtbot, host.ops.submit(old, frame.verb, frame.host_arguments())).status == "withdrawn"
        _click(card)
        assert _result(qtbot, future).status == "withdrawn"
        assert host.disk.load_tasks().value == [] and QApplication.activeModalWidget() is None
        assert after.schedule_host_is_current(current) and inbox.empty()
        fresh = host.ops.submit(_host_context(host, root, after, current), current.verb, current.host_arguments())
        _click(_card(qtbot))
        created = _result(qtbot, fresh)
        assert created.status == "created"
        assert after.respond_schedule_host(current, {"status": "created", "task_id": created.task_id})
        assert len(host.disk.load_tasks().value) == 1
        service = host.app.scheduler_service
        qtbot.waitUntil(lambda: not service._receipt_publisher._running)
