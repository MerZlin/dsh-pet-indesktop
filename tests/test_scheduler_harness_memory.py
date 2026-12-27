import sqlite3
from contextlib import closing, contextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from queue import Empty, SimpleQueue
from threading import Event
from time import perf_counter
from types import SimpleNamespace

import psutil

import pytest
from PySide6.QtCore import QCoreApplication, QEvent
from PySide6.QtWidgets import QWidget
from shiboken6 import isValid

from pet.assistant.harness_schedule_memory import product_identity
from pet.harness_client import HarnessClient
from pet.harness_client.errors import HarnessTimeout
from pet.harness_client.supervisor import release_shared_supervisor, shared_supervisor
from pet.scheduler import engine, model, service as service_module, timeline
from pet.scheduler.harness_receipts import publication
from tests.scheduler_harness import FakeDelivery, Harness, MutableClock
from pet.scheduler.harness_memory_action import request_for
from tests.test_harness_client_schedule import FEATURE, _DONE, _submit, _tools
from tests.test_harness_client_support import child_env, harness_binary, make_identity, payloads, write_script
from tests.test_scheduler_host_operations import _card, _click, _result
from tests.test_scheduler_host_operations import host as host
from tests.test_scheduler_host_operations import qtbot as qtbot


def _take_request(client, identity, suffix):
    assert FEATURE["name"] in client.hello.features_accepted
    client.attach(identity)
    inbox = SimpleQueue()
    client.set_schedule_host_handler(inbox.put)
    owner, submitted = _submit(client, identity, suffix)
    try:
        frame = inbox.get(timeout=15)
    except Empty:
        results = payloads(client.projection(identity), "tool_result")
        pytest.fail(f"schedule request did not reach Python: turn={submitted.turn_id}, "
                    f"tool_outcomes={[(row.get('outcome'), row.get('summary')) for row in results]}, "
                    f"connection_failed={client.failure is not None}")
    assert frame.owner is owner and frame.turn_id == submitted.turn_id
    return inbox, frame


def _host_context(host, root, client, frame):
    identity = frame.identity
    return replace(host.ctx, profile_id=identity.profile_id, backend_id=identity.backend_id,
                   product_id=product_identity(host.app.config), store_id=root.as_posix(),
                   workspace_id=frame.workspace_id, session_id=identity.session_id, branch_id=identity.branch_id,
                   turn_id=frame.turn_id, operation_id=frame.operation_id, receipt_token=frame.receipt_token,
                   still_current=lambda: client.schedule_host_is_current(frame))


@pytest.mark.parametrize("mode,text", [("present", "Save original workspace fact"),
                                        ("absent", "Do not apply while absent"),
                                        ("lost-response", "保留确认的事实"),
                                        ("deleted", "Do not recreate deleted workspace"),
                                        ("cancelled", "Do not write after cancellation"),
                                        ("other-workspace", "Still write to A while B is active"),
                                        ("store-replaced", "Never use the replacement store"),
                                        ("kill-before", "Store must have no write"),
                                        ("kill-after", "Store commit survives kill"),
                                        ("toggle-after-commit", "Store commit survives scheduler toggle"),
                                        ("projection-full", "Store commit survives projection pressure"),
                                        ("locked", "Session suspend blocks memory"),
                                        ("hidden", "Hidden presentation does not own scheduling"),
                                        ("destroyed", "Destroyed presentation does not own scheduling"),
                                        ("domain-recreated", "Deleted binding must stay revoked")])
