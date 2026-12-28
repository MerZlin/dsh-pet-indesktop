import os
import subprocess
import sys
import threading
from contextlib import ExitStack, closing
from datetime import datetime, timedelta, timezone
from queue import Empty, SimpleQueue
from threading import Event
from time import monotonic
from types import SimpleNamespace
from uuid import uuid4

import pytest

from pet.harness_client import (
    ApprovalRequest,
    HarnessClient,
    HarnessRpcError,
    SessionIdentity,
    Submission,
)
from pet.harness_client.client import DEFAULT_REQUEST_TIMEOUT_S
from pet.harness_client.errors import HarnessBackpressure, HarnessTimeout
from pet.harness_client.projection import ProtocolNotice, ServerNotice
from pet.harness_client.schedule_host import REQUEST_METHOD, ScheduleHostRequest
from pet.harness_client.transport import NamedPipeTransport, StdioTransport, _schedule_deadline_miss
from tests.test_scheduler_host_operations import _card, _click, _result
from tests.test_scheduler_host_operations import host as host
from tests.test_scheduler_host_operations import qtbot as qtbot
from tests.test_harness_client_support import (
    child_env,
    drain_until,
    harness_binary,
    make_identity,
    payloads,
    write_script,
)


FEATURE = {"name": "scheduleHost.v1", "required": False}


@pytest.mark.parametrize("queue_size, order", [
    pytest.param(1, "pending-first", id="1"),
    pytest.param(1, "overflow-first", id="overflow-before-consume"),
    pytest.param(1024, "ack-first", id="ack-before-overflow"),
    pytest.param(1024, "no-overflow", id="1024"),
])
def test_schedule_host_uses_the_real_stdio_submitter_without_an_event_pump(tmp_path, monkeypatch, queue_size, order):
    binary = harness_binary()
    if binary is None:
        pytest.skip("pet-harness is not built")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    script = write_script(tmp_path, [
        {"toolCalls": [{"name": "schedule.list", "arguments": {}}], "finishReason": "tool_use"},
        {"text": "done", "finishReason": "stop"},
    ])
    client = HarnessClient.open_stdio(
        str(tmp_path / "store"), binary=str(binary), script=str(script), workspace=str(workspace),
        extra_args=["--workspace-id", "workspace:schedule-test"], env=child_env(tmp_path),
        features=[FEATURE], queue_size=queue_size,
    )
    pending_registered, overflow_published = Event(), Event()
    try:
        assert FEATURE["name"] in client.hello.features_accepted
        identity = make_identity("session:schedule")
        client.attach(identity)
        owner, observer = object(), object()
        requests = SimpleQueue()
        broadcast = []
        client.subscribe(broadcast.append)
        assert client.claim_consumer(owner)
        assert not client.claim_consumer(observer)
        client.set_schedule_host_handler(requests.put)
        transport_writes = []
        if order == "pending-first":
            dispatch = client._dispatch
            write_schedule = client._write_schedule
            transport_write = client.transport.write_schedule

            def dispatch_after_registration(frame):
                dispatch(frame)
                if frame.get("method") == REQUEST_METHOD:
                    assert pending_registered.wait(10)

            def write_after_overflow(frame, deadline):
                assert client._pending
                pending_registered.set()
                assert overflow_published.wait(10)
                assert client.failure is client._overflow
                assert client._schedule_stop.is_set()
                write_schedule(frame, deadline)

            def record_transport_write(*args):
                transport_writes.append(args[0])
                return transport_write(*args)

            monkeypatch.setattr(client, "_dispatch", dispatch_after_registration)
            monkeypatch.setattr(client, "_write_schedule", write_after_overflow)
            monkeypatch.setattr(client.transport, "write_schedule", record_transport_write)
        if order == "ack-first":
            dispatch = client._dispatch
            write_schedule = client._write_schedule

            def dispatch_through_ack(frame):
                dispatch(frame)
                if (frame.get("result") or {}).get("kind") == "scheduleHost":
                    notice = ServerNotice(kind="test_event", params={})
                    for _ in range(queue_size - client._queue.qsize() + 1):
                        client._publish(notice)

            def await_overflow_after_write(frame, deadline):
                write_schedule(frame, deadline)
                assert overflow_published.wait(10)

            monkeypatch.setattr(client, "_dispatch", dispatch_through_ack)
            monkeypatch.setattr(client, "_write_schedule", await_overflow_after_write)
        if order != "no-overflow":
            def note_overflow(event):
                if getattr(event, "kind", None) == "client_overflow":
                    overflow_published.set()

            client.subscribe(note_overflow)
        submitted = client.submit(
            Submission(identity, "submission:schedule-list", {"text": "list", "sourceKind": "ui"}),
            schedule_owner=owner,
        )
        try:
            request = requests.get(timeout=10)
        except Empty:
            pytest.fail(f"no schedule frame: {submitted!r}; {broadcast!r}; {client.failure!r}")
        assert request.turn_id == submitted.turn_id
        assert request.owner is owner
        assert request.verb == "list"
        assert request not in broadcast
        receipt = {"status": "listed", "tasks": [], "truncated": False}
        if order == "pending-first":
            assert client._queue.full()
            assert client._overflow is client.failure is None
            assert not client._schedule_stop.is_set()
            with pytest.raises(HarnessBackpressure) as raised:
                client.respond_schedule_host(request, receipt)
            assert raised.value is client.failure
            assert not transport_writes
        elif order == "overflow-first":
            assert overflow_published.wait(10)
            assert not client.respond_schedule_host(request, receipt)
        else:
            assert 0 < client._queue.qsize() < client._queue.maxsize
            assert client.respond_schedule_host(request, receipt)
        if order != "no-overflow":
            with pytest.raises(HarnessBackpressure) as raised:
                client.next_event(timeout=0)
            assert raised.value is client._overflow is client.failure
            assert client._schedule_stop.is_set()
            assert not client.schedule_host_is_current(request)
            assert not client.respond_schedule_host(request, receipt)
    finally:
        pending_registered.set()
        client.close()


def _submit(client, identity, suffix):
    owner = object()
    assert client.claim_consumer(owner)
    result = client.submit(
        Submission(identity, f"submission:{suffix}", {"text": "schedule tasks", "sourceKind": "ui"}),
        schedule_owner=owner,
    )
    return owner, result


def _tools(*calls):
    return {"toolCalls": [{"name": name, "arguments": args} for name, args in calls],
            "finishReason": "tool_use"}


@pytest.mark.skipif(os.name != "nt", reason="Windows named pipe transport")
def test_two_named_pipe_clients_answer_only_their_own_turn(tmp_path):
    binary = harness_binary()
    if binary is None:
        pytest.skip("pet-harness is not built")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    profile = f"profile:{uuid4().hex}"
    identity = make_identity("session:two-schedule", profile=profile)
    done = {"text": "done", "finishReason": "stop"}
    script = write_script(tmp_path, [
        _tools(("schedule.create", {"action": "notify", "text": "water", "when": 300})), done,
        _tools(("schedule.cancel", {"taskId": "0123456789abcdef0123456789abcdef"})), done,
        _tools(("schedule.create", {"action": "notify", "text": "clock", "when": 300})), done,
    ])
    with ExitStack() as stack:
        child = subprocess.Popen([
            str(binary), "serve", "--root", str(tmp_path / "store"), "--profile", profile,
            "--workspace", str(workspace), "--workspace-id", "workspace:pipe-test",
            "--script", str(script),
        ], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            env=child_env(tmp_path))
        stack.callback(child.wait, 15)
        stack.callback(child.terminate)

        def connect():
            client = stack.enter_context(closing(HarnessClient(NamedPipeTransport(profile, store_root=tmp_path / "store", connect_timeout=15, wait_for_server=True),
                                                               profile_id=profile, features=[FEATURE])))
            client.start()
            inbox = SimpleQueue()
            client.set_schedule_host_handler(inbox.put)
            client.attach(identity)
            return client, inbox

        a, inbox_a = connect()
        b, inbox_b = connect()
        for owner_client, inbox, observer, wrong_inbox, verb, receipt in (
            (a, inbox_a, b, inbox_b, "create", {"status": "created", "task_id": "0123456789abcdef0123456789abcdef"}),
            (b, inbox_b, a, inbox_a, "cancel", {"status": "cancelled", "task_id": "0123456789abcdef0123456789abcdef"}),
        ):
            owner, submit = _submit(owner_client, identity, f"pipe-{verb}")
            request = inbox.get(timeout=60)
            assert request.owner is owner and request.turn_id == submit.turn_id and request.verb == verb
            assert request.workspace_id == "workspace:pipe-test"
            if verb == "create":
                from datetime import datetime, timezone

                from pet.scheduler.harness_receipts import publication

                assert len(request.receipt_token) == 64
                task = {"task_id": receipt["task_id"], "host_receipt_token": request.receipt_token,
                        "host_owner": {"profile_id": identity.profile_id, "backend_id": identity.backend_id,
                                       "workspace_id": request.workspace_id, "product_id": "product:test"},
                        "host_source": {"session_id": identity.session_id, "branch_id": identity.branch_id,
                                        "turn_id": request.turn_id, "operation_id": request.operation_id}}
                now = datetime.now(timezone.utc)
                row = publication(task, "created", now)
                foreign = dict(task, host_source=dict(task["host_source"], branch_id="branch:foreign"))
                assert observer.call("scheduleHost.publishReceipt", publication(foreign, "created", now))["outcome"] == "refused"
                with pytest.raises(HarnessRpcError) as invalid:
                    owner_client.call("scheduleHost.publishReceipt", {})
                assert int(invalid.value.code) == -32602
                assert owner_client.call("scheduleHost.publishReceipt", row)["outcome"] == "accepted"
                assert owner_client.call("scheduleHost.publishReceipt", row)["outcome"] == "replayed"
                changed = {**row, "receipt": {**row["receipt"], "code": "other"}}
                assert owner_client.call("scheduleHost.publishReceipt", changed)["outcome"] == "conflict"
            wire = request.identity.to_wire(instance_id=owner_client.instance_id,
                                            instance_epoch=owner_client.instance_epoch,
                                            turn_id=request.turn_id, operation_id=request.operation_id,
                                            request_id=request.request_id)
            for other, forged in (
                (observer, wire),
                (owner_client, {**wire, "instanceEpoch": owner_client.instance_epoch - 1}),
                (owner_client, {**wire, "turnId": "turn:previous"}),
            ):
                with pytest.raises(HarnessRpcError) as denied:
                    other._request("scheduleHost.respond", {"identity": forged, "receipt": receipt})
                assert int(denied.value.code) == -32042
            observer.ping()
            assert wrong_inbox.empty()
            assert owner_client.respond_schedule_host(request, receipt)
            assert not owner_client.respond_schedule_host(request, receipt)
            with pytest.raises(HarnessRpcError) as duplicate:
                owner_client._request("scheduleHost.respond", {"identity": wire, "receipt": receipt})
            assert int(duplicate.value.code) == -32042
            drain_until(owner_client, lambda event: getattr(event, "category", None) == "turn_terminal"
                        and event.identity.turn_id == submit.turn_id, timeout=20)
            owner_client.release_consumer(owner)

        _, interrupted = _submit(a, identity, "pipe-disconnect")
        request = inbox_a.get(timeout=15)
        assert request.turn_id == interrupted.turn_id
        a.close()
        drain_until(b, lambda event: getattr(event, "category", None) == "turn_terminal"
                    and event.identity.turn_id == interrupted.turn_id, timeout=20)
        assert any(row.get("summary") == "outcome_unknown" for row in payloads(b.projection(identity), "tool_result"))
        assert inbox_b.empty()


