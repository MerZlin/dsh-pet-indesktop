# -*- coding: utf-8 -*-
"""GUI 写快照与回执结算落盘的竞态：结算已经写盘、GUI 还没 apply 的窗口里，
GUI 的旧快照不许把已 ack 的回执写回，也不许抹掉刚落盘的缺口/容量标记。

替身只放在既有注入面：`SchedulerStore._atomic_write` 的内存磁盘替身、以及
`ReceiptSettlements._spawn` 的真线程工厂。锁、事务、Event 都是真的，不靠 sleep。
"""

import json
import threading
from datetime import datetime, timezone

from pet.scheduler import model, store, timeline
from pet.scheduler.harness_receipts import publication
from pet.scheduler.service import SchedulerService
from tests.scheduler_harness import FakeDelivery
from tests.test_scheduler_host_operations import qtbot as qtbot

NOW = datetime(2031, 1, 1, tzinfo=timezone.utc)


class MemoryStore(store.SchedulerStore):
    """只替换文件读写：锁、事务与序列化仍走真实 `SchedulerStore`。"""

    def __init__(self, tmp_path):
        super().__init__(tmp_path)
        self.files = {}
        self.after_write = None

    def _atomic_write(self, path, text, *, fsync):
        self.files[path.name] = text
        if self.after_write is not None:
            self.after_write(path, text)

    def _read_state(self):
        text = self.files.get(self.state_path.name)
        if text is None:
            return store.LoadResult(model.empty_state(), "missing", self.state_path)
        try:
            cleaned = model.clean_state(json.loads(text))
        except ValueError:
            cleaned = None
        if cleaned is None:
            return store.LoadResult(model.empty_state(), "corrupt", self.state_path)
        return store.LoadResult(cleaned, "ok", self.state_path)

    def load_tasks(self):
        text = self.files.get(self.tasks_path.name)
        if text is None:
            return store.LoadResult([], "missing", self.tasks_path)
        raw = json.loads(text)
        tasks = [task for task in raw.get("tasks", []) if isinstance(task, dict)]
        receipts = raw.get("host_receipts", {})
        marker = raw.get("receipt_archive")
        return store.LoadResult(tasks, "ok", self.tasks_path, host_receipts=receipts,
                                archive_marker=tuple(marker) if marker else None)

    def task_signature(self):
        text = self.files.get(self.tasks_path.name)
        return None if text is None else (self.tasks_path.name, len(text), hash(text))


def _task(root, task_id):
    return {"task_id": task_id, "kind": timeline.KIND_EVERY, "state": model.STATE_ENABLED,
            "host_owner": {"store_id": str(root), "profile_id": "profile:test", "backend_id": "backend:test",
                           "product_id": "product:test", "workspace_id": "workspace:test"},
            "host_source": {"session_id": "session:test", "branch_id": "branch:test", "turn_id": "turn:test",
                            "operation_id": "op:test"}, "host_receipt_token": f"token:{task_id}"}


def _item(task, key="once", phase="occurrence"):
    return publication(task, phase, NOW, key=key if phase == "occurrence" else "")


def _service(tmp_path, qtbot):
    disk = MemoryStore(tmp_path)
    delivery = FakeDelivery()
    service = SchedulerService(config_dir=tmp_path, store_override=disk, delivery=delivery,
                               presence_provider=delivery.presence, enabled_provider=lambda: True,
                               clock=lambda: NOW)
    return service, disk


