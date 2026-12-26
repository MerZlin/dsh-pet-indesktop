from __future__ import annotations

import errno
import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest
from PySide6.QtCore import QEventLoop, QObject, QThread, QTimer, Qt, Signal
from PySide6.QtWidgets import QApplication

from pet.catalog import DEFAULT_CHARACTER
from pet.scheduler import audit, model, store, timeline
from tests.scheduler_harness import Harness, MutableClock, notify_action, stop_all


@pytest.fixture
def qt_app():
    app = QApplication.instance() or QApplication([])
    yield app
    stop_all()


def _draft(kind="after"):
    schedules = {
        "after": {"delay_s": model.MIN_LEAD_S},
        "at": {"at_utc": timeline.format_iso_utc(MutableClock().advance(model.MIN_LEAD_S))},
        "every": {"period_s": model.MIN_PERIOD_S},
    }
    return {
        "title": "durable reminder",
        "character": DEFAULT_CHARACTER,
        "kind": kind,
        "schedule": schedules[kind],
        "action": notify_action(),
    }


def _crash_child(root, kind, point):
    from PySide6.QtCore import QCoreApplication

    app = QCoreApplication([])
    harness = Harness(root)
    tasks = harness.service.store_paths()["tasks"]
    replace = os.replace

    def cutoff(source, target):
        if Path(target) != tasks:
            return replace(source, target)
        if point == "before":
            os._exit(79)
        replace(source, target)
        os._exit(79)

    os.replace = cutoff
    try:
        harness.service.create_task(_draft(kind))
    finally:
        os.replace = replace
        app.quit()
    raise AssertionError("task replacement not reached")


@pytest.mark.parametrize("kind", ["at", "after", "every"])
@pytest.mark.parametrize("point", ["before", "after"])
def test_first_task_survives_only_after_definition_publish(qt_app, tmp_path, kind, point):
    root = tmp_path / "fresh data"
    project = Path(__file__).resolve().parents[1]
    env = dict(os.environ, PYTHONPATH=str(project))
    child = subprocess.run(
        [sys.executable, str(Path(__file__).resolve()), str(root), kind, point],
        cwd=tmp_path, env=env, capture_output=True, text=True, timeout=30, check=False,
    )
    assert child.returncode == 79, (child.stdout, child.stderr)

    disk = store.SchedulerStore(root)
    published = disk.load_tasks()
    state_before_start = disk.load_state().status
    assert not disk.audit_path.exists(), "creation stopped before the audit was written"
    reborn = Harness(root)
    reborn.service.start()
    if point == "before":
        assert published.status == "missing"
        assert reborn.service.tasks() == []
        assert not reborn.service.timer.isActive()
        return
    assert published.ok and len(published.value) == 1
    assert reborn.service.tasks() == published.value
    assert state_before_start == "ok"
    assert reborn.service.tasks()[0]["state"] == model.STATE_ENABLED
    assert reborn.service.timer.isActive()
    reborn.clock.advance(model.MIN_PERIOD_S if kind == "every" else model.MIN_LEAD_S)
    reborn.service.replan_now()
    assert reborn.delivery.total() == 1
    reborn.service.replan_now()
    assert reborn.delivery.total() == 1


@pytest.mark.parametrize("file_kind", ["state", "tasks"])
@pytest.mark.parametrize("empty_manifest", [False, True])
def test_first_task_write_failure_is_visible_and_safe_to_retry(
    qt_app, tmp_path, monkeypatch, file_kind, empty_manifest,
):
    root = tmp_path / "data"
    harness = Harness(root)
    if empty_manifest:
        assert harness.store.save_tasks([])
    paths = harness.service.store_paths()
    replace = os.replace

    def fail_publish(source, target):
        if Path(target) == paths[file_kind]:
            raise OSError(errno.ENOSPC, "injected replacement failure")
        return replace(source, target)

    with monkeypatch.context() as fault:
        fault.setattr(os, "replace", fail_publish)
        task, code = harness.service.create_task(_draft(), turn="first")
    assert (task, code) == (None, model.REJECT_STORE_BLOCKED)
    assert harness.service.tasks() == []
    assert not harness.service.timer.isActive()
    assert harness.store.load_tasks().status == ("ok" if empty_manifest else "missing")
    assert harness.store.load_tasks().value == []
    assert not list(root.glob("*.tmp"))
    assert [row["event"] for row in harness.store.read_audit_tail()] == [audit.EVENT_ANOMALY]

    reborn = Harness(root)
    reborn.service.start()
    assert reborn.service.tasks() == []
    task, code = reborn.service.create_task(_draft(), turn="retry")
    assert code == ""
    assert reborn.store.load_tasks().value == [task]
    assert reborn.store.load_state().ok