@pytest.mark.parametrize("planning,negotiated", [(True, True), (False, False)])
def test_schedule_tools_reject_unknown_fields_and_do_not_send_unoffered_calls(tmp_path, planning, negotiated):
    binary = harness_binary()
    if binary is None:
        pytest.skip("pet-harness is not built")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    script = write_script(tmp_path, [
        _tools(("schedule.create", {"action": "notify", "text": "water", "when": 300}),
               ("schedule.cancel", {"taskId": "0123456789abcdef0123456789abcdef"}),
               ("schedule.list", {"workspace": "must-not-be-accepted"}),
               ("schedule.list", {})),
        {"text": "done", "finishReason": "stop"},
    ])
    with closing(HarnessClient.open_stdio(
        str(tmp_path / "store"), binary=str(binary), script=str(script), workspace=str(workspace),
        extra_args=["--workspace-id", "workspace:tool-test"], env=child_env(tmp_path),
        features=[FEATURE] if negotiated else [],
    )) as client:
        identity = make_identity("session:schedule-tools")
        client.attach(identity)
        owner = object()
        inbox = SimpleQueue()
        if negotiated:
            assert client.claim_consumer(owner)
            client.set_schedule_host_handler(inbox.put)
        result = client.submit(Submission(identity, "submission:tools", {
            "text": "try tools", "sourceKind": "ui", "planMode": planning,
        }), schedule_owner=owner if negotiated else None)
        if negotiated:
            request = inbox.get(timeout=60)
            assert request.verb == "list" and not request.arguments
            assert client.respond_schedule_host(request, {"status": "listed", "tasks": []})
        terminal = client.wait_for_terminal(identity, timeout=20)
        assert terminal.projection is not None and result.turn_id
        calls = payloads(client.projection(identity), "tool_call")
        assert [call["toolName"] for call in calls] == (["schedule.list"] if negotiated else [])
        results = payloads(client.projection(identity), "tool_result")
        assert [row["outcome"] for row in results] == ["not_started"] * (3 if negotiated else 4) + (
            ["succeeded"] if negotiated else []
        )
        assert inbox.empty()


def test_receipt_no_longer_current_after_owner_releases(tmp_path):
    binary = harness_binary()
    if binary is None:
        pytest.skip("pet-harness is not built")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    script = write_script(tmp_path, [_tools(("schedule.list", {})), {"text": "done", "finishReason": "stop"}])
    with closing(HarnessClient.open_stdio(
        str(tmp_path / "store"), binary=str(binary), script=str(script), workspace=str(workspace),
        extra_args=["--workspace-id", "workspace:release"], env=child_env(tmp_path), features=[FEATURE],
    )) as client:
        identity = make_identity("session:release")
        client.attach(identity)
        inbox = SimpleQueue()
        client.set_schedule_host_handler(inbox.put)
        owner, turn = _submit(client, identity, "release")
        request = inbox.get(timeout=60)
        assert client.schedule_host_is_current(request)
        client.release_consumer(owner)
        assert not client.schedule_host_is_current(request)
        assert not client.respond_schedule_host(request, {"status": "listed"})
        assert client.cancel(identity, turn_id=turn.turn_id).cancel_requested


def _schedule_stdio(tmp_path, rounds, **kwargs):
    workspace = tmp_path / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    binary = harness_binary()
    if binary is None:
        pytest.skip("pet-harness is not built")
    return HarnessClient.open_stdio(
        str(tmp_path / "store"), binary=str(binary), script=str(write_script(tmp_path, rounds)),
        workspace=str(workspace), extra_args=["--workspace-id", "workspace:cleanup"],
        env=child_env(tmp_path), features=[FEATURE], **kwargs,
    )


_DONE = {"text": "done", "finishReason": "stop"}
_CREATE = {"action": "notify", "text": "drink water", "when": 300}


def _terminal_event(client, turn_id, timeout=25):
    return drain_until(client, lambda event: getattr(event, "category", None) == "turn_terminal"
                       and event.identity.turn_id == turn_id, timeout=timeout)[-1]


def test_negotiated_old_dispatcher_ignores_exactly_one_request_until_production_deadline(tmp_path):
    from datetime import datetime, timezone
    from time import monotonic

    class OldDispatcher(HarnessClient):
        def _dispatch(self, frame):
            if frame.get("method") == "scheduleHost.request":
                self._publish(ProtocolNotice("unknown notification 'scheduleHost.request'", frame))
                return
            super()._dispatch(frame)

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    binary = harness_binary()
    if binary is None:
        pytest.skip("pet-harness is not built")
    script = write_script(tmp_path, [_tools(("schedule.list", {})), _DONE])
    with closing(OldDispatcher.open_stdio(
        str(tmp_path / "store"), binary=str(binary), script=str(script), workspace=str(workspace),
        extra_args=["--workspace-id", "workspace:cleanup"], env=child_env(tmp_path), features=[FEATURE],
    )) as client:
        assert FEATURE["name"] in client.hello.features_accepted
        identity = make_identity("session:old-dispatcher")
        client.attach(identity)
        submit = client.submit(Submission(identity, "submission:old-dispatcher", {
            "text": "list", "sourceKind": "ui",
        }))
        seen = drain_until(client, lambda e: isinstance(e, ProtocolNotice)
                           and e.raw.get("method") == "scheduleHost.request", timeout=15)
        deadline = datetime.fromisoformat(seen[-1].raw["params"]["deadline"])
        remaining = (deadline - datetime.now(timezone.utc)).total_seconds()
        assert 55 < remaining <= 61
        started = monotonic()
        after = []
        limit = started + 75
        while True:
            event = client.next_event(timeout=max(0, limit - monotonic()))
            after.append(event)
            if getattr(event, "category", None) == "turn_terminal" and event.identity.turn_id == submit.turn_id:
                break
        assert remaining - 1 <= monotonic() - started <= remaining + 15
        assert not any(isinstance(e, ProtocolNotice) and e.raw.get("method") == "scheduleHost.request"
                       for e in after)
        results = payloads(client.projection(identity), "tool_result")
        assert [(r["outcome"], r["summary"]) for r in results] == [("not_started", "timeout")]