def _race(service, disk, *, submit_kwargs, trigger, write_gui):
    """先让结算线程持写锁写到目标一步并停住；GUI 线程在同一写边界等锁；
    放行后 join 两边，返回尚未 apply 的结算结论。"""
    settlements = service._receipt_outbox.settlements
    results = []

    def post(result):
        results.append(result)
        return True

    settlements.bind(post)
    spawned = []

    def spawn(name, target):
        thread = threading.Thread(target=target, name=name, daemon=True)
        spawned.append(thread)
        thread.start()

    settlements._spawn = spawn

    settled = threading.Event()
    release = threading.Event()
    gate = {"fired": False}

    def after_write(path, text):
        if gate["fired"] or path not in (disk.state_path, disk.tasks_path):
            return
        if trigger(path, text):
            gate["fired"] = True
            settled.set()
            if not release.wait(10):
                raise AssertionError("settlement gate timed out")

    disk.after_write = after_write

    gui_ident = {}
    gui_entered = threading.Event()
    original_settled_state = service._receipt_outbox.settled_state
    original_settled_tasks = service._receipt_outbox.settled_tasks
    original_transaction = disk.write_transaction

    def watched_settled_state(state):
        result = original_settled_state(state)
        if threading.get_ident() == gui_ident.get("id"):
            gui_entered.set()
        return result

    def watched_settled_tasks(tasks):
        result = original_settled_tasks(tasks)
        if threading.get_ident() == gui_ident.get("id"):
            gui_entered.set()
        return result

    def watched_transaction():
        if threading.get_ident() == gui_ident.get("id"):
            gui_entered.set()
        return original_transaction()

    service._receipt_outbox.settled_state = watched_settled_state
    service._receipt_outbox.settled_tasks = watched_settled_tasks
    disk.write_transaction = watched_transaction
    gui_outcome = {}

    def gui_main():
        gui_ident["id"] = threading.get_ident()
        try:
            gui_outcome["result"] = write_gui(service)
        except BaseException as exc:  # noqa: BLE001 - surfaced below
            gui_outcome["error"] = exc

    gui_thread = threading.Thread(target=gui_main, name="gui-writer", daemon=True)
    try:
        settlements.submit(**submit_kwargs)
        assert settled.wait(10), "settlement did not reach the gated write"
        gui_thread.start()
        assert gui_entered.wait(10), "GUI write did not reach the snapshot boundary"
        release.set()
        for thread in (*spawned, gui_thread):
            thread.join(10)
        assert not any(thread.is_alive() for thread in (*spawned, gui_thread)), "worker did not finish"
    finally:
        release.set()
        disk.after_write = None
        service._receipt_outbox.settled_state = original_settled_state
        service._receipt_outbox.settled_tasks = original_settled_tasks
        disk.write_transaction = original_transaction
    assert "error" not in gui_outcome, gui_outcome.get("error")
    assert gui_outcome.get("result") is True
    assert len(results) == 1
    return results[0]


def _disk_state(disk):
    return json.loads(disk.files[disk.state_path.name])


def test_accepted_state_ack_is_not_written_back_by_stale_gui_snapshot(tmp_path, qtbot):
    service, disk = _service(tmp_path, qtbot)
    task = _task(tmp_path, "a")
    item_x = _item(task, "x")
    token_x = item_x["receipt"]["sourceEventId"]
    service._tasks = [task]
    service._state["receipt_outbox"] = {token_x: item_x}
    assert service._save_tasks()
    assert service._save_state(fsync=True)
    item_y = _item(task, "new")
    token_y = item_y["receipt"]["sourceEventId"]
    service._state["receipt_outbox"][token_y] = item_y
    service._state["last_seen_wall"] = "2031-01-02T00:00:00.000Z"

    result = _race(service, disk, submit_kwargs={"generation": 0, "ids": (token_x,)},
                   trigger=lambda path, text: path == disk.state_path and token_x not in text,
                   write_gui=lambda svc: svc._save_state(fsync=True))

    persisted = _disk_state(disk)
    assert token_x not in persisted.get("receipt_outbox", {}), "结算已 ack 的条目被 GUI 旧快照写回"
    assert token_y in persisted.get("receipt_outbox", {}), "GUI 的新回执条目被吞掉"
    assert persisted["last_seen_wall"] == "2031-01-02T00:00:00.000Z"
    assert result.state_ids == (token_x,)
    assert token_x in service._receipt_outbox.settlements.committed_ids()
    assert token_x in service._state["receipt_outbox"], "apply 之前内存仍是旧值"

    service._receipt_outbox.apply(result)
    assert token_x not in service._state["receipt_outbox"]
    assert token_y in service._state["receipt_outbox"]
    assert not service._receipt_outbox.settlements.committed_ids()


def test_accepted_task_ack_is_not_written_back_by_stale_gui_snapshot(tmp_path, qtbot):
    service, disk = _service(tmp_path, qtbot)
    task = _task(tmp_path, "a")
    item = _item(task, phase="created")
    token = item["receipt"]["sourceEventId"]
    task["receipt_outbox"] = [item]
    service._tasks = [task]
    assert service._save_tasks()
    assert service._save_state(fsync=True)
    service._tasks[0]["state"] = model.STATE_PAUSED

    result = _race(service, disk, submit_kwargs={"generation": 0, "ids": (token,)},
                   trigger=lambda path, text: path == disk.tasks_path and token not in text,
                   write_gui=lambda svc: svc._save_tasks())

    persisted = disk.load_tasks().value[0]
    assert not persisted.get("receipt_outbox"), "任务定义里已 ack 的回执被 GUI 旧快照写回"
    assert persisted["state"] == model.STATE_PAUSED, "GUI 的新任务状态被吞掉"
    assert result.task_ids == (token,)
    assert token in service._receipt_outbox.settlements.committed_ids()
    assert task["receipt_outbox"] == [item], "apply 之前内存仍是旧值"

    service._receipt_outbox.apply(result)
    assert not service._tasks[0].get("receipt_outbox")
    assert service._tasks[0]["state"] == model.STATE_PAUSED
    assert not service._receipt_outbox.settlements.committed_ids()


