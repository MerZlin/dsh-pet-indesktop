from __future__ import annotations

import threading
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QEventLoop, Qt, QTimer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QWidget

from pet.config import Config
from pet.scheduler import model, runtime, store
from pet.scheduler.create_confirm import ScheduleConfirmDialog
from pet.services.scheduler import SchedulerAssembly, set_scheduler_enabled
from tests.scheduler_harness import MutableClock


@pytest.fixture
def qtbot():
    app = QApplication.instance() or QApplication([])

    def wait_until(predicate, timeout_ms=5000):
        loop = QEventLoop()
        poll = QTimer(loop)
        poll.timeout.connect(lambda: loop.quit() if predicate() else None)
        deadline = QTimer(loop)
        deadline.setSingleShot(True)
        deadline.timeout.connect(loop.quit)
        if not predicate():
            poll.start(0)
            deadline.start(timeout_ms)
            loop.exec()
        poll.stop()
        deadline.stop()
        poll.timeout.disconnect()
        assert predicate()

    yield SimpleNamespace(waitUntil=wait_until)
    app.processEvents()


@pytest.fixture
def host(qtbot, tmp_path, monkeypatch):
    from importlib.util import find_spec

    assert find_spec("pet.scheduler.host_operations"), "scheduleHost has no product operation entry"
    from pet.scheduler import host_operations
    HostContext = host_operations.HostContext
    HostOperations = host_operations.HostOperations
    window = QWidget()
    window.show()
    config = Config(base=tmp_path)
    clock = MutableClock(datetime(2031, 1, 1, tzinfo=timezone.utc))
    assembly = SchedulerAssembly()
    assembly.config = config
    assembly.win = window
    assembly.assemble_scheduler()
    build = runtime.build_service

    def build_with_clock(app):
        service = build(app)
        service._clock = clock
        return service

    monkeypatch.setattr(runtime, "build_service", build_with_clock)
    context = HostContext("fish", "profile:local", "backend:local", "product:pet",
                          "store:local", "workspace:one", "session:one", "branch:one",
                          "turn:one", "op:one", clock() + timedelta(seconds=180))
    operations = HostOperations.for_app(assembly, clock=clock)
    data = SimpleNamespace(ops=operations, ctx=context, app=assembly, clock=clock,
                           disk=store.SchedulerStore(config.dir), window=window)
    yield data
    if assembly.scheduler_service is not None:
        assembly.scheduler_service.timer.stop()
    runtime.clear_service()


def _create(when=60, **changes):
    schedule = {} if "every" in changes else {"when": when}
    return {"action": "notify", "text": "drink water", **schedule, **changes}


def _card(qtbot, timeout_ms=20000):
    qtbot.waitUntil(lambda: isinstance(QApplication.activeModalWidget(), ScheduleConfirmDialog),
                    timeout_ms=timeout_ms)
    return QApplication.activeModalWidget()


def _result(qtbot, future):
    qtbot.waitUntil(future.done)
    return future.result()


def _click(card, allow=True):
    QTest.mouseClick(card.allow_button if allow else card.deny_button, Qt.MouseButton.LeftButton)