@pytest.mark.parametrize("existing", [False, True])
def test_create_never_replaces_corrupt_state(qt_app, tmp_path, existing):
    harness = Harness(tmp_path)
    if existing:
        assert harness.service.create_task(_draft("every"), turn="existing")[1] == ""
    old_tasks = harness.store.load_tasks().value
    bad = b"{broken state"
    harness.store.state_path.write_bytes(bad)
    task, code = harness.service.create_task(_draft(), turn="new")
    assert (task, code) == (None, model.REJECT_STORE_BLOCKED)
    assert harness.store.load_tasks().value == old_tasks
    assert harness.store.state_path.read_bytes() == bad
    assert harness.service.tasks() == old_tasks


@pytest.mark.parametrize("damage", ["missing", "corrupt"])
def test_existing_tasks_still_pause_when_state_unusable_on_restart(qt_app, tmp_path, damage):
    harness = Harness(tmp_path)
    task, code = harness.service.create_task(_draft("every"))
    assert code == ""
    if damage == "missing":
        harness.store.state_path.unlink()
    else:
        harness.store.state_path.write_bytes(b"{broken state")

    reborn = Harness(tmp_path)
    reborn.service.start()
    assert reborn.service.task_by_id(task["task_id"])["state"] == model.STATE_PAUSED
    assert reborn.service.runtime_of(task["task_id"])["paused_reason"] == "state_corrupt"
    assert not reborn.service.timer.isActive()
    assert reborn.delivery.total() == 0


def test_empty_tasks_do_not_make_corrupt_state_safe_to_bootstrap(qt_app, tmp_path):
    harness = Harness(tmp_path)
    assert harness.store.save_tasks([])
    bad = b"{broken state"
    harness.store.state_path.write_bytes(bad)
    harness.service.start()
    assert harness.service.tasks() == []
    assert harness.service.create_task(_draft()) == (None, model.REJECT_STORE_BLOCKED)
    harness.service.stop()
    assert harness.store.state_path.read_bytes() == bad


def test_next_task_keeps_existing_state_bytes_and_rejects_deleted_state(qt_app, tmp_path):
    harness = Harness(tmp_path)
    harness.service.start()
    first, code = harness.service.create_task(_draft("every"), turn="first")
    assert code == ""
    harness.clock.advance(model.MIN_PERIOD_S)
    harness.service.replan_now()
    before = harness.store.state_path.read_bytes()
    assert harness.service.create_task(_draft(), turn="second")[1] == ""
    assert harness.store.state_path.read_bytes() == before
    harness.store.state_path.unlink()
    assert harness.service.create_task(_draft(), turn="third") == (None, model.REJECT_STORE_BLOCKED)
    assert harness.store.load_tasks().value == harness.service.tasks()
    assert len(harness.service.tasks()) == 2
    assert harness.service.task_by_id(first["task_id"])["state"] == model.STATE_ENABLED
    assert not harness.store.state_path.exists()


def test_below_minimum_lead_time_has_no_bootstrap_side_effect(qt_app, tmp_path):
    harness = Harness(tmp_path)
    draft = _draft()
    draft["schedule"]["delay_s"] -= 1
    assert harness.service.create_task(draft)[0] is None
    assert harness.store.load_state().status == "missing"
    assert harness.store.load_tasks().status == "missing"


def test_worker_creation_publishes_on_service_thread(qt_app, tmp_path, monkeypatch):
    harness = Harness(tmp_path)
    loop = QEventLoop()
    deadline = QTimer(loop)
    deadline.setSingleShot(True)
    deadline.timeout.connect(loop.quit)

    class Finished(QObject):
        sent = Signal()

    finished = Finished(loop)
    finished.sent.connect(loop.quit, Qt.ConnectionType.QueuedConnection)
    writes = []
    result = []
    asked = threading.Event()
    replace = os.replace

    def confirm(card):
        asked.set()
        return "allow"

    def observe(source, target):
        writes.append((Path(target), QThread.currentThread() is harness.service.thread()))
        replace(source, target)

    def create():
        try:
            result.append(harness.service.create_task(_draft()))
        finally:
            finished.sent.emit()

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", observe)
        patch.setattr(harness.confirmer, "confirm", confirm)
        worker = threading.Thread(target=create, daemon=True)
        worker.start()
        assert asked.wait(10), "worker did not reach confirmation"
        deadline.start(10000)
        loop.exec()
        deadline.stop()
        worker.join(1)
    assert not worker.is_alive()
    assert result and result[0][1] == ""
    assert writes == [(harness.store.state_path, True), (harness.store.tasks_path, True)]
    assert harness.service.timer.isActive()


if __name__ == "__main__":
    _crash_child(*sys.argv[1:])