def test_due_host_memory_uses_original_store_without_panel(host, qtbot, tmp_path, monkeypatch, request, mode, text):
    finalizer = request.addfinalizer
    binary = harness_binary()
    if binary is None:
        pytest.skip("pet-harness is not built")
    root = Path(host.app.config.dir) / "harness" / "store"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    workspace_id = "workspace:scheduled"
    args = {"action": "remember", "text": text, "when": 60}
    script = write_script(tmp_path, [_tools(("schedule.create", args)), _DONE])
    profile = "profile:local"
    with closing(HarnessClient.open_stdio(str(root), binary=str(binary), script=str(script), workspace=str(workspace),
                                        profile_id=profile, extra_args=["--workspace-id", workspace_id],
                                        env=child_env(tmp_path), features=[FEATURE])) as client:
        document = {"workspaceId": workspace_id, "canonicalPath": workspace.as_posix()}
        assert client.call("config.patch", {"namespace": "harness.execution", "expectedRevision": None,
                           "mutationId": "mutation:register-workspace", "patch": {"workspace": document,
                           "execTier": "workspace", "approvalMode": "ask",
                           "workspaces": [{**document, "formerPaths": []}]}})["revision"] == 1
        identity = make_identity("session:memory-due", profile=profile)
        inbox, frame = _take_request(client, identity, "remember")
        assert frame.workspace_id == workspace_id and frame.verb == "create" and inbox.empty()
        ctx = _host_context(host, root, client, frame)
        result = host.ops.submit(ctx, frame.verb, frame.host_arguments())
        _click(_card(qtbot))
        created = _result(qtbot, result)
        assert created.status == "created" and created.execution_available
        assert client.respond_schedule_host(frame, {"status": "created", "task_id": created.task_id})
        if mode == "domain-recreated":
            other = tmp_path / "replacement-workspace"
            other.mkdir()
            alternate = {"workspaceId": "workspace:other", "canonicalPath": other.as_posix()}
            for index, entry in enumerate((alternate, document), 1):
                settled = client.call("config.patch", {"namespace": "harness.execution", "expectedRevision": index,
                    "mutationId": f"mutation:domain-{index}", "patch": {"workspace": entry,
                        "workspaces": [{**entry, "formerPaths": []}]}})
                assert settled["revision"] == index + 1, settled
    if mode == "deleted":
        workspace.rmdir()
    if mode == "store-replaced":
        host.app.scheduler_service.publish_receipts()
        qtbot.waitUntil(lambda: host.app.scheduler_service.receipt_delivery_facts()["pending"] == 0)
        alternate = tmp_path / "replacement"
        with closing(HarnessClient.open_stdio(str(alternate), binary=str(binary), script=str(script), workspace=str(workspace),
                                              profile_id=profile, extra_args=["--workspace-id", workspace_id],
                                              env=child_env(tmp_path))) as fresh:
            fresh.ping()
        with closing(sqlite3.connect(alternate / "harness.sqlite3")) as source, closing(
            sqlite3.connect(root / "harness.sqlite3"),
        ) as target:
            source.backup(target)
        with closing(HarnessClient.open_stdio(str(root), binary=str(binary), script=str(script), workspace=str(workspace),
                                              profile_id=profile, extra_args=["--workspace-id", workspace_id],
                                              env=child_env(tmp_path))) as replacement:
            replacement.call("config.patch", {"namespace": "harness.execution", "expectedRevision": None,
                             "mutationId": "mutation:register-replacement", "patch": {"workspace": document,
                             "execTier": "workspace", "approvalMode": "ask",
                             "workspaces": [{**document, "formerPaths": []}]}})
    if mode == "other-workspace":
        publisher = host.app.scheduler_service._receipt_publisher
        qtbot.waitUntil(lambda: not publisher._running)
        other = tmp_path / "other"
        other.mkdir()
        supervisor = shared_supervisor(root.parent / "supervisor", binary=binary)
        finalizer(lambda: release_shared_supervisor(supervisor))
        lease = supervisor.acquire(profile, transport="stdio", root=root, workspace=other, script=script,
                                   extra_args=("--workspace-id", "workspace:other"), env=child_env(tmp_path))
        finalizer(lease.close)
    if mode in {"lost-response", "kill-before", "kill-after"}:
        real_call = HarnessClient.call

        def lose_result(client, method, params=None):
            if method != "memory.mutate":
                return real_call(client, method, params)
            if mode != "kill-before":
                real_call(client, method, params)
            if mode.startswith("kill-"):
                process = client.transport._proc
                process.kill()
                process.wait(timeout=10)
            raise HarnessTimeout("test interrupts the mutation round trip")

        monkeypatch.setattr(HarnessClient, "call", lose_result)
    if mode in {"toggle-after-commit", "projection-full"}:
        committed, release = Event(), Event()
        finalizer(release.set)
        real_call = HarnessClient.call

        def hold_after_commit(client, method, params=None):
            reply = real_call(client, method, params)
            if method == "memory.mutate":
                committed.set()
                assert release.wait(30)
            return reply

        monkeypatch.setattr(HarnessClient, "call", hold_after_commit)
    old_memory = Path(host.app.config.dir) / "memory.json"
    old_memory.write_bytes(b"legacy sentinel\r\n")
    service = host.app._ensure_scheduler_service()
    service._presence_provider = lambda: engine.Presence(quiet=mode == "absent")
    if mode == "cancelled":
        assert service.cancel_task(created.task_id)
    if mode in {"hidden", "destroyed"}:
        panel = QWidget()
        host.window.assistant_panel = panel
        panel.show()
        assert panel.isVisible()
        if mode == "hidden":
            panel.hide()
            assert not panel.isVisible()
        else:
            panel.deleteLater()
            QCoreApplication.sendPostedEvents(panel, QEvent.Type.DeferredDelete)
            assert not isValid(panel)
    if mode == "locked":
        service.on_presence_change(True, "lock")
    task = service.task_by_id(created.task_id)
    planned = task["schedule"]["at_utc"]
    key = timeline.occurrence_key(created.task_id, planned)
    assert request_for(task, key, planned) == request_for(task, key, planned)
    assert request_for(task, "bad-occurrence", planned) is None
    process = psutil.Process()
    rss_before = process.memory_info().rss
    host.clock.advance(60)
    start = perf_counter()
    service.replan_now()
    gui_ms = (perf_counter() - start) * 1000
    if mode == "toggle-after-commit":
        from pet.services.scheduler import set_scheduler_enabled

        try:
            assert committed.wait(20)
            assembly = host.app
            assert set_scheduler_enabled(assembly.config, False, assembly._ensure_scheduler_service)
            assembly._sync_scheduler_service()
            assert not service.timer.isActive()
            assert set_scheduler_enabled(assembly.config, True, assembly._ensure_scheduler_service)
            assert assembly.scheduler_service is service and service.started
        finally:
            release.set()
    if mode == "projection-full":
        try:
            assert committed.wait(60)
            with closing(sqlite3.connect(root / "harness.sqlite3")) as db, db:
                db.execute("""WITH RECURSIVE seed(i) AS (
                    SELECT 0 UNION ALL SELECT i+1 FROM seed WHERE i<16382
                ) INSERT INTO schedule_receipt
                    SELECT printf('%064x',i),digest,printf('%032x',i),'',phase,profile_id,backend_id,
                           product_id,workspace_id,session_id,branch_id,turn_id,operation_id,
                           planned_at,recorded_at,status,code
                    FROM schedule_receipt CROSS JOIN seed WHERE task_id=? AND phase='created'""",
                    (created.task_id,))
                assert db.execute("SELECT count(*) FROM schedule_receipt").fetchone() == (16_384,)
        finally:
            release.set()
    present = mode in {"present", "lost-response", "other-workspace", "kill-after", "hidden", "destroyed",
                       "toggle-after-commit", "projection-full"}
    status = {"deleted": "failed", "store-replaced": "failed", "domain-recreated": "failed", "absent": "waiting",
              "locked": "waiting", "kill-before": "outcome_unknown"}.get(mode, "executed")
    if mode == "cancelled":
        assert not service.runtime_of(created.task_id)["last_end"]
    else:
        qtbot.waitUntil(lambda: bool(service.runtime_of(created.task_id)["last_end"]), timeout_ms=20000)
        ending = service.runtime_of(created.task_id)["last_end"]
        assert ending["status"] == status, ending
        if mode in {"absent", "locked"}:
            assert ending["code"] == "waiting_return"
            assert service.runtime_of(created.task_id)["waiting_return"] == planned
            assert service.snapshot()[0]["last_end_text"] == "等待你返回后补做"
            with closing(sqlite3.connect((root / "harness.sqlite3").as_uri() + "?mode=ro", uri=True)) as db:
                assert db.execute("SELECT count(*) FROM memory_entries").fetchone()[0] == 0
                assert db.execute("SELECT count(*) FROM memory_changes").fetchone()[0] == 0
            service._presence_provider = lambda: engine.Presence()
            service.on_presence_change(False, "resume")
            qtbot.waitUntil(lambda: service.runtime_of(created.task_id)["last_end"].get("status") == "executed", timeout_ms=20000)
            assert service.runtime_of(created.task_id)["waiting_return"] == ""
            service.on_presence_change(False, "duplicate-resume")
            qtbot.waitUntil(lambda: not service._receipt_publisher._running)
        print(f"DUE {mode} wall_ms={(perf_counter()-start)*1000:.2f} qt_replan_ms={gui_ms:.2f} "
              f"product_rss_delta={process.memory_info().rss-rss_before}")
    assert old_memory.read_bytes() == b"legacy sentinel\r\n"
    with closing(sqlite3.connect((root / "harness.sqlite3").as_uri() + "?mode=ro", uri=True)) as db:
        expected_entries = [(workspace_id, text)] if present or mode in {"absent", "locked"} else []
        expected_changes = int(present or mode in {"absent", "locked"})
        assert db.execute("SELECT scope_id, text FROM memory_entries").fetchall() == expected_entries
        assert db.execute("SELECT count(*) FROM memory_changes").fetchone()[0] == expected_changes
    if mode in {"absent", "locked"}:
        service.on_presence_change(False, "duplicate-resume-after-write")
        qtbot.waitUntil(lambda: not service._receipt_publisher._running)
        with closing(sqlite3.connect((root / "harness.sqlite3").as_uri() + "?mode=ro", uri=True)) as db:
            assert db.execute("SELECT scope_id,text FROM memory_entries").fetchall() == [(workspace_id, text)]
            assert db.execute("SELECT count(*) FROM memory_changes").fetchone()[0] == 1
        service.on_presence_change(False, "duplicate-resume-after-write")
        with closing(sqlite3.connect((root / "harness.sqlite3").as_uri() + "?mode=ro", uri=True)) as db:
            assert db.execute("SELECT count(*) FROM memory_changes").fetchone()[0] == 1
    if mode == "store-replaced":
        return
    if mode == "other-workspace":
        assert lease.client.hello.instance_facts.workspace_id == "workspace:other"
        assert lease.client.ping()["kind"] == "ping"
    service.publish_receipts()
    qtbot.waitUntil(lambda: service.receipt_delivery_facts()["pending"] == 0)
    with closing(sqlite3.connect((root / "harness.sqlite3").as_uri() + "?mode=ro", uri=True)) as db:
        rows = db.execute("SELECT phase,status,workspace_id FROM schedule_receipt WHERE task_id=? ORDER BY phase",
                          [created.task_id]).fetchall()
    if mode == "cancelled":
        assert rows == [("cancelled", "cancelled", workspace_id), ("created", "created", workspace_id)]
    else:
        expected_receipt_status = "executed" if mode in {"absent", "locked"} else status
        assert rows == [("created", "created", workspace_id),
                        ("occurrence", expected_receipt_status, workspace_id)]


