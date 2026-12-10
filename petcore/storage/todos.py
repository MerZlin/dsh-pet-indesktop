"""待办 v2 共享模型与存储（零 Qt、零网络）。

``examples/petcore-mods/reminder.todo`` 与 ``petcore todo`` CLI 共用本模块：
- 严格保留 v2 文档格式（``todo-slot-N-v2.json``）与旧版 v1 备份（``todo-slot-N-legacy-v1.json``）；
- 磁盘写仍经 ``petcore.mods.json_store``（保证原子写与既有测试行为一致）；
- ``TodoStore.reload_if_changed()`` 按 ``(mtime_ns, size)`` 检测外部 CLI 写入并热刷新。
"""

from __future__ import annotations

from contextlib import nullcontext
from copy import deepcopy
from datetime import date as Date, datetime, time as Time, timedelta
from pathlib import Path
from uuid import uuid4

from ..mods.json_store import read_json, write_json
from .config_lock import config_write_lock

GRACE = timedelta(minutes=10)

MIGRATION_STATUSES = frozenset({
    "not_needed",
    "migrated",
    "already_migrated",
    "skipped_invalid",
    "failed_backup",
    "failed_write",
    "failed_validation",
})


def new_item(title, *, kind="none", date="", time=""):
    return {
        "id": uuid4().hex,
        "title": str(title),
        "kind": kind,
        "date": date,
        "time": time,
        "enabled": True,
        "archived": False,
        "marks": {},
    }


def new_state(legacy):
    return {
        "schema_version": 2,
        "items": [new_item(text) for text in legacy if isinstance(text, str)],
    }


def validate(state):
    if (
        not isinstance(state, dict)
        or state.get("schema_version") != 2
        or not isinstance(state.get("items"), list)
    ):
        raise ValueError("unsupported todo document")
    ids = set()
    for entry in state["items"]:
        if (
            not isinstance(entry, dict)
            or not isinstance(entry.get("id"), str)
            or not entry["id"]
            or entry["id"] in ids
            or not isinstance(entry.get("title"), str)
            or entry.get("kind") not in {"none", "once", "daily"}
            or not isinstance(entry.get("enabled"), bool)
            or not isinstance(entry.get("archived"), bool)
            or not isinstance(entry.get("marks"), dict)
        ):
            raise ValueError("invalid todo entry; original file preserved")
        ids.add(entry["id"])
        if entry["kind"] == "once":
            Date.fromisoformat(entry.get("date", ""))
        if entry["kind"] != "none":
            value = entry.get("time", "")
            if not isinstance(value, str) or Time.fromisoformat(value).strftime("%H:%M") != value:
                raise ValueError("todo time must be HH:MM")
        for phase, stamp in entry["marks"].items():
            if phase not in {"lead", "due"} or not isinstance(stamp, str):
                raise ValueError("invalid todo occurrence")
            if datetime.fromisoformat(stamp).strftime("%Y-%m-%dT%H:%M") != stamp:
                raise ValueError("invalid todo occurrence")
    return state


def _occurrences(entry, now):
    if not entry["enabled"] or entry["archived"] or entry["kind"] == "none":
        return ()
    clock = Time.fromisoformat(entry["time"])
    days = (
        [now.date() + timedelta(days=n) for n in (-1, 0, 1)]
        if entry["kind"] == "daily"
        else [Date.fromisoformat(entry["date"])]
    )
    return tuple(datetime.combine(day, clock) for day in days)


def _phases(due, lead):
    return (("lead", due - timedelta(minutes=lead)), ("due", due)) if lead else (("due", due),)


def advance(state, now, *, lead_minutes=5, enabled=True):
    updated = deepcopy(state)
    fires = []
    if not enabled:
        return updated, fires
    lead = max(0, min(60, int(lead_minutes)))
    for entry in updated["items"]:
        for due in _occurrences(entry, now):
            occurrence = due.strftime("%Y-%m-%dT%H:%M")
            for phase, at in _phases(due, lead):
                if at > now or occurrence <= entry["marks"].get(phase, ""):
                    continue
                entry["marks"][phase] = occurrence
                if now <= at + GRACE:
                    fires.append(
                        {
                            "id": entry["id"],
                            "title": entry["title"],
                            "phase": phase,
                            "occurrence": occurrence,
                            "at": at.strftime("%Y-%m-%dT%H:%M"),
                        }
                    )
            if entry["kind"] == "once" and now > due + GRACE:
                entry["archived"] = True
    return updated, fires


def next_reminder(state, now, *, lead_minutes=5):
    candidates = []
    for entry in state["items"]:
        for due in _occurrences(entry, now):
            occurrence = due.strftime("%Y-%m-%dT%H:%M")
            for phase, at in _phases(due, max(0, min(60, int(lead_minutes)))):
                if at >= now and occurrence > entry["marks"].get(phase, ""):
                    candidates.append(
                        {
                            "id": entry["id"],
                            "title": entry["title"],
                            "phase": phase,
                            "at": at.strftime("%Y-%m-%dT%H:%M"),
                            "occurrence": occurrence,
                        }
                    )
    return min(candidates, key=lambda x: (x["at"], x["id"])) if candidates else None