def test_real_rewind_does_not_dispatch_to_schedule_host(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    path = workspace / "note.txt"
    path.write_text("original", encoding="utf-8")
    with closing(_schedule_stdio(tmp_path, [
        _tools(("fs.write", {"path": path.as_posix(), "content": "changed"})), _DONE,
        _tools(("schedule.list", {})), _DONE,
    ])) as client:
        identity = make_identity("session:rewind-no-host")
        client.attach(identity)
        inbox = SimpleQueue()
        client.set_schedule_host_handler(inbox.put)
        owner, submit = _submit(client, identity, "rewind-source")
        approval = drain_until(client, lambda e: isinstance(e, ApprovalRequest))[-1]
        client.respond_approval(approval, "allow", identity=identity)
        _terminal_event(client, submit.turn_id)
        client.release_consumer(owner)
        assert path.read_text(encoding="utf-8") == "changed"
        read = client.read_rewind(identity, submit.turn_id)
        restored = client.restore_rewind(identity, submit.turn_id, revision=read["revision"],
                                         mutation_id="mutation:schedule-rewind")
        approval = drain_until(client, lambda e: isinstance(e, ApprovalRequest)
                               and e.identity.turn_id == restored["turnId"])[-1]
        client.respond_approval(approval, "allow", identity=identity)
        _terminal_event(client, restored["turnId"])
        assert path.read_text(encoding="utf-8") == "original"
        assert inbox.empty()
        owner, turn = _submit(client, identity, "rewind-followup")
        request = inbox.get(timeout=60)
        assert request.turn_id == turn.turn_id and request.owner is owner and request.verb == "list"
        assert client.respond_schedule_host(request, {"status": "listed"})
        _terminal_event(client, turn.turn_id)


def test_live_permission_revocation_between_tools_keeps_list_but_blocks_writes(tmp_path):
    with closing(_schedule_stdio(tmp_path, [
        _tools(("schedule.list", {}), ("schedule.create", _CREATE),
               ("schedule.cancel", {"taskId": "0123456789abcdef0123456789abcdef"}),
               ("schedule.list", {})), _DONE,
    ])) as client:
        namespace = "harness.execution"
        seeded = client._request("config.patch", {
            "namespace": namespace, "expectedRevision": None, "mutationId": "mutation:initial-policy",
            "patch": {"execTier": "workspace", "approvalMode": "ask",
                      "workspace": {"workspaceId": "workspace:cleanup",
                                    "canonicalPath": (tmp_path / "workspace").as_posix()}},
        })
        assert seeded.get("revision") == 1, seeded
        identity = make_identity("session:live-schedule-policy")
        client.attach(identity)
        inbox = SimpleQueue()
        client.set_schedule_host_handler(inbox.put)
        _, submit = _submit(client, identity, "live-policy")
        first = inbox.get(timeout=15)
        assert first.verb == "list"
        current = client._request("config.get", {"namespace": namespace})
        revoked = client._request("config.patch", {
            "namespace": namespace, "expectedRevision": current["revision"],
            "patch": {"execTier": "read-only"}, "mutationId": "mutation:revoke-schedule",
        })
        assert revoked.get("revokeImmediate") is True, revoked
        assert client.respond_schedule_host(first, {"status": "listed"})
        second = inbox.get(timeout=15)
        assert second.verb == "list" and second.operation_id != first.operation_id
        assert client.respond_schedule_host(second, {"status": "listed"})
        _terminal_event(client, submit.turn_id)
        calls = payloads(client.projection(identity), "tool_call")
        assert [call["toolName"] for call in calls] == ["schedule.list", "schedule.list"]
        assert [row["outcome"] for row in payloads(client.projection(identity), "tool_result")] == [
            "succeeded", "not_started", "not_started", "succeeded",
        ]


def test_drain_until_survives_empty_poll_slice_timeout():
    """短 poll 切片（1s）内无事件只是 Empty，不应吞掉整段回合预算；到点仍报 AssertionError。"""
    item = SimpleNamespace(category="turn_terminal", payload={})
    polls = []

    class FlakyEmptyClient:
        failure = None

        def next_event(self, timeout=None):
            polls.append(timeout)
            if len(polls) == 1:
                raise HarnessTimeout("no event arrived in time")
            return item

    got = drain_until(FlakyEmptyClient(), lambda e: e.category == "turn_terminal", timeout=5.0)
    assert got == [item] and len(polls) == 2 and all(0 < t <= 1.0 for t in polls)

    class SilentClient:
        failure = None

        def next_event(self, timeout=None):
            raise HarnessTimeout("no event arrived in time")

    with pytest.raises(AssertionError, match="no matching event before the deadline"):
        drain_until(SilentClient(), lambda e: True, timeout=0.05)


def test_drain_until_propagates_connection_errors_immediately():
    from pet.harness_client.errors import HarnessTransportClosed

    class ClosedClient:
        failure = None

        def next_event(self, timeout=None):
            raise HarnessTransportClosed("connection closed")

    with pytest.raises(HarnessTransportClosed):
        drain_until(ClosedClient(), lambda e: True, timeout=60.0)


def test_spawned_child_cannot_use_parent_schedule_connection(tmp_path):
    from dataclasses import replace
    from time import monotonic

    # 顺序脚本由父子并发回合共享 FIFO：先把父自己的 schedule.create 放第 1 位（此时子任务
    # 尚不存在，必属父回合），第 2 位放 task.spawn；spawn 之后父子交错弹取，由服务循环即时
    # 答复全部父宿主请求，避免父回合卡在第二个未答复请求或抢不到 schedule.create。
    with closing(_schedule_stdio(tmp_path, [
        _tools(("schedule.create", _CREATE)),
        _tools(("task.spawn", {"task": "Try calling schedule.create", "workspaceMode": "read_only"})),
        *[_tools(("schedule.create", _CREATE)) for _ in range(6)],
        *[_DONE for _ in range(16)],
    ])) as client:
        identity = make_identity("session:child-no-host")
        client.attach(identity)
        inbox = SimpleQueue()
        client.set_schedule_host_handler(inbox.put)
        _, submit = _submit(client, identity, "spawn-child")

        host_requests = []
        parent_done = False
        approved_spawn = False
        deadline = monotonic() + 60
        while not (parent_done and approved_spawn) and monotonic() < deadline:
            while True:
                try:
                    request = inbox.get_nowait()
                except Empty:
                    break
                assert request.turn_id == submit.turn_id and request.verb == "create"
                host_requests.append(request)
                assert client.respond_schedule_host(request, {"status": "denied"})
            try:
                event = client.next_event(timeout=0.05)
            except HarnessTimeout:
                continue
            if isinstance(event, ApprovalRequest):
                approved = client.respond_approval(event, "allow", identity=identity)
                assert approved.resolved and not approved.late and not approved.turn_ended, approved
                approved_spawn = True
            elif (getattr(event, "category", None) == "turn_terminal"
                    and event.identity.session_id == identity.session_id
                    and event.identity.turn_id == submit.turn_id):
                parent_done = True
        assert approved_spawn, "task.spawn approval was never requested"
        assert parent_done, f"parent turn did not finish: requests={len(host_requests)}"
        assert host_requests
        listing = client.list_tasks(identity, turn_id=submit.turn_id)
        assert len(listing.children) == 1
        child = listing.children[0]
        branch = f"branch:{child.child_session_id.split(':', 1)[1]}--{child.task_id.split(':', 1)[1]}"
        child_identity = replace(identity, session_id=child.child_session_id, branch_id=branch)
        client.attach(child_identity)
        limit = monotonic() + 60
        while True:
            event = client.next_event(timeout=max(0, limit - monotonic()))
            if getattr(event, "category", None) == "turn_terminal" and event.identity.session_id == child_identity.session_id:
                assert event.identity.branch_id == child_identity.branch_id
                break
        child_events = client.fetch(child_identity, 1).events
        assert not any(e.category == "tool_call" and e.payload["toolName"] == "schedule.create"
                       for e in child_events)
        assert any(e.category == "tool_result" and e.payload.get("summary") == "no_host"
                   and e.payload["outcome"] == "not_started" for e in child_events)
        assert inbox.empty()


def test_disconnect_after_real_host_commit_verifies_read_only(tmp_path, host, qtbot):
    from dataclasses import replace
    from datetime import timedelta

    from PySide6.QtWidgets import QApplication

    identity = make_identity("session:lost-host-receipt")
    with closing(_schedule_stdio(tmp_path / "wire", [_tools(("schedule.create", _CREATE)), _DONE])) as client:
        inbox = SimpleQueue()
        client.set_schedule_host_handler(inbox.put)
        _, submit = _submit(client, identity, "lost-host-receipt")
        request = inbox.get(timeout=60)
        assert submit.turn_id == request.turn_id
        context = replace(host.ctx, profile_id=identity.profile_id, backend_id=identity.backend_id,
                          session_id=identity.session_id, branch_id=identity.branch_id,
                          turn_id=request.turn_id, operation_id=request.operation_id,
                          workspace_id=request.workspace_id, deadline=host.clock() + timedelta(seconds=60),
                          still_current=lambda: client.schedule_host_is_current(request))
        args = request.host_arguments()
        future = host.ops.submit(context, request.verb, args)
        _click(_card(qtbot))
        created = _result(qtbot, future)
        assert created.status == "created"
        assert len(host.disk.load_tasks().value) == 1
        client.close()
        assert not client.schedule_host_is_current(request)
        assert not client.respond_schedule_host(request, {"status": "created", "task_id": created.task_id})

    task_file = host.disk.tasks_path
    before = task_file.read_bytes(), task_file.stat().st_mtime_ns
    assert _result(qtbot, host.ops.verify(context, request.verb, args)).status == "withdrawn"
    offline = replace(context, still_current=None, admission_ticket=None, receipt_token="")
    with closing(_schedule_stdio(tmp_path / "wire", [])) as replacement:
        assert replacement.instance_id != client.instance_id
        verified = _result(qtbot, host.ops.verify(offline, request.verb, args))
        assert replace(verified, current_state=created.current_state) == created
        assert created.current_state == "unknown"
        assert verified.current_state == "scheduled"
        assert len(host.disk.load_tasks().value) == 1
        assert (task_file.read_bytes(), task_file.stat().st_mtime_ns) == before
        assert QApplication.activeModalWidget() is None


# --- 回包预算：H 端有效期 → 本次单调截止 ---------------------------------------
#
# 一张回执要经过三段：等写锁、真正写、等 ACK。预算必须**只有一份**：`request.deadline`
# 换算成本次单调时刻后与本地 `request_timeout` 取较早者。过期而一字节都没写出去的
# 请求只结算自己；只有写出半帧才允许把共享连接判死。

_WIRE_FEATURE = {"name": "scheduleHost.v1", "required": False}


class _RecordingTransport:
    """只记下写出去的东西，不收也不发：回包三段都在本进程里可观测。"""

    kind = "recording"

    def __init__(self, written=None):
        self.frames = []
        #: 非 None 时扮演"传输里超时了"，并带上写出去多少字节。
        self.written = written

    def write(self, data):
        self.frames.append(bytes(data))

    def write_schedule(self, data, deadline, stop):
        if self.written is not None:
            error = HarnessTimeout("recording transport deadline")
            error.written = self.written
            raise error
        self.frames.append(bytes(data))

    def abort_schedule_io(self):
        pass

    def close(self):
        pass

    def read_available(self, size):
        raise AssertionError("the recording transport never delivers input")

    def close_reason(self):
        return ""


def _reply_client(*, written=None, local_budget=5.0, transport=None):
    """一条装了传输的客户端：通道、写锁、pending 表都是真的（缺省装一个记账替身）。"""
    client = HarnessClient(
        _RecordingTransport(written) if transport is None else transport,
        features=[_WIRE_FEATURE], request_timeout=local_budget,
        profile_id="profile:reply",
    )
    client.hello = SimpleNamespace(
        instance_id="instance:reply", instance_epoch=1,
        features_accepted=("scheduleHost.v1",), instance_facts=None,
    )
    return client


def _run_in_worker(target):
    """在一条真线程上跑 `target`：挡住的地方（原生收尾）不许占住事件循环。"""
    results = SimpleQueue()

    def run():
        try:
            results.put(target())
        except BaseException as error:  # noqa: BLE001 - 交回断言线程
            results.put(error)

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    return worker, results


@pytest.fixture
def idle_pipe():
    """一条**没人读**的真实 Windows 命名管道：超过 4 KiB 的写一提交就 `ERROR_IO_PENDING`。

    只有它能把"`WriteFile` 已经交给内核之后才超时"这条路径跑到；stdio 与替身都到不了那里。
    """
    winapi = pytest.importorskip("_winapi")
    transport = NamedPipeTransport(uuid4().hex, connect_timeout=2.0)
    server = winapi.CreateNamedPipe(
        transport.pipe_name, winapi.PIPE_ACCESS_DUPLEX, winapi.PIPE_WAIT,
        1, 4096, 4096, 0, 0,
    )
    state = {"server": server}
    try:
        transport.start()
        yield transport, winapi, state
    finally:
        if state["server"] is not None:
            winapi.CloseHandle(state["server"])
        transport.close()


def _consumable(client, *, remaining):
    """一条已经进到通道里的请求：`respond_schedule_host` 只认通道里那一份。"""
    identity = SessionIdentity("profile:reply", "backend:reply", "session:reply", "branch:main")
    correlation = "sha256:" + "a" * 64
    request = ScheduleHostRequest(
        identity=identity, turn_id="turn:reply", operation_id="operation:reply",
        request_id=f"request:schedule-{correlation[7:]}", correlation_id=correlation,
        workspace_id="workspace:reply", verb="list", arguments={},
        deadline=datetime.now(timezone.utc) + timedelta(seconds=remaining), owner=None,
    )
    # 通道里那一份才是可消费的那一份；生产里由 `receive()` 放进去，这里直接落位。
    client._schedule_host._active[request.request_id] = request
    return request


@pytest.mark.parametrize("remaining, local_budget", [(0.15, 5.0), (10.0, 0.15)],
                         ids=["wire-deadline-first", "local-budget-first"])
def test_a_reply_is_budgeted_by_the_earlier_of_the_wire_deadline_and_the_local_budget(
        remaining, local_budget):
    """H 说这条请求还有多久有效，本地也有自己的 RPC 预算：取较早的那一个管住全程。"""
    client = _reply_client(local_budget=local_budget)
    request = _consumable(client, remaining=remaining)
    started = monotonic()
    with pytest.raises(HarnessTimeout):
        client.respond_schedule_host(request, {"status": "listed", "tasks": []})
    elapsed = monotonic() - started
    assert 0.05 <= elapsed < 1.5, elapsed
    assert len(client.transport.frames) == 1        # 帧写出去了，缺的只是 ACK
    assert client.failure is None                   # 迟到的 ACK 不是连接级故障


def test_a_reply_that_expires_before_it_can_write_settles_only_itself():
    """写锁被占着等到过期：一字节都没写出去，连接必须照旧可用，请求只结算一次。"""
    client = _reply_client(local_budget=5.0)
    request = _consumable(client, remaining=0.2)
    assert client._write_lock.acquire(timeout=1)
    try:
        started = monotonic()
        with pytest.raises(HarnessTimeout):
            client.respond_schedule_host(request, {"status": "listed", "tasks": []})
        elapsed = monotonic() - started
    finally:
        client._write_lock.release()
    assert 0.05 <= elapsed < 1.5, elapsed
    assert client.transport.frames == []
    assert client.failure is None and not client._schedule_stop.is_set()
    assert not client.respond_schedule_host(request, {"status": "listed"})
    assert client.transport.frames == []


@pytest.mark.parametrize("written, fatal", [(0, False), (7, True)],
                         ids=["nothing-written", "half-a-frame"])
def test_only_a_partially_written_reply_fails_the_connection(written, fatal):
    """写出半帧 = 流已经在帧中间；一字节没写 = 流还在帧边界，连接不该陪葬。"""
    client = _reply_client(written=written)
    request = _consumable(client, remaining=30)
    with pytest.raises(HarnessTimeout):
        client.respond_schedule_host(request, {"status": "listed"})
    assert (client.failure is not None) is fatal


def test_a_schedule_write_says_whether_any_byte_left_the_client(tmp_path, monkeypatch):
    """真实 stdio 写：截止已过时一字节都不写（报 0），管道塞住时如实报出写出去多少。"""
    transport = StdioTransport(sys.executable, tmp_path, env=child_env(tmp_path))
    monkeypatch.setattr(
        transport, "argv", lambda: [sys.executable, "-c", "import threading; threading.Event().wait()"])
    with closing(transport):
        transport.start()
        stop = Event()
        with pytest.raises(HarnessTimeout) as expired:
            transport.write_schedule(b"x" * 16, monotonic() - 1, stop)
        assert expired.value.written == 0, expired.value.written
        with pytest.raises(HarnessTimeout) as blocked:
            transport.write_schedule(bytes(1024 * 1024), monotonic() + 0.3, stop)
        assert blocked.value.written > 0, blocked.value.written


def test_a_real_pipe_write_that_never_started_reports_zero_and_leaves_the_stream_clean(idle_pipe):
    """发起**之前**就过期的真实管道写：确知一字节没写 → 报 0，流照旧可以继续用。

    这是对照组：修"已发起"那条时不许把这一条也变成"没有 written"，否则一次干净的 0 字节
    过期就会白白判死一条好连接。
    """
    transport, _winapi, _state = idle_pipe
    stop = Event()
    with pytest.raises(HarnessTimeout) as expired:
        transport.write_schedule(b"x" * 16, monotonic() - 1, stop)
    assert expired.value.written == 0, getattr(expired.value, "written", "no attr")
    transport.write_schedule(b"y" * 16, monotonic() + 2, stop)


def test_a_real_pipe_write_already_handed_to_the_kernel_reports_no_byte_count(idle_pipe):
    """已经交给内核的写超时：字节数**不可知**，所以这条 `HarnessTimeout` 不带 `written`。

    等到截止后业务方交出原生所有权并返回。内核可能已经吃掉一部分帧，字节数仍未知。
    """
    transport, winapi, state = idle_pipe
    stop = Event()
    worker, outcomes = _run_in_worker(
        lambda: transport.write_schedule(bytes(256 * 1024), monotonic() + 0.3, stop))
    # 让 0.3s 的截止先到（`stop` 全程不置位，这里只是等一段时间），再把对端关掉：
    # 取消本身不是完成证明，得让内核真的把这次 I/O 交回来，收尾才收得住。
    Event().wait(0.7)
    winapi.CloseHandle(state["server"])
    state["server"] = None
    worker.join(10)
    assert not worker.is_alive(), "收尾没有在 10s 内完成"
    error = outcomes.get_nowait()
    assert isinstance(error, HarnessTimeout), error
    assert not hasattr(error, "written"), getattr(error, "written", None)


def test_a_real_pipe_reply_that_was_already_issued_fails_the_connection(idle_pipe):
    """同一件事在客户端上的结论：已发起的回包超时 ≠ 一字节没写，连接必须判死。

    回执比 4 KiB 管道缓冲大 ⇒ `WriteFile` 一定进 `ERROR_IO_PENDING`，于是超时发生在
    "已经交给内核"之后。此时流可能停在半帧中间，下一条 RPC 绝不能接上去。
    """
    transport, winapi, state = idle_pipe
    client = _reply_client(transport=transport, local_budget=5.0)
    request = _consumable(client, remaining=0.3)
    receipt = {"status": "listed", "tasks": [], "padding": "x" * (64 * 1024)}
    worker, outcomes = _run_in_worker(lambda: client.respond_schedule_host(request, receipt))
    Event().wait(0.7)
    winapi.CloseHandle(state["server"])
    state["server"] = None
    worker.join(10)
    assert not worker.is_alive(), "收尾没有在 10s 内完成"
    error = outcomes.get_nowait()
    assert isinstance(error, HarnessTimeout), error
    assert not hasattr(error, "written"), getattr(error, "written", None)
    assert client.failure is not None, "已发起却报 0 字节，等于把半帧当干净流"
    assert client._schedule_stop.is_set()


# --- 结算点：一条 pending 只能有一个宣布结果的人 ---------------------------------
#
# 回包已经整帧写完、调用方等到截止、真实 ACK 同时到达时，"`wait()` 返回 False"不是
# 宣布超时的资格：条目可能已经被另一个结算者在同一临界区里取走并写好了结果。判据只有
# 一条——**取走条目**的那一方宣布结果，没取到的一方读它写下的结果。
#
# 两个方向都固定在真实 Harness 上：ACK 先取走（回包必须读到 True），超时先取走（迟到
# 的真实 ACK 不复活已清算的条目）。闸门只决定谁先取锁，不伪造 pending、不 sleep。


class _ClaimGate:
    """`_pending_lock` 的闸门替身：把指名的线程挡在取锁之前，顺序由测试决定。

    只包一层真锁，`with` 语义与生产一致；闸门只在被点名的那条线程下一次取锁时生效一次。
    """

    def __init__(self, hold: bool) -> None:
        self._real = threading.Lock()
        self._blocked: threading.Thread | None = None
        self.hold = hold
        self.blocked = Event()
        self.released = Event()

    def arm(self) -> None:
        self._blocked = threading.current_thread()

    def __enter__(self):
        if self._blocked is threading.current_thread():
            self._blocked = None
            if self.hold:
                self.blocked.set()
                assert self.released.wait(10), "the blocked claimant was never released"
        self._real.acquire()
        return self

    def __exit__(self, *_exc_info):
        self._real.release()
        return False


RECEIPT = {"status": "listed", "tasks": [], "truncated": False}


class _ReaderBarrier:
    """真实 reader 的闸门：`scheduleHost.request` 交付之后把它停在分发口。

    与既有 A 用例同一条思路（`_dispatch` 外层包一层），区别是闸门留在 reader 身上：
    它一旦停住，就不会再分发任何后续通知，于是队列的"满"和唯一一次溢出只可能由测试
    自己的发布线程制造（`delivered`/`released` 都是测试在推，没有 sleep）。
    """

    def __init__(self) -> None:
        self.delivered = Event()
        self.released = Event()

    def install(self, client, monkeypatch) -> None:
        dispatch = client._dispatch

        def dispatch_behind_the_barrier(frame):
            dispatch(frame)
            if frame.get("method") == REQUEST_METHOD:
                self.delivered.set()
                assert self.released.wait(10), "the real reader was never released"

        monkeypatch.setattr(client, "_dispatch", dispatch_behind_the_barrier)

    def release(self) -> None:
        self.released.set()


def _live_client(tmp_path):
    """真实 Harness 上的一条 stdio 连接：脚本只发一次 `schedule.list`，没有事件泵。"""
    binary = harness_binary()
    if binary is None:
        pytest.skip("pet-harness is not built")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    script = write_script(tmp_path, [
        {"toolCalls": [{"name": "schedule.list", "arguments": {}}], "finishReason": "tool_use"},
        {"text": "done", "finishReason": "stop"},
    ])
    client = HarnessClient.open_stdio(
        str(tmp_path / "store"), binary=str(binary), script=str(script), workspace=str(workspace),
        extra_args=["--workspace-id", "workspace:schedule-test"], env=child_env(tmp_path),
        features=[FEATURE],
    )
    identity = make_identity("session:schedule")
    client.attach(identity)
    owner = object()
    assert client.claim_consumer(owner)
    requests = SimpleQueue()
    client.set_schedule_host_handler(requests.put)
    return client, requests, identity, owner


def _request_schedule_list(client, requests, identity, owner):
    """提交一次真回合并等那条真 `scheduleHost.request` 交付。"""
    client.submit(
        Submission(identity, "submission:settle", {"text": "list", "sourceKind": "ui"}),
        schedule_owner=owner,
    )
    try:
        return requests.get(timeout=10)
    except Empty:
        client.close()
        pytest.fail(f"no schedule frame: {client.failure!r}")


def _live_schedule_reply(tmp_path):
    """真实 Harness 上的一次 `schedule.list`：回包请求与回执都是线上真帧。

    队列用客户端默认容量（1024）：本流程只发个位数事件，不会自然溢出，于是"满"只可能
    由用例自己在写钩子里造出来——容量 1 会让溢出抢在 `respond` 之前发生，`consume` 输掉
    后回包合法返回 `False`（见 `main-settlement-diagnose.log`）。
    """
    client, requests, identity, owner = _live_client(tmp_path)
    return client, _request_schedule_list(client, requests, identity, owner)


def _hold_the_ack(client, monkeypatch):
    """把真实 ACK 的分发钉在闸门上：`seen`/`dispatched` 让测试决定它在什么时候结算。"""
    dispatch = client._dispatch
    seen, released, dispatched = Event(), Event(), Event()

    def dispatch_through_the_gate(frame):
        held = (frame.get("result") or {}).get("kind") == "scheduleHost"
        if held:
            seen.set()
            assert released.wait(10), "the ACK was never released"
        dispatch(frame)
        if held:
            dispatched.set()

    monkeypatch.setattr(client, "_dispatch", dispatch_through_the_gate)
    return seen, released, dispatched


def test_an_ack_that_settled_before_my_lock_wins_the_reply(tmp_path, monkeypatch):
    """ACK 已取走并结算成功时，等够截止的那条线程不能再宣布超时。

    顺序被闸门钉死：真帧写出 → H 的真 ACK 被挡在分发口 → 调用线程等到截止、停在取锁
    之前 → ACK 在临界区里取走条目、写结果、置 event → 调用线程拿到 True。
    """
    client, request = _live_schedule_reply(tmp_path)
    gate = _ClaimGate(hold=True)
    monkeypatch.setattr(client, "_pending_lock", gate)
    ack_seen, ack_released, ack_dispatched = _hold_the_ack(client, monkeypatch)
    transport_write = client.transport.write_schedule

    def write_then_arm(frame, deadline, stop):
        transport_write(frame, deadline, stop)      # 真写：H 会回一张真 ACK
        gate.arm()                                  # 我这条线程一到结算点就停住

    monkeypatch.setattr(client.transport, "write_schedule", write_then_arm)
    client.request_timeout = 0.4        # 本地预算就是这次回包的截止（线上的有效期更远）
    worker, outcomes = _run_in_worker(lambda: client.respond_schedule_host(request, RECEIPT))
    try:
        assert ack_seen.wait(10), "H never answered the frame that was really written"
        assert gate.blocked.wait(10), "the deadline never expired, so there is nothing to order"
        ack_released.set()              # ACK 先在临界区里取走条目并写好结果
        assert ack_dispatched.wait(10), "the ACK never settled the entry"
        gate.released.set()
        worker.join(10)
        assert not worker.is_alive(), "the reply never settled"
        assert outcomes.get_nowait() is True
        assert not client._pending
        assert client.failure is None
    finally:
        ack_released.set()
        gate.released.set()
        client.close()


def test_a_late_ack_does_not_resurrect_a_reply_the_deadline_settled(tmp_path, monkeypatch):
    """方向反过来：截止先取走条目，之后到的真 ACK 既不改写那条结果也不判死连接。"""
    client, request = _live_schedule_reply(tmp_path)
    ack_seen, ack_released, ack_dispatched = _hold_the_ack(client, monkeypatch)
    monkeypatch.setattr(client, "_pending_lock", _ClaimGate(hold=False))
    client.request_timeout = 0.4
    worker, outcomes = _run_in_worker(lambda: client.respond_schedule_host(request, RECEIPT))
    try:
        assert ack_seen.wait(10)
        worker.join(10)
        assert not worker.is_alive()
        error = outcomes.get_nowait()
        assert isinstance(error, HarnessTimeout), error
        assert not client._pending
        ack_released.set()
        assert ack_dispatched.wait(10)
        assert client.failure is None               # 迟到的 ACK 不是连接级故障
        assert not client._pending                   # 也不复活已经清算的条目
        assert not client.respond_schedule_host(request, RECEIPT)
    finally:
        ack_released.set()
        client.close()


@pytest.mark.parametrize("winner", ["ack", "failure", "base-exception"])
def test_real_schedule_ack_and_write_exception_have_one_winner(tmp_path, monkeypatch, winner):
    from pet.harness_client.errors import HarnessTransportClosed

    class Interrupted(BaseException):
        pass

    client, request = _live_schedule_reply(tmp_path)
    seen, released, dispatched = _hold_the_ack(client, monkeypatch)
    real_write = client.transport.write_schedule
    writes, entries = [], []
    interrupted = Interrupted("system-level interruption after the real write")

    def lose_write_receipt(frame, deadline, stop):
        with client._pending_lock:
            entry, = client._pending.values()
        entries.append(entry)
        writes.append(frame)
        real_write(frame, deadline, stop)
        assert seen.wait(10), "H did not send a real ACK"
        if winner != "failure":
            released.set()
            assert dispatched.wait(10)
            with client._pending_lock:
                assert not client._pending and entry.event.is_set()
                assert entry.error is None and entry.result["accepted"] is True
        if winner == "base-exception":
            raise interrupted
        raise OSError("lost the local write receipt")

    monkeypatch.setattr(client.transport, "write_schedule", lose_write_receipt)
    worker, outcomes = _run_in_worker(lambda: client.respond_schedule_host(request, RECEIPT))
    try:
        worker.join(15)
        assert not worker.is_alive()
        outcome = outcomes.get_nowait()
        assert isinstance(client.failure, HarnessTransportClosed)
        assert isinstance(client.failure.__cause__, OSError) or winner == "base-exception"
        assert not client.connection_usable and not client._pending
        assert not client.respond_schedule_host(request, RECEIPT)
        assert len(writes) == 1
        entry, = entries
        if winner == "failure":
            assert outcome is client.failure and entry.error is outcome
            released.set()
            assert dispatched.wait(10), "the late real ACK never reached dispatch"
            assert not client._pending and entry.error is outcome and entry.result is None
        elif winner == "base-exception":
            assert outcome is interrupted
        else:
            assert outcome is True, outcome
    finally:
        released.set()
        client.close()
        worker.join(10)


def test_a_zero_byte_reply_timeout_reports_the_first_published_failure(tmp_path, monkeypatch):
    """过了写前 gate、一字节没写出去、溢出线程已发布首发 Backpressure 并清算 pending。

    回包必须以**同一个**首发 failure 结束，而不是那条更晚的超时。超时对象用传输层自己
    的构造器给出（`written == 0` 是"确知一字节都没出去"的唯一证据，同一条件下真实
    stdio 写的形状见 `test_a_schedule_write_says_whether_any_byte_left_the_client`）。

    前件不靠时序运气，靠两道真实闸门：
    - 真实 reader 在 `scheduleHost.request` 交付后被 `_ReaderBarrier` 停住（与既有 A 用例
      同一手法，且在 `submit` 之前装好）⇒ 人工填满之后的**唯一**溢出者只能是下面的测试
      publisher，不会出现"测试 publisher 看见 `_overflow` 已非空就退出、真实 reader 才是
      真正的溢出者"这种双发布者交错；
    - 能进到写钩子本身就证明 `consume` 已赢、回包 pending 已登记、写前 gate 已过。
    """
    client, requests, identity, owner = _live_client(tmp_path)
    barrier = _ReaderBarrier()
    barrier.install(client, monkeypatch)                 # 必须在 submit 之前装好
    settled = []
    notices = SimpleQueue()
    client.subscribe(lambda event: notices.put(event.kind)
                     if getattr(event, "kind", None) in {"client_overflow", "disconnect"} else None)
    zero_byte_timeout = _schedule_deadline_miss("stdio schedule write timed out", 0)

    def overflow_first(frame, deadline, stop):
        # 进到这里 = consume 已赢 + 回包 pending 已登记 + 写前 gate 已过。
        assert len(client._pending) == 1
        assert client._overflow is None and client.failure is None
        assert not client._schedule_stop.is_set()
        assert barrier.delivered.is_set() and not barrier.released.is_set(), "the reader was not parked"
        while not client._queue.full():
            client._publish(ServerNotice(kind="test_event", params={}))     # 满 ≠ 溢出
        publisher = threading.Thread(
            target=lambda: client._publish(ServerNotice(kind="test_event", params={})))
        publisher.start()
        publisher.join(10)
        assert not publisher.is_alive()
        snapshot = (client._overflow, client.failure, client._schedule_stop.is_set(),
                    list(client._pending))
        settled.append(snapshot)
        # 真实溢出者已经清算完毕（首发 failure/stop 已发布、pending 已清空）才继续：
        # 这一行是"reader 尚未放行"的确定性证据，不是绿率。
        assert snapshot[0] is snapshot[1] is not None and snapshot[2] and not snapshot[3], snapshot
        # The paired notification waits for this writer to release the lock.
        assert notices.empty()
        raise zero_byte_timeout

    monkeypatch.setattr(client.transport, "write_schedule", overflow_first)
    try:
        request = _request_schedule_list(client, requests, identity, owner)
        assert barrier.delivered.wait(10), "the real reader never delivered the schedule request"
        # 前件：请求还在通道里（没有被溢出撤销），客户端还没有首发故障。
        assert client.schedule_host_is_current(request)
        assert client._overflow is None and client.failure is None
        with pytest.raises(HarnessBackpressure) as raised:
            client.respond_schedule_host(request, RECEIPT)
        overflow, failure, stopped, pending = settled[0]
        assert overflow is failure is not None and stopped and not pending
        assert raised.value is overflow is client.failure
        assert raised.value.__cause__ is zero_byte_timeout
        assert [notices.get(timeout=5), notices.get(timeout=5)] == ["client_overflow", "disconnect"]
        with pytest.raises(HarnessBackpressure) as first:
            client.next_event(timeout=0)
        assert first.value is raised.value
        assert not client._pending
    finally:
        barrier.release()
        client.close()


class _ClosedMidWrite(_RecordingTransport):
    """回包正在写的时候显式 close 抢进来：只置 stop/closed，**不发布** failure。"""

    def __init__(self):
        super().__init__()
        self.client = None

    def write_schedule(self, data, deadline, stop):
        self.client._closed.set()
        self.client._schedule_stop.set()
        raise _schedule_deadline_miss("stdio schedule write timed out", 0)


def test_an_explicit_close_never_manufactures_a_failure_for_a_zero_byte_reply():
    """对照组：显式 close 没有首发 failure，零字节回包照旧只报自己的超时。"""
    transport = _ClosedMidWrite()
    client = _reply_client(transport=transport)
    transport.client = client
    request = _consumable(client, remaining=30)
    with pytest.raises(HarnessTimeout):
        client.respond_schedule_host(request, {"status": "listed"})
    assert client.failure is None


@pytest.mark.parametrize('remaining,local_budget,expected', [
    # supervisor 自己不传 `request_timeout` 时用的是 `DEFAULT_REQUEST_TIMEOUT_S`
    # （125 000 ms = 用户决策 TTL 120 s + 5 s 传输余量，单条 RPC 的回答预算，不是回合上限）；
    # 线上有效期比它远，预算就是它。
    pytest.param(600.0, None, DEFAULT_REQUEST_TIMEOUT_S, id='supervisor-default'),
    pytest.param(60.0, 0.5, 0.5, id='injected-half-second'),
    pytest.param(0.25, 0.5, 0.25, id='earlier-wire-deadline'),
])
def test_schedule_reply_deadline_uses_supervisor_budget_or_earlier_wire_deadline(
        tmp_path, monkeypatch, remaining, local_budget, expected):
    from dataclasses import replace

    from pet.harness_client import client as client_module
    from pet.harness_client import schedule_host as schedule_module
    from pet.harness_client.supervisor import HarnessSupervisor

    class FixedClock(datetime):
        @classmethod
        def now(cls, tz=None):
            instant = datetime(2026, 1, 1, tzinfo=timezone.utc)
            return instant.astimezone(tz) if tz is not None else instant.replace(tzinfo=None)

    options = {} if local_budget is None else {'request_timeout': local_budget}
    supervisor = HarnessSupervisor(tmp_path, client_kwargs={'features': [FEATURE]}, **options)
    transport = _RecordingTransport()
    client = supervisor._new_client(transport, client_kind='pet', profile_id='profile:reply')
    client.hello = SimpleNamespace(instance_id='instance:reply', instance_epoch=1,
                                   features_accepted=('scheduleHost.v1',), instance_facts=None)
    request = _consumable(client, remaining=remaining)
    request = replace(request, deadline=FixedClock.now(timezone.utc) + timedelta(seconds=remaining))
    client._schedule_host._active[request.request_id] = request
    seen = []

    def reject_before_write(_frame, deadline, _stop):
        seen.append(deadline)
        raise _schedule_deadline_miss('budget captured without writing', 0)

    monkeypatch.setattr(client_module, 'datetime', FixedClock)
    monkeypatch.setattr(schedule_module, 'datetime', FixedClock)
    monkeypatch.setattr(transport, 'write_schedule', reject_before_write)
    before = monotonic()
    with pytest.raises(HarnessTimeout, match='budget captured'):
        client.respond_schedule_host(request, RECEIPT)
    after = monotonic()
    deadline, = seen
    assert before + expected <= deadline <= after + expected
    assert not transport.frames and client.failure is None


# --- 票锁：合法 claim 不得被后来的失效伪造回滚；失效先赢时每个 waiter 都已撤权 ---------
#
# `schedule_host.AdmissionTicket` 是这条规则唯一的执行点：claim 与撤权必须是同一把
# 票锁上的两次状态迁移。产品侧还有一条不能省的时序——连接失效时**同步**封口并从
# 通道的 `_active` 里撤掉未领取的票；通知回调只是事后广播，任何外部 observer 卡死
# 都不能决定已领取请求的归宿。

_SCHEDULE_WAITER_ARGS = {"action": "notify", "text": "drink water", "when": 300}


def test_schedule_ticket_claim_and_revocation_are_transitions_on_one_lock(monkeypatch):
    from pet.scheduler.host_operations import AdmissionTicket

    class RecordingLock:
        """只记录谁在什么时候拿到了票锁，真锁语义一行不改。"""

        def __init__(self):
            self._real = threading.Lock()
            self.acquired = []

        def acquire(self, *args, **kwargs):
            self.acquired.append(threading.current_thread())
            return self._real.acquire(*args, **kwargs)

        def release(self):
            self._real.release()

        def __enter__(self):
            self.acquire()
            return self

        def __exit__(self, *_):
            self.release()
            return False

    lock = RecordingLock()
    monkeypatch.setattr(AdmissionTicket, "_lock", lock)
    claimed, revoked = AdmissionTicket(), AdmissionTicket()
    assert AdmissionTicket.claim_group({claimed}, {claimed}) == {claimed}
    assert not claimed.current()
    assert revoked.revoke() is True
    assert len(lock.acquired) >= 2, "claim and revocation did not share the ticket lock"


def _attach_schedule_request(client, index=0):
    """把一个带真票的请求放进真通道的 `_active`（只缺 on-wire 的收帧步骤）。"""
    from pet.harness_client.schedule_host import ScheduleHostRequest

    identity = SessionIdentity("profile:reply", "backend:reply", "session:reply", "branch:main")
    correlation = f"{index:064x}"
    request = ScheduleHostRequest(
        identity=identity, turn_id="turn:reply", operation_id=f"operation:wait-{index}",
        request_id=f"request:schedule-{correlation}", correlation_id="sha256:" + correlation,
        workspace_id="workspace:reply", verb="create", arguments={},
        deadline=datetime.now(timezone.utc) + timedelta(seconds=120), owner=None,
    )
    client._schedule_host._active[request.request_id] = request
    return request


def _schedule_ticket_client(count=1):
    client = _reply_client()
    return client, [_attach_schedule_request(client, index) for index in range(count)]


def _waiter_context(host, request, index):
    from dataclasses import replace

    return replace(
        host.ctx,
        operation_id=f"op:waiter-{index}",
        deadline=host.clock() + timedelta(seconds=120),
        admission_ticket=request.admission_ticket,
        still_current=request.admission_ticket.current,
    )


def _assert_unclaimed_cancel_did_not_commit(before_bytes, before_enabled, host, waiters):
    """The refused cancel may leave audit receipts for its unclaimed operations, but it
    must not touch business state and must not write a committed cancel/disable receipt.

    Stronger than raw file equality and narrower than "anything goes": the tasks array is
    compared verbatim, every pre-existing receipt is unchanged, and each added receipt may
    only be the pending/withdrawn audit trail of the operations that were never claimed.
    """
    import json

    def canonical(value):
        return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))

    before = json.loads(before_bytes)
    after = json.loads(host.disk.tasks_path.read_bytes())
    assert {key: value for key, value in after.items() if key != "host_receipts"} == {
        key: value for key, value in before.items() if key != "host_receipts"
    }, "the tasks document outside host_receipts changed"
    assert canonical(after["tasks"]) == canonical(before["tasks"]), "the tasks array changed"
    task, before_task = after["tasks"][0], before["tasks"][0]
    assert task == before_task
    for field in ("task_id", "schedule", "state", "host_owner", "host_source"):
        assert task[field] == before_task[field], f"the refused cancel changed task {field}"
    assert host.app.config.get("scheduler_enabled") == before_enabled

    before_receipts = before.get("host_receipts", {})
    after_receipts = after.get("host_receipts", {})
    for key, row in before_receipts.items():
        assert after_receipts.get(key) == row, f"the refused cancel rewrote receipt {key}"
    added = {key: row for key, row in after_receipts.items() if key not in before_receipts}
    assert len(added) <= waiters, f"unclaimed operations wrote {len(added)} receipts"
    for key, row in added.items():
        assert row.get("status") in {"pending", "withdrawn"}, (key, row)
        assert row.get("task_id") == "", (key, row)
        assert row.get("enabled_changed") is False, (key, row)
    assert len({row.get("digest") for row in added.values()}) <= 1
    assert len({row.get("intent") for row in added.values()}) <= 1
    target = task["task_id"]
    assert not any(row.get("status") == "cancelled" and row.get("task_id") == target
                   for row in after_receipts.values()), "an effective cancel receipt was written"