class _BusyEndpoint:
    """回执连接替身：**整轮**不可达（端点忙），之后正常受理。

    这是真机上"临时不可达"的形状：这一轮既没有 ack，也没拿到"容量已恢复"的证明，
    所以结算里既没有 id 也没有 clear——旧实现到这一步就停了，回执留在待投档里。
    """

    def __init__(self, owner, fail_rounds=1):
        self.instance_id = "instance:1"
        self.instance_epoch = 1
        self.hello = SimpleNamespace(instance_facts=SimpleNamespace(
            profile_id=owner["profile_id"], backend_id=owner["backend_id"], store_root=owner["store_id"]))
        self.fail_rounds = fail_rounds
        self.attempts = 0

    def call(self, method, body):
        if method == "scheduleHost.maintainProjection":
            if self.attempts <= self.fail_rounds:
                raise OSError("endpoint busy")
            return {"kind": "scheduleProjectionCapacity", **body,
                    "capacity": {"generation": 1, "receiptSlots": 1, "bindingSlots": 1}}
        assert method == "scheduleHost.publishReceipt"
        self.attempts += 1
        if self.attempts <= self.fail_rounds:
            raise OSError("endpoint busy")
        return {"kind": "scheduleReceipt", "outcome": "accepted"}


def _receipt_task(root):
    return {"task_id": "a" * 32, "kind": timeline.KIND_EVERY, "state": model.STATE_ENABLED,
            "host_owner": {"store_id": str(root), "profile_id": "profile:test",
                           "backend_id": "backend:test", "product_id": "product:test",
                           "workspace_id": "workspace:test"},
            "host_source": {"session_id": "session:test", "branch_id": "branch:test",
                            "turn_id": "turn:test", "operation_id": "op:test"},
            "host_receipt_token": "token:test"}


