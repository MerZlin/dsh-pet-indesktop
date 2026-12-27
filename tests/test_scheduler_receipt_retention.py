from __future__ import annotations

import os
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest
from PySide6.QtWidgets import QApplication

from pet.scheduler import model
from pet.scheduler.host_operations import _parse, _record, Receipt
from tests.test_scheduler_host_operations import _card, _click, _create, _reopen, _result

pytest_plugins = ("tests.test_scheduler_host_operations",)


def seed(host, count):
    old = _parse(host.ctx, "create", _create())
    rows = {old.key: _record(old, Receipt("denied"), counts_confirmation=True)}
    for i in range(count - 1):
        ctx = replace(host.ctx, turn_id=f"old-turn-{i}", operation_id=f"old-op-{i}")
        op = _parse(ctx, "create", _create(90))
        rows[op.key] = _record(op, Receipt("denied"))
    assert host.disk.save_tasks([], host_receipts=rows)
    return old


@pytest.mark.parametrize("count", [4095, 4096, 4097])
def test_closed_history_does_not_block_new_card_or_reopen_old_key(host, qtbot, count):
    seed(host, count)
    fresh = replace(host.ctx, turn_id="fresh", operation_id="fresh")
    requested = host.ops.submit(fresh, "create", _create())
    _click(_card(qtbot))
    created = _result(qtbot, requested)
    assert created.status == "created"
    assert len(host.disk.load_tasks().host_receipts) < 4096
    restarted, assembly = _reopen(host)
    assembly.scheduler_service.timer.stop()
    verified = _result(qtbot, restarted.verify(fresh, "create", _create()))
    assert verified == replace(created, current_state="unavailable")
    assert _result(qtbot, restarted.submit(host.ctx, "create", _create())).status == "outcome_unknown"
    assert _result(qtbot, restarted.verify(host.ctx, "create", _create())).status == "outcome_unknown"
    assert _result(qtbot, restarted.submit(host.ctx, "create", _create(61))).status == "conflict"
    alias = replace(host.ctx, operation_id="new-id-same-turn")
    assert _result(qtbot, restarted.submit(alias, "create", _create())).status == "outcome_unknown"
    assert QApplication.activeModalWidget() is None
    assert len(host.disk.load_tasks().value) == 1


def test_missing_archive_cannot_admit_new_or_old_requests(host, qtbot):
    seed(host, 4096)
    fresh = replace(host.ctx, turn_id="new", operation_id="op:new")
    future = host.ops.submit(fresh, "create", _create())
    _click(_card(qtbot), allow=False)
    assert _result(qtbot, future).status == "denied"
    host.disk.receipt_archive.path.unlink()
    before = host.disk.tasks_path.read_bytes()
    assert _result(qtbot, host.ops.submit(host.ctx, "create", _create())).status == "outcome_unknown"
    assert _result(qtbot, host.ops.submit(replace(fresh, operation_id="unseen"), "create", _create())).status == "outcome_unknown"
    assert _result(qtbot, host.ops.submit(fresh, "list", {})).status == "listed"
    assert host.disk.tasks_path.read_bytes() == before
    assert QApplication.activeModalWidget() is None


def test_invalid_input_is_not_an_archive_admission(host, qtbot):
    for value in (None, {}, _create(True)):
        assert _result(qtbot, host.ops.submit(host.ctx, "create", value)).status == "invalid"
    assert host.disk.load_tasks().value == [] and not host.disk.tasks_path.exists()


@pytest.mark.parametrize("point", ["before-index", "before-json", "after-json"])
def test_kill_around_archive_publish_keeps_old_key_fenced(host, qtbot, point):
    seed(host, 4096)
    project = Path(__file__).resolve().parents[1]
    env = dict(os.environ, PYTHONPATH=str(project))
    child = subprocess.run([sys.executable, "-c", KILL_CHILD, str(host.disk.dir), point],
                           cwd=host.disk.dir, env=env, capture_output=True, timeout=20, check=False)
    assert child.returncode == 91, (child.stdout, child.stderr)
    receipt = _result(qtbot, host.ops.submit(host.ctx, "create", _create()))
    assert receipt.status == ("outcome_unknown" if point == "after-json" else "denied")
    fresh = replace(host.ctx, turn_id="after-kill", operation_id="new")
    requested = host.ops.submit(fresh, "create", _create())
    _click(_card(qtbot), allow=False)
    assert _result(qtbot, requested).status == "denied"
    assert _result(qtbot, host.ops.verify(host.ctx, "create", _create())).status == "outcome_unknown"
    assert host.disk.load_tasks().value == []


KILL_CHILD = '''
import os, sys
from pathlib import Path
from pet.scheduler.store import SchedulerStore
store = SchedulerStore(sys.argv[1])
point = sys.argv[2]
replace = os.replace

def cut(src, dst):
    if ((point == 'before-index' and Path(dst) == store.receipt_archive.path)
            or (point in ('before-json', 'after-json') and Path(dst) == store.tasks_path)):
        if point == 'after-json':
            replace(src, dst)
        os._exit(91)
    replace(src, dst)

os.replace = cut
doc = store.load_tasks()
old = store.receipts_to_archive(doc)
marker = store.stage_receipt_archive(doc, old)
assert store.publish_receipt_archive(doc, old, marker)
raise AssertionError('kill point not reached')
'''