@pytest.mark.parametrize("verb", ["create", "cancel"])
def test_connection_failure_withdraws_unclaimed_tickets_before_any_observer(host, qtbot, verb):
    """失效先赢：observer 永不放行，两个 waiter 也已 withdrawn、零业务写。

    `cancel_schedule_io` 是产品自己的失效入口（Qt quit 与 supervisor 收口都走它）。
    测试把它的通知工作线程挡在写锁上——正是"外部 observer 还没放行"的那一刻。
    """
    from PySide6.QtWidgets import QApplication

    args = dict(_SCHEDULE_WAITER_ARGS)
    if verb == "cancel":
        created = host.ops.submit(host.ctx, "create", dict(_SCHEDULE_WAITER_ARGS))
        _click(_card(qtbot))
        args = {"taskId": _result(qtbot, created).task_id}
    client, requests = _schedule_ticket_client(2)
    observer_entered = Event()
    client.observe_schedule_disconnect(lambda _client: observer_entered.set())
    before = host.disk.tasks_path.read_bytes() if verb == "cancel" else None
    before_enabled = host.app.config.get("scheduler_enabled") if verb == "cancel" else None
    futures = [host.ops.submit_transport(_waiter_context(host, request, index), verb, args)
               for index, request in enumerate(requests)]
    qtbot.waitUntil(lambda: QApplication.activeModalWidget() is not None)
    qtbot.waitUntil(lambda: host.ops._pending is not None and len(host.ops._pending.waiters) == 2)
    assert all(not future.done() for future in futures)
    assert client._write_lock.acquire(timeout=1)
    try:
        client.cancel_schedule_io()
        # 今天这里会超时：票只在被挡住的通知 daemon 里撤。
        qtbot.waitUntil(lambda: all(future.done() for future in futures))
        assert [future.result().status for future in futures] == ["withdrawn", "withdrawn"]
        assert QApplication.activeModalWidget() is None
        assert not observer_entered.is_set(), "withdrawal waited for the gated external observer"
        assert all(not request.admission_ticket.current() for request in requests)
        assert not client._schedule_host._active
        if verb == "cancel":
            _assert_unclaimed_cancel_did_not_commit(before, before_enabled, host, len(futures))
        else:
            assert host.disk.load_tasks().value == []
            assert not host.app.config.get("scheduler_enabled")
    finally:
        client._write_lock.release()
        client.close()
        QApplication.processEvents()
        dialog = QApplication.activeModalWidget()
        if dialog is not None:
            dialog.reject()