def test_a_transient_delivery_failure_is_retried_until_the_outbox_drains(qtbot, tmp_path):
    """一轮投递整个失败（没有 ack、也没有容量证明）之后，回执不能就此留在待投档。"""
    now = datetime(2031, 1, 1, tzinfo=timezone.utc)
    task = _receipt_task(tmp_path)
    endpoint = _BusyEndpoint(task["host_owner"])

    @contextmanager
    def lease(_task):
        yield endpoint

    delivery = FakeDelivery()
    service = service_module.SchedulerService(
        config_dir=tmp_path, delivery=delivery, presence_provider=delivery.presence,
        enabled_provider=lambda: True, receipt_lease=lease, clock=lambda: now)
    service._started = True
    service._tasks = [task]
    assert service._save_tasks()
    item = publication(task, "occurrence", now, key="once")
    service._state["receipt_outbox"] = {item["receipt"]["sourceEventId"]: item}
    assert service._store.save_state(service._state, fsync=True)

    service.publish_receipts()
    qtbot.waitUntil(lambda: service.receipt_delivery_facts()["pending"] == 0)
    assert endpoint.attempts >= 2, "第一次整轮失败之后必须还有一次投递"
    assert not service._store.load_state().value.get("receipt_outbox")


def test_a_pending_receipt_survives_restart_and_drains_once_on_reopen(qtbot, tmp_path):
    """待投回执在盘上；重启后换上能连的端点，它只投一次就出档（不重复执行）。"""
    now = datetime(2031, 1, 1, tzinfo=timezone.utc)
    task = _receipt_task(tmp_path)
    unreachable = _BusyEndpoint(task["host_owner"], fail_rounds=99)
    healthy = _BusyEndpoint(task["host_owner"], fail_rounds=0)

    def lease_for(endpoint):
        @contextmanager
        def lease(_task):
            yield endpoint
        return lease

    def build(endpoint):
        delivery = FakeDelivery()
        service = service_module.SchedulerService(
            config_dir=tmp_path, delivery=delivery, presence_provider=delivery.presence,
            enabled_provider=lambda: True, receipt_lease=lease_for(endpoint), clock=lambda: now)
        service._started = True
        return service

    first = build(unreachable)
    first._tasks = [task]
    assert first._save_tasks()
    item = publication(task, "occurrence", now, key="once")
    first._state["receipt_outbox"] = {item["receipt"]["sourceEventId"]: item}
    assert first._store.save_state(first._state, fsync=True)
    first.publish_receipts()
    publisher = first._receipt_publisher
    qtbot.waitUntil(lambda: publisher._retry_attempt >= 1)
    first.stop(cause="app_exit")
    assert first.receipt_delivery_facts()["pending"] == 1
    assert first._store.load_state().value["receipt_outbox"]

    second = build(healthy)
    second.reload()
    assert second.receipt_delivery_facts()["pending"] == 1
    second.publish_receipts()
    qtbot.waitUntil(lambda: second.receipt_delivery_facts()["pending"] == 0)
    assert healthy.attempts == 1, "重开之后同一条回执只该被受理一次"
    assert not second._store.load_state().value.get("receipt_outbox")
    second.stop(cause="app_exit")