def test_first_create_real_click_and_cancel_replay(host, qtbot):
    first = host.ops.submit(host.ctx, "create", _create())
    twin = host.ops.submit(host.ctx, "create", _create())
    card = _card(qtbot)
    assert "开启定时服务并安排本条" in card.body.toPlainText()
    card.allow_button.click()
    assert not first.done() and not twin.done()
    assert not host.app.config.get("scheduler_enabled")
    assert host.disk.load_tasks().value == []
    planned = host.clock() + timedelta(seconds=60)
    host.clock.advance(10)
    _click(card)
    created = _result(qtbot, first)
    assert created.status == "created" and created.next_at == planned.isoformat()
    assert created == _result(qtbot, twin)
    assert host.disk.load_state().ok
    task_id = created.task_id
    assert len(task_id) == 32
    assert host.app.scheduler_service.started
    verified = _result(qtbot, host.ops.verify(host.ctx, "create", _create()))
    assert verified == replace(created, current_state="scheduled")
    before_conflict = host.disk.tasks_path.read_bytes()
    assert _result(qtbot, host.ops.submit(host.ctx, "create", _create(61))).status == "conflict"
    assert host.disk.tasks_path.read_bytes() == before_conflict
    restart = type(host.ops).for_app(host.app, clock=host.clock)
    assert restart is host.ops
    host.app.scheduler_service.start()
    assert host.app.scheduler_service.task_by_id(task_id)["state"] == model.STATE_ENABLED

    args = {"taskId": task_id}
    foreign = replace(host.ctx, workspace_id="workspace:other")
    assert _result(qtbot, host.ops.submit(foreign, "list", {})).tasks == ()
    assert _result(qtbot, host.ops.submit(foreign, "cancel", args)).status == "not_found"
    assert _result(qtbot, host.ops.submit(host.ctx, "cancel", {"taskId": task_id[:8]})).status == "invalid"
    rows = _result(qtbot, host.ops.submit(host.ctx, "list", {})).tasks
    assert len(rows) == 1 and rows[0].task_id == task_id
    cancel = host.ops.submit(host.ctx, "cancel", args)
    same_intent = host.ops.submit(replace(host.ctx, operation_id="op:two"), "cancel", args)
    qtbot.waitUntil(lambda: cancel.done() or isinstance(QApplication.activeModalWidget(), ScheduleConfirmDialog))
    assert not cancel.done(), cancel.result() if cancel.done() else ""
    _click(_card(qtbot))
    receipt = _result(qtbot, cancel)
    assert receipt.status == "cancelled" and receipt == _result(qtbot, same_intent)
    assert _result(qtbot, host.ops.verify(host.ctx, "cancel", args)) == replace(
        receipt, current_state="cancelled",
    )
    assert host.disk.load_tasks().value[0]["state"] == model.STATE_CANCELLED


@pytest.mark.parametrize("params", [None, {}, {"action": []}, _create(True), _create(29),
                                    _create("2031-02-01T01:00"), _create(workspace="mine"),
                                    _create(every={"period_s": 299}),
                                    _create(action="remember", every={"period_s": 300}),
                                    _create(action="remember", text="a" * 121)])
def test_invalid_never_asks(host, qtbot, params):
    assert _result(qtbot, host.ops.submit(host.ctx, "create", params)).status not in {"created", "denied"}
    assert QApplication.activeModalWidget() is None
    assert host.disk.load_tasks().value == []
    assert not host.app.config.get("scheduler_enabled")


@pytest.mark.parametrize("params", [_create(30), _create("2031-02-01T01:00:00+01:00"),
                                    _create(every={"period_s": 300}),
                                    _create(every={"anchor_local_hhmm": "09:00", "days": [5, 2, 5]})])
def test_supported_times_and_cross_turn_candidate(host, qtbot, params):
    first = host.ops.submit(host.ctx, "create", params)
    _click(_card(qtbot))
    created = _result(qtbot, first)
    assert created.status == "created"
    host.clock.advance(1)
    second = host.ops.submit(replace(host.ctx, turn_id="turn:other"), "create", params)
    candidate = _result(qtbot, second)
    assert candidate.status == "candidate" and candidate.task_id == created.task_id
    assert QApplication.activeModalWidget() is None


@pytest.mark.parametrize("ending", ["deny", "expired", "no_surface", "closed_while_waiting",
                                     "locked", "enable_failed", "task_failed"])