def test_a_legally_claimed_operation_is_not_rolled_back_by_later_invalidation(host, qtbot):
    """claim 先赢：已经点过确认并提交的业务写保持原回执，不因随后的失效被"回滚"。"""
    from PySide6.QtWidgets import QApplication

    client, requests = _schedule_ticket_client(2)
    client.observe_schedule_disconnect(lambda _client: None)
    futures = [host.ops.submit_transport(_waiter_context(host, request, index), "create",
                                         dict(_SCHEDULE_WAITER_ARGS))
               for index, request in enumerate(requests)]
    qtbot.waitUntil(lambda: host.ops._pending is not None and len(host.ops._pending.waiters) == 2)
    _click(_card(qtbot))
    first = _result(qtbot, futures[0])
    assert first.status == "created"
    assert _result(qtbot, futures[1]) == first
    before = host.disk.tasks_path.read_bytes()
    assert client._write_lock.acquire(timeout=1)
    try:
        client.cancel_schedule_io()
        qtbot.waitUntil(lambda: client.failure is not None)
        assert [future.result() for future in futures] == [first, first]
        assert host.disk.tasks_path.read_bytes() == before
        assert len(host.disk.load_tasks().value) == 1
        states = {request.admission_ticket._state for request in requests}
        assert states == {"committed"}, f"a legally claimed ticket changed state: {states}"
    finally:
        client._write_lock.release()
        client.close()
        QApplication.processEvents()
        dialog = QApplication.activeModalWidget()
        if dialog is not None:
            dialog.reject()


