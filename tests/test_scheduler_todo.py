# -*- coding: utf-8 -*-
"""v3 与 `todo_reminder` 的单一内核用例（S13：迁移 + 回归 + 不重复投递 + 回退）。

`tests/test_todo_reminder.py` 的断言一行未改（断言 a 由跑那份套件本身证明）；本文件只
覆盖"调度器接管后"的新增语义：盖戳迁移、不重复投递、回退开关与冲突回退。

旧 `fired_*_slot` 字段**保留不删**（回退时需要），所以这里同时断言"旧字段还在"。
"""

from __future__ import annotations

import os
from datetime import datetime

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtWidgets import QApplication

from pet.scheduler import service as service_module
from pet.scheduler import store, timeline
from pet.scheduler.todo_adapter import (
    ENV_OWN_TICK,
    TodoSource,
    legacy_slot_keys,
    owns_todo_tick,
    todo_occurrence_key,
)
from pet.todo.reminder import (
    TodoReminderService,
    TodoStore,
    new_todo_item,
    todo_items_path,
)
from tests.scheduler_harness import FakeDelivery, Harness, MutableClock


@pytest.fixture(autouse=True)
def _harness_cleanup():
    """每个用例收尾都停表 + join worker：不留跨用例的定时器/线程（实机踩过 access violation）。"""
    yield
    from tests.scheduler_harness import stop_all

    stop_all()


@pytest.fixture(scope="module")
def qt_app():
    app = QApplication.instance() or QApplication([])
    yield app


class _FakeWin:
    def __init__(self) -> None:
        self.bubbles: list[str] = []
        self.occupied = False

    def isVisible(self) -> bool:
        return True

    def show_bubble(self, text, duration_ms=3200, subtitle=None) -> bool:
        if self.occupied:
            return False
        self.bubbles.append(str(text))
        return True


class _FakeApp:
    """待办服务的最小宿主（与 `tests/test_todo_reminder.py` 的同族替身）。"""

    def __init__(self, config_dir) -> None:
        self.config = _Config(config_dir)
        self.win = _FakeWin()
        self.notifies: list[tuple] = []
        self.modern_settings_dialog = None
        self.chat_settings_dialog = None

    def system_notify(self, title, message, *, on_click=None, duration_ms=5000):
        self.notifies.append((title, message, on_click))

    def ensure_audio_channel(self):
        return None


class _Config:
    def __init__(self, config_dir) -> None:
        self.dir = config_dir
        self.instance_id = ""
        self._data = {
            "todo_reminder_enabled": True,
            "todo_reminder_lead_minutes": 0,
            "todo_reminder_speak": False,
            "system_notifications_enabled": True,
        }

    def get(self, key, default=None):
        return self._data.get(key, default)


def _reminder(config_dir) -> TodoReminderService:
    service = TodoReminderService(_FakeApp(config_dir))
    service.apply_config()
    return service


def test_s13_env_switch_defaults_on_and_parses_values():
    assert owns_todo_tick({}) is True
    assert owns_todo_tick({ENV_OWN_TICK: "false"}) is False
    assert owns_todo_tick({ENV_OWN_TICK: "1"}) is True


def test_s13_key_shape_is_documented_hash():
    key = todo_occurrence_key("item-1", "2026-10-23T15:00#due")
    assert key.startswith("todo:")
    assert len(key) == len("todo:") + 16
    assert key == todo_occurrence_key("item-1", "2026-10-23T15:00#due")


def test_s13_no_duplicate_delivery_within_the_same_minute(qt_app, tmp_path):
    """同一 item_id 的 due 档在同一分钟只产生 1 条提醒（气泡/通知/暂存合计 = 1）。"""
    reminder = _reminder(tmp_path)
    store_ = TodoStore(todo_items_path(tmp_path))
    item = new_todo_item("站会", "daily", "10:00")
    store_.save([item])
    reminder.apply_config()

    harness = Harness(tmp_path)
    harness.clock.moment = datetime(2026, 9, 4, 2, 1)  # 与本地时间同族即可
    source = TodoSource(reminder, scheduler=harness.service, owns=True)
    assert harness.service.attach_todo_source(source) is True

    now = datetime(2026, 9, 4, 10, 1)  # naive 本地时间
    delivered = source.tick(now)
    again = source.tick(now)
    assert len(delivered) == 1
    assert again == [], "同一 occurrence 不许在下一拍重复投递"
    total = len(reminder._app.win.bubbles) + len(reminder._app.notifies)  # noqa: SLF001
    assert total == 1