def test_waiting_memory_applies_once_after_return_and_survives_restart(
        host, tmp_path, monkeypatch):
    host.app.config.set("scheduler_enabled", True)
    service = host.app._ensure_scheduler_service()
    task = {
        "v": 1, "task_id": "waiting-memory", "title": "回归记忆", "kind": "at",
        "schedule": {"at_utc": timeline.format_iso_utc(host.clock() + timedelta(seconds=60))},
        "action": {"class": model.ACTION_HARNESS_MEMORY, "scope": "workspace",
                    "kind": "fact", "text": "归来后保存"},
        "condition": {"type": "always", "params": {}}, "delivery": {"channel": "panel", "coalesce": True},
        "catchup": "none", "allow_absent_egress": False, "character": "fish",
        "created_at_utc": timeline.format_iso_utc(host.clock()), "created_from_turn": "turn:source",
        "state": model.STATE_ENABLED,
        "host_owner": {"character": "fish", "profile_id": "profile:local", "backend_id": "backend:local",
                       "product_id": "product:pet", "store_id": "store:local", "workspace_id": "workspace:one"},
    }
    assert host.disk.commit_create([], task, model.empty_state())
    service._tasks.append(task)
    writes = []
    service._memory = SimpleNamespace(dispatch=lambda *args, **kwargs: writes.append((args, kwargs)))
    service._presence_provider = lambda: engine.Presence(quiet=True)
    service._clock = host.clock
    service.start()
    service._tasks = [task]
    host.clock.advance(60)
    service.replan_now()

    planned = task["schedule"]["at_utc"]
    runtime_state = service.runtime_of(task["task_id"])
    assert runtime_state["waiting_return"] == planned
    assert runtime_state["fired"] == []
    persisted_waiting = service._store.load_state().value["tasks"][task["task_id"]]
    assert persisted_waiting["waiting_return"] == planned
    assert service.task_by_id(task["task_id"])["state"] == model.STATE_ENABLED
    assert service.snapshot()[0]["last_end_text"] == "等待你返回后补做"
    assert writes == []

    service._presence_provider = lambda: engine.Presence()
    service.on_presence_change(False, "resume")
    assert len(writes) == 1
    current_runtime = service.runtime_of(task["task_id"])
    assert current_runtime["waiting_return"] == ""
    assert timeline.occurrence_key(task["task_id"], planned) in current_runtime["fired"]
    service.on_presence_change(False, "duplicate-resume")
    assert len(writes) == 1

    restart_task = dict(task, task_id="waiting-memory-restart", schedule={"at_utc": timeline.format_iso_utc(host.clock() + timedelta(seconds=600))})
    service._tasks.append(restart_task)
    restart_state = service.runtime_of(restart_task["task_id"])
    restart_planned = restart_task["schedule"]["at_utc"]
    restart_state["waiting_return"] = restart_planned
    service._store.save_state(service._state, fsync=True)
    service.stop(cause="app_exit")
    assert service._store.load_state().value["tasks"][restart_task["task_id"]]["waiting_return"] == restart_planned
    service.reload()
    service._presence_provider = lambda: engine.Presence(quiet=True)
    service.start()
    assert service.runtime_of(restart_task["task_id"])["waiting_return"] == restart_planned