# --- 通知资源：进程级有界、可观察降级、terminal 栅栏 -------------------------------
#
# 契约（测试只读这一份声明，不钉任意线程数）：
#   pet.harness_client.client.SCHEDULE_NOTIFY_CAPACITY   进程内在途通知上限
#   pet.harness_client.client.schedule_notification_stats()
#       {"pending", "active", "delivered", "degraded"}；每条通知恰好落在其中一格，
#       容量满 / worker 起不来都记 degraded（显式降级），不 inline 兜底、不静默丢。


def _notification_contract():
    from pet.harness_client import client as client_module

    capacity = getattr(client_module, "SCHEDULE_NOTIFY_CAPACITY", None)
    stats = getattr(client_module, "schedule_notification_stats", None)
    if not isinstance(capacity, int) or capacity <= 0 or not callable(stats):
        pytest.fail(
            "schedule disconnect notifications declare no single process-wide capacity: "
            "expected client.SCHEDULE_NOTIFY_CAPACITY and client.schedule_notification_stats()"
        )
    return capacity, stats


def _notifier_threads():
    return [thread for thread in threading.enumerate()
            if thread.name == "harness-schedule-disconnect" and thread.is_alive()]


def _stats_delta(before, after):
    return {key: after[key] - before[key] for key in ("pending", "active", "delivered", "degraded")}