def test_noncommit_outcomes(host, qtbot, monkeypatch, ending):
    if ending == "no_surface":
        host.window.hide()
    if ending == "locked":
        host.app._on_suspend_changed(True, "lock")
    if ending == "enable_failed":
        monkeypatch.setattr(host.app.config, "save", lambda: False)
    if ending == "task_failed":
        original = store.SchedulerStore._atomic_write

        def fail_task_publish(self, path, text, **options):
            if path == self.tasks_path and '"state": "enabled"' in text:
                raise OSError("disk full")
            return original(self, path, text, **options)

        monkeypatch.setattr(store.SchedulerStore, "_atomic_write", fail_task_publish)
    if ending == "closed_while_waiting":
        assert set_scheduler_enabled(host.app.config, True, host.app._ensure_scheduler_service)
    request = host.ops.submit(host.ctx, "create", _create())
    if ending not in {"no_surface", "locked"}:
        card = _card(qtbot)
        if ending == "expired":
            host.clock.advance(180)
        if ending == "closed_while_waiting":
            assert set_scheduler_enabled(host.app.config, False, host.app._ensure_scheduler_service)
        if card.isVisible():
            _click(card, allow=ending != "deny")
    result = _result(qtbot, request)
    assert result.status == {"deny": "denied", "locked": "no_surface",
                             "closed_while_waiting": "service_disabled"}.get(ending, ending)
    assert host.disk.load_tasks().value == []
    assert bool(host.app.config.get("scheduler_enabled")) == (ending == "task_failed")
    assert result.enabled_changed == (ending == "task_failed")
    if ending in {"deny", "expired"}:
        twin = replace(host.ctx, operation_id="op:two", deadline=host.clock() + timedelta(seconds=180))
        assert _result(qtbot, host.ops.submit(twin, "create", _create())) == result
        assert QApplication.activeModalWidget() is None


def test_global_owner_accepts_notify_and_rejects_remember(host, qtbot):
    global_context = host.ctx
    reminder = host.ops.submit(global_context, "create", _create(scope="global"))
    _click(_card(qtbot))
    created = _result(qtbot, reminder)
    assert created.status == "created"
    task = host.app.scheduler_service.task_by_id(created.task_id)
    assert task["host_owner"]["scope"] == "global"
    assert "workspace_id" not in task["host_owner"]
    assert _result(qtbot, host.ops.submit(global_context, "list", {"scope": "global"})).tasks[0].task_id == created.task_id
    workspace_view = _result(qtbot, host.ops.submit(host.ctx, "list", {}))
    assert not workspace_view.tasks

    denied = host.ops.submit(global_context, "create", _create(action="remember", scope="global"))
    result = _result(qtbot, denied)
    assert result.status == "invalid" and result.code == "workspace_required"
    assert len(host.app.scheduler_service.tasks()) == 1


def test_a_workspace_less_connection_owns_only_a_global_reminder(host, qtbot):
    bare = replace(host.ctx, workspace_id="")
    plain = _result(qtbot, host.ops.submit(bare, "create", _create()))
    assert plain.status == "invalid" and plain.code == "workspace_required"
    assert host.disk.load_tasks().value == []

    reminder = host.ops.submit(bare, "create", _create(scope="global"))
    card = _card(qtbot)
    assert "开启定时服务并安排本条" in card.body.toPlainText()
    _click(card)
    created = _result(qtbot, reminder)
    assert created.status == "created" and created.task_id
    task = host.app.scheduler_service.task_by_id(created.task_id)
    assert task["host_owner"]["scope"] == "global" and "workspace_id" not in task["host_owner"]

    unscoped = _result(qtbot, host.ops.submit(bare, "list", {}))
    assert unscoped.status == "invalid" and unscoped.code == "workspace_required"
    listed = _result(qtbot, host.ops.submit(bare, "list", {"scope": "global"}))
    assert [row.task_id for row in listed.tasks] == [created.task_id]
    workspace_view = _result(qtbot, host.ops.submit(host.ctx, "list", {}))
    assert not workspace_view.tasks, "工作区列表看不见全局提醒"

    cancelling = host.ops.submit(bare, "cancel", {"taskId": created.task_id})
    _click(_card(qtbot))
    assert _result(qtbot, cancelling).status == "cancelled"
    assert host.app.scheduler_service.task_by_id(created.task_id)["state"] == model.STATE_CANCELLED

    # 两档的等价式互不影响：同一句话在工作区里是另一条任务，各自的列表只看自己那一档。
    workspace_same = replace(host.ctx, operation_id="op:two", deadline=host.clock() + timedelta(seconds=180))
    twin = host.ops.submit(workspace_same, "create", _create())
    _click(_card(qtbot))
    workspace_created = _result(qtbot, twin)
    assert workspace_created.status == "created" and workspace_created.task_id != created.task_id
    assert workspace_created.task_id in {
        row.task_id for row in _result(qtbot, host.ops.submit(workspace_same, "list", {})).tasks
    }
    assert [row.task_id for row in
            _result(qtbot, host.ops.submit(bare, "list", {"scope": "global"})).tasks] == []


