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
from pet.services.scheduler import SchedulerAssembly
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


# ---------------------------------------------------------------- P2：面板关总开关
#
# 缺陷现场：`_sync_scheduler_service()` 的关闭分支会 `_release_todo_source()`，但面板走的是
# `service.on_enabled_changed(False)`——它只停了自己的表。于是「面板开着把总开关关掉」
# 之后：调度器不再 tick，待办自己的 30s 表也没人起回来，提醒静默停摆，界面上什么
# 提示都没有。

class _AssemblyConfig:
    def __init__(self, config_dir) -> None:
        self.dir = str(config_dir)
        self.instance_id = ""
        self.path = str(config_dir / "config.json")
        self.data = {"scheduler_enabled": True}

    def get(self, key, default=None):
        return self.data.get(key, default)

    def set(self, key, value):
        self.data[key] = value

    def chat_settings(self):
        return None


class _AssemblyShell(SchedulerAssembly):
    """`AppShell` 上与本用例相关的那几个字段（用真装配族，不重写被测方法）。"""

    def __init__(self, config, todo) -> None:
        self.config = config
        self.todo_service = todo
        self.win = None
        self.scheduler_service = None
        self.scheduler_panel = None
        self._pending_todo_source = None


def _assembled(tmp_path):
    reminder = _reminder(tmp_path)
    shell = _AssemblyShell(_AssemblyConfig(tmp_path), reminder)
    shell.assemble_scheduler()
    assert shell.attach_todo_tick_source(reminder) is True
    shell._sync_scheduler_service()  # noqa: SLF001 - 装配入口（assemble 只建对象不启动）
    assert shell.scheduler_service is not None
    return shell, reminder


def test_p2_turning_the_panel_switch_off_hands_the_todo_tick_back(qt_app, tmp_path):
    """面板关总开关 → 待办自己的 30s 表必须起来，且调度器不再驱动待办（不许两套表）。"""
    shell, reminder = _assembled(tmp_path)
    service = shell.scheduler_service
    assert service._todo_source is not None, "接管状态下调度器才是唯一 tick"  # noqa: SLF001
    assert reminder._timer.isActive() is False  # noqa: SLF001

    service.on_enabled_changed(False)  # 面板勾掉「启用定时任务」走的就是这一行

    assert reminder._timer.isActive() is True, "关掉调度器后待办提醒必须继续跑"  # noqa: SLF001
    assert service._todo_source is None, "关掉后调度器不许再驱动待办"  # noqa: SLF001
    assert shell._pending_todo_source is reminder, "关掉不等于忘掉：重新打开要能再接管"  # noqa: SLF001
    service.stop()


def test_p2_turning_it_back_on_takes_the_tick_over_again(qt_app, tmp_path):
    """消融方向：再打开时回到单一内核（否则待办自己的表 + 调度器两套都在跑）。"""
    shell, reminder = _assembled(tmp_path)
    service = shell.scheduler_service
    service.on_enabled_changed(False)
    assert reminder._timer.isActive() is True  # noqa: SLF001

    service.on_enabled_changed(True)

    assert reminder._timer.isActive() is False, "重新接管后待办不许自己再跑一张表"  # noqa: SLF001
    assert service._todo_source is not None  # noqa: SLF001
    service.stop()


def test_p2_the_config_path_still_hands_the_tick_back(qt_app, tmp_path):
    """另一条关闭路径（配置/设置侧 `_sync_scheduler_service`）结论必须一致。"""
    shell, reminder = _assembled(tmp_path)
    service = shell.scheduler_service
    shell.config.set("scheduler_enabled", False)

    shell._sync_scheduler_service()  # noqa: SLF001

    assert reminder._timer.isActive() is True  # noqa: SLF001
    assert service._todo_source is None  # noqa: SLF001
    service.stop()