def test_failed_schedule_reconnections_keep_notification_workers_bounded(qtbot):
    capacity, stats = _notification_contract()
    release = Event()
    entered = []
    caller = threading.current_thread()

    def observer(client):
        entered.append((client, threading.current_thread()))
        assert release.wait(10)

    clients = [_reply_client() for _ in range(capacity + 2)]
    for client in clients:
        client.observe_schedule_disconnect(observer)
    qtbot.waitUntil(lambda: stats()["active"] == 0 and stats()["pending"] == 0)
    before = stats()
    try:
        for client in clients:
            client.cancel_schedule_io()
        for client in clients:
            assert client.failure is not None
            assert client._schedule_stop.is_set()
        alive = _notifier_threads()
        assert len(alive) <= capacity, f"{len(alive)} notifier threads for capacity {capacity}"
        snapshot = stats()
        assert snapshot["active"] <= capacity
        assert sum(_stats_delta(before, snapshot).values()) == len(clients)
        qtbot.waitUntil(lambda: len(entered) + _stats_delta(before, stats())["degraded"] >= 1)
        assert len(entered) <= capacity
        assert all(thread is not caller for _, thread in entered), "notification ran inline on the caller"
    finally:
        release.set()
        for client in clients:
            client.close()


def test_late_subscribers_after_failure_share_the_same_notification_bound(qtbot):
    from pet.harness_client.client import ConnectionDisconnected

    capacity, stats = _notification_contract()
    client = _reply_client()
    release = Event()
    calls = {}
    subscribe_thread = threading.current_thread()

    def initial(_client):
        calls.setdefault(-1, []).append((None, threading.current_thread()))
        assert release.wait(10)

    def make(index):
        def callback(item):
            calls.setdefault(index, []).append((item, threading.current_thread()))
            assert release.wait(10)
        return callback

    client.observe_schedule_disconnect(initial)
    qtbot.waitUntil(lambda: stats()["active"] == 0 and stats()["pending"] == 0)
    before = stats()
    client.cancel_schedule_io()
    total = 1 + capacity + 3
    try:
        for index in range(capacity + 3):
            client.subscribe(make(index))
        assert len(_notifier_threads()) <= capacity
        release.set()
        qtbot.waitUntil(lambda: stats()["pending"] == 0 and stats()["active"] == 0)
        snapshot = stats()
        delta = _stats_delta(before, snapshot)
        assert sum(delta.values()) == total, delta
        assert all(len(values) <= 1 for values in calls.values()), "a late subscriber got the terminal twice"
        assert len(calls) + delta["degraded"] == total
        assert all(isinstance(item, ConnectionDisconnected)
                   for values in calls.values() for item, _ in values if item is not None)
        assert all(thread is not subscribe_thread for values in calls.values() for _, thread in values)
    finally:
        release.set()
        client.close()