def test_remember_card_shows_entire_fact_without_legacy_target(host, qtbot):
    text = "本" * 117 + "末一字"
    request = host.ops.submit(host.ctx, "create", _create(action="remember", text=text))
    card = _card(qtbot)
    assert text in card.body.toPlainText()
    assert "工作区" in card.body.toPlainText()
    _click(card)
    receipt = _result(qtbot, request)
    assert receipt.status == "created" and receipt.execution_available
    assert host.app.scheduler_service.timer.isActive()
    task = host.disk.load_tasks().value[0]
    assert task["action"] == {"class": "harness_memory", "scope": "workspace", "kind": "fact", "text": text}
    assert task["host_owner"]["workspace_id"] == host.ctx.workspace_id
    assert not list(host.disk.dir.rglob("memory.json"))


def _reopen(host):
    host.app.scheduler_service.timer.stop()
    runtime.clear_service()
    assembly = SchedulerAssembly()
    assembly.win = host.window
    assembly.config = Config(base=host.disk.dir.parent)
    assembly.assemble_scheduler()
    return type(host.ops).for_app(assembly, clock=host.clock), assembly


def test_restart_verified_receipts_without_audit_or_starting_disabled_service(host, qtbot):
    request = host.ops.submit(host.ctx, "create", _create())
    _click(_card(qtbot))
    original = _result(qtbot, request)
    assert set_scheduler_enabled(host.app.config, False, host.app._ensure_scheduler_service)
    host.disk.audit_path.unlink(missing_ok=True)
    reboot, assembly = _reopen(host)
    assert assembly.scheduler_service is None
    before = host.disk.tasks_path.read_bytes()
    assert _result(qtbot, reboot.verify(host.ctx, "create", _create())) == replace(
        original, current_state="unavailable",
    )
    assert _result(qtbot, reboot.verify(host.ctx, "create", _create(61))).status == "conflict"
    assert _result(qtbot, reboot.verify(replace(host.ctx, operation_id="op:new"), "create", _create())).status == "outcome_unknown"
    assert _result(qtbot, reboot.submit(host.ctx, "list", {})).tasks[0].task_id == original.task_id
    assert assembly.scheduler_service is None and host.disk.tasks_path.read_bytes() == before


def test_inflight_confirmation_does_not_rebind_existing_key(host, qtbot):
    denied = host.ops.submit(host.ctx, "create", _create(80))
    _click(_card(qtbot), allow=False)
    assert _result(qtbot, denied).status == "denied"
    other = replace(host.ctx, operation_id="op:two")
    pending = host.ops.submit(other, "create", _create())
    card = _card(qtbot)
    clash = host.ops.submit(host.ctx, "create", _create())
    assert _result(qtbot, clash).status == "conflict"
    assert card.isVisible()
    _click(card)
    assert _result(qtbot, pending).status == "created"
    assert _result(qtbot, host.ops.verify(host.ctx, "create", _create(80))).status == "denied"