def test_s13_legacy_stamp_is_migrated_and_not_redelivered(qt_app, tmp_path):
    """预置旧 `fired_due_slot` 的条目 → 启动后该 occurrence 不重发。"""
    reminder = _reminder(tmp_path)
    store_ = TodoStore(todo_items_path(tmp_path))
    item = new_todo_item("站会", "daily", "10:00")
    item["fired_due_slot"] = "2026-09-04T10:00#due"
    store_.save([item])
    reminder.apply_config()

    keys = legacy_slot_keys(reminder.items()[0], lead_minutes=0, now=datetime(2026, 9, 4, 10, 5))
    assert keys == [todo_occurrence_key(item["id"], "2026-09-04T10:00#due")]

    harness = Harness(tmp_path)
    harness.clock.moment = datetime(2026, 9, 4, 2, 5)
    source = TodoSource(reminder, scheduler=harness.service, owns=True)
    assert harness.service.attach_todo_source(source) is True

    delivered = source.tick(datetime(2026, 9, 4, 10, 5))
    assert delivered == [], "已迁移的槽位不许再投递一次"
    assert reminder.items()[0]["fired_due_slot"] == "2026-09-04T10:00#due", "旧字段保留不删"


def test_s13_switch_off_keeps_old_30s_table(qt_app, tmp_path, monkeypatch):
    monkeypatch.setenv(ENV_OWN_TICK, "false")
    reminder = _reminder(tmp_path)
    store_ = TodoStore(todo_items_path(tmp_path))
    store_.save([new_todo_item("站会", "daily", "10:00")])
    reminder.apply_config()

    harness = Harness(tmp_path)
    source = TodoSource(reminder, scheduler=harness.service)
    assert source.active is False
    assert harness.service.attach_todo_source(source) is False
    # 回退时服务自己那张 30s 表必须起来（旧行为逐位不变）
    reminder.start_own_tick()
    assert reminder._timer.isActive() is True  # noqa: SLF001
    reminder.stop()


def test_s13_unreadable_items_file_falls_back(qt_app, tmp_path):
    path = todo_items_path(tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{definitely not json", encoding="utf-8")
    reminder = _reminder(tmp_path)
    source = TodoSource(reminder, scheduler=Harness(tmp_path).service)
    assert source.precheck() is False
    assert source.active is False
    assert source.fallback_reason == "todo_items_unreadable"


def test_s13_migration_conflict_falls_back_without_losing_items(qt_app, tmp_path, caplog):
    reminder = _reminder(tmp_path)
    path = todo_items_path(tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    # 同一槽位出现两次 = 迁移期"同一 item_id+slot 两个不同 key"的可观测形态
    duplicate = new_todo_item("站会", "daily", "10:00")
    duplicate["fired_due_slot"] = "2026-09-04T10:00#due"
    other = new_todo_item("午饭", "daily", "12:00")
    other["fired_due_slot"] = "2026-09-04T10:00#due"
    TodoStore(path).save([duplicate, other])
    reminder.apply_config()

    harness = Harness(tmp_path)
    source = TodoSource(reminder, scheduler=harness.service)
    with caplog.at_level("WARNING"):
        assert source.precheck() is False
    assert source.active is False
    assert source.fallback_reason == "migration_key_conflict"
    assert any("回退" in record.getMessage() for record in caplog.records)
    assert len(reminder.items()) == 2, "回退时条目零丢失"


def test_s13_scheduler_tick_drives_todo_without_own_timer(qt_app, tmp_path):
    """接管后调度器的一次 tick 就把到点的待办发出来（待办服务自己不跑表）。"""
    reminder = _reminder(tmp_path)
    TodoStore(todo_items_path(tmp_path)).save([new_todo_item("站会", "daily", "10:00")])
    reminder.apply_config()

    harness = Harness(tmp_path)
    source = TodoSource(reminder, scheduler=harness.service, owns=True)
    assert harness.service.attach_todo_source(source) is True
    delivered = source.tick(datetime(2026, 9, 4, 10, 1))
    assert len(delivered) == 1
    assert reminder._timer.isActive() is False  # noqa: SLF001