def test_retired_gap_is_not_erased_by_stale_gui_snapshot(tmp_path, qtbot):
    service, disk = _service(tmp_path, qtbot)
    task = _task(tmp_path, "a")
    item_x = _item(task, "x")
    token_x = item_x["receipt"]["sourceEventId"]
    service._tasks = [task]
    service._state["receipt_outbox"] = {token_x: item_x}
    assert service._save_tasks()
    assert service._save_state(fsync=True)
    item_y = _item(task, "new")
    token_y = item_y["receipt"]["sourceEventId"]
    service._state["receipt_outbox"][token_y] = item_y

    result = _race(service, disk, submit_kwargs={"generation": 0, "retired": (token_x,)},
                   trigger=lambda path, text: (path == disk.state_path and token_x not in text
                                               and '"receipt_gap": true' in text),
                   write_gui=lambda svc: svc._save_state(fsync=True))

    persisted = _disk_state(disk)
    assert persisted.get("receipt_gap") is True, "刚建立的缺口证据被 GUI 旧快照抹掉"
    assert token_x not in persisted.get("receipt_outbox", {})
    assert token_y in persisted.get("receipt_outbox", {}), "GUI 的新回执条目被吞掉"
    assert result.gap is True
    assert result.state_ids == (token_x,)
    assert service._receipt_outbox.settlements.pending_facts()[1] is True

    service._receipt_outbox.apply(result)
    assert service._state.get("receipt_gap") is True
    assert token_x not in service._state["receipt_outbox"]
    assert token_y in service._state["receipt_outbox"]


def test_capacity_full_marker_is_not_erased_by_stale_gui_snapshot(tmp_path, qtbot):
    service, disk = _service(tmp_path, qtbot)
    task = _task(tmp_path, "a")
    item_x = _item(task, "x")
    token_x = item_x["receipt"]["sourceEventId"]
    service._tasks = [task]
    service._state["receipt_outbox"] = {token_x: item_x}
    assert service._save_tasks()
    assert service._save_state(fsync=True)
    item_y = _item(task, "new")
    token_y = item_y["receipt"]["sourceEventId"]
    service._state["receipt_outbox"][token_y] = item_y
    owner = task["host_owner"]

    result = _race(service, disk, submit_kwargs={"generation": 0, "reported": (owner,)},
                   trigger=lambda path, text: (path == disk.state_path
                                               and '"receipt_projection_full"' in text),
                   write_gui=lambda svc: svc._save_state(fsync=True))

    persisted = _disk_state(disk)
    assert persisted.get("receipt_projection_full", {}).get("owners"), "刚写下的容量满标记被 GUI 旧快照抹掉"
    assert token_x in persisted.get("receipt_outbox", {}), "未 ack 的条目不应被这轮结算删掉"
    assert token_y in persisted.get("receipt_outbox", {}), "GUI 的新回执条目被吞掉"
    assert result.record is not None
    assert service._receipt_outbox.settlements.pending_facts()[2] is not None

    service._receipt_outbox.apply(result)
    assert service._state["receipt_projection_full"]["owners"]
    assert token_y in service._state["receipt_outbox"]


def test_capacity_clear_is_not_reverted_by_stale_gui_snapshot(tmp_path, qtbot):
    service, disk = _service(tmp_path, qtbot)
    task = _task(tmp_path, "a")
    item_x = _item(task, "x")
    token_x = item_x["receipt"]["sourceEventId"]
    owner = task["host_owner"]
    service._tasks = [task]
    service._state["receipt_outbox"] = {token_x: item_x}
    service._state["receipt_projection_full"] = {"owners": [owner], "unattributed": False}
    assert service._save_tasks()
    assert service._save_state(fsync=True)
    item_y = _item(task, "new")
    token_y = item_y["receipt"]["sourceEventId"]
    service._state["receipt_outbox"][token_y] = item_y

    result = _race(service, disk, submit_kwargs={"generation": 0, "available": (owner,)},
                   trigger=lambda path, text: (path == disk.state_path
                                               and '"receipt_projection_full"' not in text),
                   write_gui=lambda svc: svc._save_state(fsync=True))

    persisted = _disk_state(disk)
    assert "receipt_projection_full" not in persisted, "刚清掉的容量满标记被 GUI 旧快照写回"
    assert token_x in persisted.get("receipt_outbox", {})
    assert token_y in persisted.get("receipt_outbox", {}), "GUI 的新回执条目被吞掉"
    assert result.clear is not None
    assert service._receipt_outbox.settlements.pending_facts()[2] is not None

    service._receipt_outbox.apply(result)
    assert "receipt_projection_full" not in service._state
    assert token_y in service._state["receipt_outbox"]