def test_local_repeat_does_not_catch_up_before_it_existed(host, qtbot):
    request = host.ops.submit(host.ctx, "create", _create(every={"anchor_local_hhmm": "00:01"}))
    _click(_card(qtbot))
    created = _result(qtbot, request)
    assert created.status == "created"
    service = host.app.scheduler_service
    service.replan_now(catchup=True)
    assert not service.runtime_of(created.task_id).get("last_end")


def test_qt_worker_and_double_click_commit_exactly_once(host, qtbot):
    submitted = threading.Event()
    futures = []

    def worker():
        futures.append(host.ops.submit(host.ctx, "create", _create()))
        submitted.set()

    thread = threading.Thread(target=worker)
    thread.start()
    assert submitted.wait(5)
    thread.join(5)
    card = _card(qtbot)
    QTest.mouseDClick(card.allow_button, Qt.MouseButton.LeftButton)
    if card.isVisible():
        _click(card)
    assert _result(qtbot, futures[0]).status == "created"
    assert len(host.disk.load_tasks().value) == 1


def test_no_focus_after_deadline_before_gui_admission(host, qtbot):
    result = host.ops.submit(host.ctx, "create", _create())
    host.clock.advance(180)
    assert _result(qtbot, result).status == "expired"
    assert QApplication.activeModalWidget() is None
    assert host.app.scheduler_service is None


def test_task_publish_failure_does_not_leak_a_cancel_receipt(host, qtbot, monkeypatch):
    created = host.ops.submit(host.ctx, "create", _create())
    _click(_card(qtbot))
    task_id = _result(qtbot, created).task_id
    cancel = host.ops.submit(host.ctx, "cancel", {"taskId": task_id})
    card = _card(qtbot)
    reached = threading.Event()
    original = store.SchedulerStore._atomic_write

    def fail_cancel(self, path, text, **options):
        if path == self.tasks_path and '"state": "cancelled"' in text:
            reached.set()
            raise OSError("disk full")
        return original(self, path, text, **options)

    monkeypatch.setattr(store.SchedulerStore, "_atomic_write", fail_cancel)
    _click(card)
    result = _result(qtbot, cancel)
    assert reached.is_set() and result.status == "task_failed"
    assert host.disk.load_tasks().value[0]["state"] == model.STATE_ENABLED
    verified = _result(qtbot, host.ops.verify(host.ctx, "cancel", {"taskId": task_id}))
    assert verified == replace(result, current_state="not_applicable")


@pytest.mark.parametrize("route", ["signal", "direct"])
def test_exit_owner_settles_card_and_queued_calls_in_real_qt_process(tmp_path, route):
    import os
    import site
    import subprocess
    import sys
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    done = subprocess.run(
        [sys.executable, "-m", "tests.test_scheduler_host_operations", str(tmp_path), route],
        cwd=root, env={**os.environ, "QT_QPA_PLATFORM": "offscreen", "APPDATA": str(tmp_path),
                       "LOCALAPPDATA": str(tmp_path), "XDG_CONFIG_HOME": str(tmp_path),
                       "PYTHONPATH": os.pathsep.join([str(root), site.getusersitepackages()])},
        capture_output=True, text=True, timeout=90, check=False,
    )
    assert done.returncode == 0, (done.stdout, done.stderr)