def test_waiting_memory_cancel_and_disable_do_not_revive(host):
    service = host.app._ensure_scheduler_service()
    task = {"task_id": "waiting-memory-cancel", "state": model.STATE_ENABLED,
            "kind": "at", "schedule": {"at_utc": timeline.format_iso_utc(host.clock() + timedelta(seconds=30))},
            "action": {"class": model.ACTION_HARNESS_MEMORY, "scope": "workspace", "kind": "fact", "text": "x"},
            "character": "fish", "title": "x", "host_owner": {"character": "fish"}}
    service._tasks.append(task)
    runtime_state = service.runtime_of(task["task_id"])
    runtime_state["waiting_return"] = task["schedule"]["at_utc"]
    assert service.cancel_task(task["task_id"])
    assert runtime_state["waiting_return"] == ""
    assert timeline.occurrence_key(task["task_id"], task["schedule"]["at_utc"]) in runtime_state["fired"]
    assert not engine.replan([task], service._state, host.clock() + timedelta(days=1),
                             engine.Presence(), enabled=False).dispatches

    task["state"] = model.STATE_ENABLED
    runtime_state["waiting_return"] = task["schedule"]["at_utc"]
    service._state["tasks"][task["task_id"]] = runtime_state
    service.on_enabled_changed(False)
    assert runtime_state["waiting_return"] == ""
    assert timeline.occurrence_key(task["task_id"], task["schedule"]["at_utc"]) in runtime_state["fired"]
    host.app.config.set("scheduler_enabled", True)
    service.on_enabled_changed(True)
    service.on_presence_change(False, "resume-after-disable")
    assert service.runtime_of(task["task_id"])["waiting_return"] == ""