def test_multiple_archives_keep_recent_cancel_and_active_create(host, qtbot):
    seed(host, 4096)
    ctx = replace(host.ctx, turn_id="active", operation_id="active")
    future = host.ops.submit(ctx, "create", _create(every={"period_s": 300}))
    _click(_card(qtbot))
    created = _result(qtbot, future)
    assert created.status == "created"
    service = host.app.scheduler_service
    row = _parse(ctx, "create", _create(every={"period_s": 300}))
    extra = {}
    for i in range(260):
        op = _parse(replace(ctx, turn_id=f"cycle-{i}"), "create", _create())
        extra[op.key] = _record(op, Receipt("denied"))
    doc = service._store.load_tasks()
    assert service._save_host_receipt(doc, extra)
    fresh = replace(ctx, turn_id="another", operation_id="another")
    future = host.ops.submit(fresh, "create", _create())
    _click(_card(qtbot), allow=False)
    assert _result(qtbot, future).status == "denied"
    assert host.disk.load_tasks().archive_marker[1] == 2
    assert row.key in host.disk.load_tasks().host_receipts
    cancel_args = {"taskId": created.task_id}
    future = host.ops.submit(ctx, "cancel", cancel_args)
    _click(_card(qtbot))
    cancelled = _result(qtbot, future)
    assert cancelled.status == "cancelled"
    reboot, assembly = _reopen(host)
    assembly.scheduler_service.timer.stop()
    verified_cancel = _result(qtbot, reboot.verify(ctx, "cancel", cancel_args))
    assert verified_cancel == replace(cancelled, current_state="unavailable")
    verified_create = _result(qtbot, reboot.verify(ctx, "create", _create(every={"period_s": 300})))
    assert verified_create == replace(created, current_state="unavailable")
    assert host.disk.load_tasks().value[0]["state"] == model.STATE_CANCELLED
    reboot_service = assembly.scheduler_service
    refill = {}
    for i in range(260):
        op = _parse(replace(ctx, turn_id=f"cancel-cycle-{i}"), "create", _create())
        refill[op.key] = _record(op, Receipt("denied"))
    assert reboot_service._save_host_receipt(host.disk.load_tasks(), refill)
    future = reboot.submit(replace(ctx, turn_id="post-cancel"), "create", _create())
    _click(_card(qtbot), allow=False)
    assert _result(qtbot, future).status == "denied"
    assert host.disk.load_tasks().archive_marker[1] == 3
    assert _result(qtbot, reboot.submit(ctx, "cancel", cancel_args)).status == "outcome_unknown"
    assert _result(qtbot, reboot.verify(ctx, "cancel", cancel_args)).status == "outcome_unknown"
    assert _result(qtbot, reboot.verify(ctx, "create", _create(every={"period_s": 300}))).status == "outcome_unknown"
    assert QApplication.activeModalWidget() is None
    host.disk.receipt_archive.path.write_bytes(b"not sqlite")
    blocked = _result(qtbot, reboot.submit(replace(ctx, turn_id="novel"), "create", _create()))
    assert (blocked.status, blocked.code) == ("outcome_unknown", "receipt_archive_unavailable")
    assert QApplication.activeModalWidget() is None


def test_archive_publish_failure_blocks_before_confirmation(host, qtbot, monkeypatch):
    seed(host, 4096)
    before = host.disk.tasks_path.read_bytes()
    replace_file = os.replace

    def fail_once(src, dst):
        if Path(dst) == host.disk.receipt_archive.path:
            raise OSError("archive write failed")
        return replace_file(src, dst)

    monkeypatch.setattr(os, "replace", fail_once)
    ctx = replace(host.ctx, turn_id="novel")
    assert _result(qtbot, host.ops.submit(ctx, "create", _create())).status == "task_failed"
    assert host.disk.tasks_path.read_bytes() == before
    assert _result(qtbot, host.ops.verify(host.ctx, "create", _create())).status == "denied"
    assert QApplication.activeModalWidget() is None


def test_archive_worker_cannot_open_card_after_shutdown(host, qtbot, monkeypatch):
    from threading import Event

    from pet.scheduler.receipt_archive import ReceiptArchive

    seed(host, 4096)
    entered, release, committed = Event(), Event(), Event()
    append = ReceiptArchive.append

    def held(self, marker, rows):
        entered.set()
        assert release.wait(10)
        try:
            return append(self, marker, rows)
        finally:
            committed.set()

    monkeypatch.setattr(ReceiptArchive, "append", held)
    before = host.disk.tasks_path.read_bytes()
    fresh = replace(host.ctx, turn_id="closing")
    future = host.ops.submit(fresh, "create", _create())
    try:
        qtbot.waitUntil(entered.is_set)
        host.ops.shutdown()
        assert future.result(timeout=1).status == "withdrawn"
    finally:
        release.set()
    assert committed.wait(5)
    QApplication.processEvents()
    assert QApplication.activeModalWidget() is None
    assert host.disk.tasks_path.read_bytes() == before