def _exit_child(path, route):
    from PySide6.QtCore import QCoreApplication, QEvent
    from shiboken6 import isValid

    from pet.app import AppShell
    from pet.scheduler.host_operations import HostContext, HostOperations
    from pet.services import app_exit

    qt = QApplication([])
    qt.setQuitOnLastWindowClosed(False)
    window = QWidget()
    window.show()
    shell = SchedulerAssembly()
    shell.config = Config(base=path)
    shell.win = window
    shell.assemble_scheduler()
    host = HostOperations.for_app(shell)
    ctx = HostContext("fish", "profile", "backend", "product", "store", "workspace",
                      "session", "branch", "turn", "op", datetime.now(timezone.utc) + timedelta(minutes=2))
    request = host.submit(ctx, "create", _create())
    completions = []
    request.add_done_callback(lambda done: completions.append(done.result().status))
    events = []

    def close_application(owner):
        assert owner is shell
        events.append((request.done(), QApplication.activeModalWidget()))

    app_exit.close_application = close_application
    owner_exit = lambda: AppShell._on_about_to_quit(shell)
    qt.aboutToQuit.connect(owner_exit)
    callback = []
    queued = []
    poll = QTimer()

    def exit_with_card():
        card = QApplication.activeModalWidget()
        if not isinstance(card, ScheduleConfirmDialog):
            return
        poll.stop()
        callback.append((card, card._on_decided))
        queued.append(host.submit(replace(ctx, operation_id="queued"), "create", _create(90)))
        if route == "direct":
            owner_exit()
        qt.exit(0)

    poll.timeout.connect(exit_with_card)
    poll.start(0)
    watchdog = QTimer()
    watchdog.setSingleShot(True)
    watchdog.timeout.connect(lambda: qt.exit(99))
    watchdog.start(10000)
    assert qt.exec() == 0
    watchdog.stop()
    assert events and all(ready and card is None for ready, card in events), events
    owner_exit()
    assert completions == ["withdrawn"]
    assert queued[0].done() and queued[0].result().status == "withdrawn"
    assert host.submit(ctx, "create", _create()).result().status == "withdrawn"
    card, late = callback[0]
    # **只给这个对象**派发删除（进程级 flush 会把别的用例/别的模块排下的删除任务一起
    # 引爆，`test_assistant_pump_scope_guard` 明令禁止）。`signal` 那一档在退出路径里
    # 已经把这张卡删掉了：那就别再拿一个已死的壳去派发——PySide6 转不成指针会当场抛
    # `Internal C++ object already deleted`。判据仍是"派发之后它确实不在了"。
    if isValid(card):
        QCoreApplication.sendPostedEvents(card, QEvent.Type.DeferredDelete)
    assert not isValid(card)
    host.deleteLater()
    if isValid(host):
        QCoreApplication.sendPostedEvents(host, QEvent.Type.DeferredDelete)
    assert not isValid(host)
    late("allow")
    qt.processEvents()
    assert completions == ["withdrawn"]
    assert store.SchedulerStore(shell.config.dir).load_tasks().value == []
    assert not shell.config.get("scheduler_enabled", False)


if __name__ == "__main__":
    import sys
    from pathlib import Path

    _exit_child(Path(sys.argv[1]), sys.argv[2])


@pytest.mark.parametrize("case", ["new", "same_key", "same_intent", "settled", "list", "cancel"])
def test_withdrawn_transport_cannot_admit_late_operations(host, qtbot, case):
    args = _create()
    first = host.ops.submit(host.ctx, "create", args)
    card = _card(qtbot)
    if case in {"settled", "cancel"}:
        _click(card)
        created = _result(qtbot, first)
        assert created.status == "created"
    from pet.scheduler.host_operations import AdmissionTicket

    ticket = AdmissionTicket()
    stale = replace(host.ctx, admission_ticket=ticket, still_current=ticket.current)
    verb = case if case in {"list", "cancel"} else "create"
    if verb != "create":
        args = {"taskId": created.task_id} if verb == "cancel" else {}
    if case in {"new", "same_intent"}:
        stale = replace(stale, operation_id="op:late")
    if case == "new":
        args = _create(90)
    before = host.disk.tasks_path.read_bytes()
    late = host.ops.submit_transport(stale, verb, args)
    assert not late.done()
    assert ticket.revoke()
    qtbot.waitUntil(late.done)
    assert late.result().status == "withdrawn"
    assert host.disk.tasks_path.read_bytes() == before
    if not first.done():
        assert card.isVisible()
        _click(card)
        assert _result(qtbot, first).status == "created"
    if case == "settled":
        assert _result(qtbot, host.ops.verify(stale, "create", args)).status == "withdrawn"
    assert len(host.disk.load_tasks().value) == 1
    assert QApplication.activeModalWidget() is None