def todo_file_path(todo_dir: Path, slot: int) -> Path:
    if not isinstance(slot, int) or isinstance(slot, bool) or not 0 <= slot <= 128:
        raise ValueError("invalid pet slot")
    return Path(todo_dir) / f"todo-slot-{slot}-v2.json"


def _file_signature(path: Path) -> tuple[int, int] | None:
    try:
        stat = path.stat()
    except OSError:
        return None
    return int(stat.st_mtime_ns), int(stat.st_size)


def peek_state(todo_dir: Path, slot: int, legacy=()) -> tuple[dict, bool]:
    """只读读取待办状态：若 v2 尚不存在则仅在内存按 legacy 生成，绝不写盘。"""
    path = todo_file_path(todo_dir, slot)
    if path.exists():
        return validate(read_json(path)), True
    backup = Path(todo_dir) / f"todo-slot-{slot}-legacy-v1.json"
    if backup.exists():
        original = read_json(backup)
        if not isinstance(original, list) or not all(isinstance(x, str) for x in original):
            raise ValueError("invalid migration backup; preserved")
        return new_state(original), False
    return new_state([x for x in legacy if isinstance(x, str)]), False


class TodoStore:
    def __init__(self, root, slot, legacy=(), *, lock_root: Path | None = None):
        if not isinstance(slot, int) or isinstance(slot, bool) or not 0 <= slot <= 128:
            raise ValueError("invalid pet slot")
        self.root = Path(root)
        self.slot = slot
        self.lock_root = Path(lock_root) if lock_root is not None else None
        self.path = self.root / f"todo-slot-{slot}-v2.json"
        self.diagnostics: list[dict[str, str]] = []
        self.migration_status = "not_needed"
        self._signature: tuple[int, int] | None = None
        if self.path.exists():
            try:
                self.state = validate(read_json(self.path))
            except (OSError, ValueError, TypeError) as exc:
                self.migration_status = "failed_validation"
                self._diagnose("failed_validation", self.path, exc)
                raise ValueError(
                    "failed_validation: invalid todo document; original file preserved"
                ) from exc
            self.migration_status = "already_migrated"
            self._diagnose("already_migrated", self.path, "v2-present")
            self._signature = _file_signature(self.path)
        else:
            backup = self.root / f"todo-slot-{slot}-legacy-v1.json"
            try:
                if backup.exists():
                    original = read_json(backup)
                    if not isinstance(original, list) or not all(
                        isinstance(x, str) for x in original
                    ):
                        raise ValueError("invalid migration backup; preserved")
                else:
                    original = [x for x in legacy if isinstance(x, str)]
                    write_json(backup, original)
            except OSError as exc:
                self.migration_status = "failed_backup"
                self._diagnose("failed_backup", backup, exc)
                raise OSError(
                    "failed_backup: todo migration source was not backed up"
                ) from exc
            except (ValueError, TypeError) as exc:
                self.migration_status = "skipped_invalid"
                self._diagnose("skipped_invalid", backup, exc)
                raise
            state = new_state(original)
            try:
                write_json(self.path, state)
            except OSError as exc:
                self.migration_status = "failed_write"
                self._diagnose("failed_write", self.path, exc)
                raise OSError("failed_write: todo v2 document was not written") from exc
            self.state = state
            self.migration_status = "migrated"
            self._diagnose("migrated", self.path, "legacy-preserved")
            self._signature = _file_signature(self.path)

    def _lock(self):
        return config_write_lock(self.lock_root) if self.lock_root is not None else nullcontext()

    def _diagnose(self, status, path, error):
        if status not in MIGRATION_STATUSES:
            raise ValueError(f"unknown migration status: {status}")
        self.diagnostics.append(
            {"status": status, "path": str(path), "error": str(error)}
        )

    def reload_if_changed(self) -> bool:
        """若外部进程修改了 ``todo-slot-N-v2.json``，按文件签名热刷新内存状态。"""
        sig = _file_signature(self.path)
        if sig is None or sig == self._signature:
            return False
        try:
            fresh = validate(read_json(self.path))
        except (OSError, ValueError, TypeError):
            return False
        self.state = fresh
        self._signature = sig
        return True

    def save(self, state):
        try:
            validate(state)
        except (ValueError, TypeError) as exc:
            self._diagnose("failed_validation", self.path, exc)
            raise
        if state != self.state:
            with self._lock():
                try:
                    write_json(self.path, state)
                except OSError as exc:
                    self._diagnose("failed_write", self.path, exc)
                    raise
                self.state = deepcopy(state)
                self._signature = _file_signature(self.path)


__all__ = [
    "GRACE",
    "MIGRATION_STATUSES",
    "TodoStore",
    "advance",
    "new_item",
    "new_state",
    "next_reminder",
    "peek_state",
    "todo_file_path",
    "validate",
]