def test_waiting_memory_config_sync_disable_clears_waiting_return_and_never_dispatches(host):
    """配置同步路径关闭总开关必须走 scheduler_disabled 语义，等待中的 occurrence 不得复活。"""
    host.app.config.set("scheduler_enabled", True)
    service = host.app._ensure_scheduler_service()
    task = {
        "v": 1, "task_id": "waiting-memory-config-sync", "title": "配置停用回归", "kind": "at",
        "schedule": {"at_utc": timeline.format_iso_utc(host.clock() + timedelta(seconds=60))},
        "action": {"class": model.ACTION_HARNESS_MEMORY, "scope": "workspace",
                   "kind": "fact", "text": "配置停用后不得补写"},
        "condition": {"type": "always", "params": {}}, "delivery": {"channel": "panel", "coalesce": True},
        "catchup": "none", "allow_absent_egress": False, "character": "fish",
        "created_at_utc": timeline.format_iso_utc(host.clock()), "created_from_turn": "turn:source",
        "state": model.STATE_ENABLED,
        "host_owner": {"character": "fish", "profile_id": "profile:local", "backend_id": "backend:local",
                       "product_id": "product:pet", "store_id": "store:local", "workspace_id": "workspace:one"},
    }
    assert host.disk.commit_create([], task, model.empty_state())
    service._tasks.append(task)
    writes = []
    service._memory = SimpleNamespace(dispatch=lambda *args, **kwargs: writes.append((args, kwargs)))
    service._presence_provider = lambda: engine.Presence(quiet=True)
    service._clock = host.clock
    service.start()
    service._tasks = [task]
    host.clock.advance(60)
    service.replan_now()

    planned = task["schedule"]["at_utc"]
    key = timeline.occurrence_key(task["task_id"], planned)
    assert service.runtime_of(task["task_id"])["waiting_return"] == planned
    assert writes == []

    host.app.config.set("scheduler_enabled", False)
    host.app._sync_scheduler_service()
    cleared_while_disabled = service.runtime_of(task["task_id"])["waiting_return"]
    fired_while_disabled = list(service.runtime_of(task["task_id"])["fired"])
    persisted_while_disabled = service._store.load_state().value["tasks"][task["task_id"]]["waiting_return"]
    assert not service.started

    host.app.config.set("scheduler_enabled", True)
    host.app._sync_scheduler_service()
    assert host.app.scheduler_service is service and service.started
    service._presence_provider = lambda: engine.Presence()
    service.on_presence_change(False, "resume-after-config-enable")
    host.clock.advance(600)
    service.replan_now()

    assert writes == []
    assert cleared_while_disabled == ""
    assert persisted_while_disabled == ""
    assert key in fired_while_disabled
    assert service.runtime_of(task["task_id"])["waiting_return"] == ""