def test_terminal_delivery_fences_ordinary_frames_and_never_reenters(qtbot):
    from pet.harness_client.client import ConnectionDisconnected
    from pet.harness_client.errors import HarnessTransportClosed

    client = _reply_client()
    entered, release_first = Event(), Event()
    seen = []
    state = {"concurrent": 0, "peak": 0}

    def subscriber(item):
        state["concurrent"] += 1
        state["peak"] = max(state["peak"], state["concurrent"])
        seen.append(item)
        try:
            if len(seen) == 1:
                entered.set()
                assert release_first.wait(10)
        finally:
            state["concurrent"] -= 1

    client.subscribe(subscriber)
    first = threading.Thread(target=lambda: client._publish(ServerNotice(kind="frame", params={})),
                             name="schedule-frame-publisher", daemon=True)
    first.start()
    assert entered.wait(5), "the first ordinary frame was never delivered"
    published = Event()

    def terminate():
        notify = client._publish_failure(HarnessTransportClosed("terminal fence"))
        published.set()
        assert notify is not None
        notify()

    helper = threading.Thread(target=terminate, name="schedule-terminal-publisher", daemon=True)
    helper.start()
    try:
        assert published.wait(5)
        release_first.set()
        first.join(10)
        helper.join(10)
        assert not first.is_alive() and not helper.is_alive()
        assert state["peak"] == 1, "the terminal was delivered concurrently with an in-flight frame"
        assert sum(isinstance(item, ConnectionDisconnected) for item in seen) == 1
        before = len(seen)
        client._publish(ServerNotice(kind="after-terminal", params={}))
        assert len(seen) == before, "an ordinary frame was delivered after the terminal"
    finally:
        release_first.set()
        client.close()


def test_final_diagnostic_and_terminal_share_the_in_flight_frame_fence():
    client = _reply_client()
    entered, release, terminal = Event(), Event(), Event()
    seen = []
    active = peak = 0

    def subscriber(item):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        try:
            if item.kind == "frame":
                entered.set()
                assert release.wait(10)
                seen.append("frame exited")
            else:
                seen.append(item.kind)
                if item.kind == "client_overflow":
                    raise RuntimeError("diagnostic callback failed")
                terminal.set()
        finally:
            active -= 1

    client.subscribe(subscriber)
    error = HarnessBackpressure("test overflow")
    publisher, frame_result = _run_in_worker(
        lambda: client._publish(ServerNotice(kind="frame", params={})))
    terminator = None
    try:
        assert entered.wait(5)
        terminator, failure_result = _run_in_worker(lambda: client._fail(
            error, final_notice=ServerNotice(kind="client_overflow", params={"resync": "full_required"})))
        terminator.join(5)
        assert not terminator.is_alive(), "schedule failure waited on the parked subscriber"
        assert failure_result.get_nowait() is None
        assert client.failure is error and not client._queue.full()
        release.set()
        publisher.join(5)
        assert not publisher.is_alive() and frame_result.get_nowait() is None
        assert terminal.wait(5)
        assert seen == ["frame exited", "client_overflow", "disconnect"]
        assert peak == 1
    finally:
        release.set()
        publisher.join(10)
        if terminator is not None:
            terminator.join(10)
        client.close()


@pytest.mark.parametrize("mode", ["start-raises", "started-without-receipt"])
def test_notification_worker_loss_is_explicit_and_never_inline(monkeypatch, qtbot, mode):
    _, stats = _notification_contract()
    client = _reply_client()
    calls = []
    caller = threading.current_thread()
    client.observe_schedule_disconnect(lambda _client: calls.append(threading.current_thread()))
    real_start = threading.Thread.start
    started = []

    def start(thread):
        if thread.name != "harness-schedule-disconnect":
            return real_start(thread)
        started.append(thread)
        if mode == "start-raises":
            raise RuntimeError("injected worker start failure")
        return None  # start() reports success; the worker never runs and no receipt arrives

    qtbot.waitUntil(lambda: stats()["active"] == 0 and stats()["pending"] == 0)
    before = stats()
    with monkeypatch.context() as patch:
        patch.setattr(threading.Thread, "start", start)
        client.cancel_schedule_io()
    try:
        assert started, "the product did not even try to dispatch the notification"
        assert client.failure is not None and client._schedule_stop.is_set()
        assert not calls, "the notification fell back inline on the caller thread"
        delta = _stats_delta(before, stats())
        assert sum(delta.values()) == 1, delta
        assert delta["degraded"] + delta["pending"] >= 1, (
            f"a {mode} notification was silently dropped: {delta}")
        assert len(calls) <= 1
    finally:
        client.close()


def test_a_workspace_less_connection_still_receives_its_schedule_frames():
    """空工作区是"这条连接没有工作区"，不是"这条帧不该来"。

    旧实现把 `not workspace` 也当成丢弃条件，于是无工作区会话的 `schedule.create` 到了
    传输层就静默消失——引擎等不到回执，用户只看到一次没有回音的提醒请求。现在只核对
    "帧里的工作区与本连接自报的一致"，空串也一致。
    """
    from pet.harness_client.schedule_host import ScheduleHostChannel

    channel = ScheduleHostChannel()
    seen = []
    channel.set_handler(seen.append)
    identity = SessionIdentity("profile:bare", "backend:bare", "session:bare", "branch:main")
    client = SimpleNamespace(
        instance_id="instance:bare", instance_epoch=3,
        hello=SimpleNamespace(features_accepted=("scheduleHost.v1",),
                              instance_facts=SimpleNamespace(workspace_id="")),
    )
    channel.note_submit({"kind": "submit", "receipt": {"turnId": "turn:bare"}}, identity, owner=object())
    correlation = "sha256:" + "a" * 64
    channel.receive(client, {
        "identity": identity.to_wire(instance_id="instance:bare", instance_epoch=3,
                                     turn_id="turn:bare", operation_id="operation:bare",
                                     request_id=f"request:schedule-{'a' * 64}"),
        "correlationId": correlation, "workspaceId": "", "verb": "list",
        "arguments": {"scope": "global"},
        "deadline": (datetime.now(timezone.utc) + timedelta(seconds=30)).isoformat(),
    })
    assert [request.workspace_id for request in seen] == [""]
    assert seen[0].verb == "list"