def test_offline_reminder_outbox_reconnects_and_never_replays_the_notification(host, qtbot, tmp_path):
    from contextlib import contextmanager

    from pet.harness_client.errors import HarnessConnectError

    binary = harness_binary()
    if binary is None:
        pytest.skip("pet-harness is not built")
    root = Path(host.app.config.dir) / "harness" / "store"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    args = {"action": "notify", "text": "offline notification", "when": 60}
    script = write_script(tmp_path, [_tools(("schedule.create", args)), _DONE])

    def connect():
        return HarnessClient.open_stdio(str(root), binary=str(binary), script=str(script), workspace=str(workspace),
                                        extra_args=["--workspace-id", "workspace:scheduled"], env=child_env(tmp_path),
                                        features=[FEATURE])

    with closing(connect()) as client:
        identity = make_identity("session:offline-schedule")
        inbox, frame = _take_request(client, identity, "offline")
        assert frame.verb == "create" and inbox.empty()
        context = _host_context(host, root, client, frame)
        request = host.ops.submit(context, frame.verb, frame.host_arguments())
        _click(_card(qtbot))
        created = _result(qtbot, request)
        assert client.respond_schedule_host(frame, {"status": "created", "task_id": created.task_id})
    service = host.app._ensure_scheduler_service()
    publisher = service._receipt_publisher
    qtbot.waitUntil(lambda: not publisher._running)

    @contextmanager
    def offline(_task):
        raise HarnessConnectError("connection disabled at the test boundary")
        yield

    publisher._lease_for = offline
    displayed = []
    service._delivery.bubble = lambda text, **_: not displayed.append(text)
    service._presence_provider = lambda: engine.Presence()
    host.clock.advance(60)
    service.replan_now()
    qtbot.waitUntil(lambda: not publisher._running)
    # 离线时 outbox 里可能还叠着尚未清掉的 created 回执：提醒只弹一次且 outbox 非空即可，
    # 重连后 pending==0 且 displayed 仍为 1 的不重放断言不变。
    assert len(displayed) == 1 and service.receipt_delivery_facts()["pending"] >= 1
    assert host.disk.load_state().value["receipt_outbox"]
    with closing(connect()) as resumed:
        service.receipt_connection_ready.emit(resumed)
        qtbot.waitUntil(lambda: service.receipt_delivery_facts()["pending"] == 0)
        service.receipt_connection_ready.emit(resumed)
        QCoreApplication.processEvents()
        assert len(displayed) == 1
    with closing(sqlite3.connect((root / "harness.sqlite3").as_uri() + "?mode=ro", uri=True)) as db:
        assert db.execute("SELECT phase, count(*) FROM schedule_receipt GROUP BY phase ORDER BY phase").fetchall() == [
            ("created", 1), ("occurrence", 1),
        ]
