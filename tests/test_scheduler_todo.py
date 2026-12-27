# -*- coding: utf-8 -*-
"""v3 与 `todo_reminder` 的单一内核用例（S13：迁移 + 回归 + 不重复投递 + 回退）。

`tests/test_todo_reminder.py` 的断言一行未改（断言 a 由跑那份套件本身证明）；本文件只
覆盖"调度器接管后"的新增语义：盖戳迁移、不重复投递、回退开关与冲突回退。

旧 `fired_*_slot` 字段**保留不删**（回退时需要），所以这里同时断言"旧字段还在"。
"""

from __future__ import annotations

import os
import time
from datetime import datetime, timedelta

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QEventLoop
from PySide6.QtWidgets import QApplication

from pet.scheduler import engine
from pet.scheduler import model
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
from pet.services.todo import TodoAssembly
from pet.todo.reminder import (
    TodoReminderService,
    TodoStore,
    new_todo_item,
    todo_items_path,
)
from tests.scheduler_harness import FakeDelivery, Harness, MutableClock

#: 本文件建起来的主机（真装配族 + 真服务）；用例收尾统一停表。
#: 与 `scheduler_harness.stop_all` 同一个理由：断言失败也要停表，否则残留的
#: 真实 QTimer 会在后续用例里响（实机踩过 access violation）。
_LIVE_HOSTS: list = []


@pytest.fixture(autouse=True)
def _harness_cleanup():
    """每个用例收尾都停表 + join worker：不留跨用例的定时器/线程（实机踩过 access violation）。"""
    yield
    from tests.scheduler_harness import stop_all

    for host in list(_LIVE_HOSTS):
        host.shutdown()
    _LIVE_HOSTS.clear()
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
    # 待办服务启动时的那一步登记（真路径由 `TodoReminderService.start()` 调用）。此刻
    # 调度器对象在、表还没起来，所以结论是"归待办自己"：返回的是**当下的结论**（真接管
    # 成功才 True），不是"以后会接管"的预测——预测型返回值会让两套表都停着。
    assert shell.attach_todo_tick_source(reminder) is False
    assert shell.todo_tick_owner == "todo"
    shell._sync_scheduler_service()  # noqa: SLF001 - 装配入口（assemble 只建对象不启动）
    assert shell.scheduler_service is not None
    assert shell.todo_tick_owner == "scheduler"
    return shell, reminder


def test_p2_turning_the_panel_switch_off_hands_the_todo_tick_back(qt_app, tmp_path):
    """面板关总开关 → 待办自己的 30s 表必须起来，且调度器不再驱动待办（不许两套表）。

    顺序照真面板：`_on_enabled_toggled` 先落盘（`_persist`）再 `on_enabled_changed`。
    内核的开关真值是 `enabled_provider`（读配置），所以替身必须按同一个顺序翻配置，
    否则测的是"面板从没写盘"的状态——那不是任何用户的路径。
    """
    shell, reminder = _assembled(tmp_path)
    service = shell.scheduler_service
    assert service._todo_source is not None, "接管状态下调度器才是唯一 tick"  # noqa: SLF001
    assert reminder._timer.isActive() is False  # noqa: SLF001

    shell.config.set("scheduler_enabled", False)  # 面板先落盘
    service.on_enabled_changed(False)  # 再动内核（面板这一行）

    assert reminder._timer.isActive() is True, "关掉调度器后待办提醒必须继续跑"  # noqa: SLF001
    assert service._todo_source is None, "关掉后调度器不许再驱动待办"  # noqa: SLF001
    assert shell._pending_todo_source is reminder, "关掉不等于忘掉：重新打开要能再接管"  # noqa: SLF001
    service.stop()


def test_p2_turning_it_back_on_takes_the_tick_over_again(qt_app, tmp_path):
    """消融方向：再打开时回到单一内核（否则待办自己的表 + 调度器两套都在跑）。"""
    shell, reminder = _assembled(tmp_path)
    service = shell.scheduler_service
    shell.config.set("scheduler_enabled", False)
    service.on_enabled_changed(False)
    assert reminder._timer.isActive() is True  # noqa: SLF001

    shell.config.set("scheduler_enabled", True)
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


# ------------------------------------------------- P2-A：tick 归属状态机 + 接管后的唤醒
#
# 缺陷现场（「重新接管待办后没有有效唤醒」）：`service.on_enabled_changed(True)` 的顺序是
# 「先 replan/rearm，再通知装配层接管」。那一刻数据源还摘着、调度器也可能一条任务都没有
# ⇒ `rearm()` 没有候选 ⇒ `timer.stop()`。随后 `on_scheduler_toggled(True)` 才把源挂回来、
# 把待办自己的 30s 表停掉——于是**没有任何人在跑表**，待办到点不再提醒。
# 另一半同源：「默认关启动」的用户 `_pending_todo_source` 从未被赋值（待办的 `start()`
# 只在 `_scheduler_wanted()` 为真时才接管），面板里打开调度器时无源可接管，待办自己的表
# 还照跑——两个对象对「tick 归谁」各有一套判断。
#
# 下面用**真装配族 + 真待办服务 + 真调度器服务**覆盖四种状态（启动即开 / 启动关 /
# 开→关 / 关→开）。只替换墙钟：`armed_delay_ms()` 断言"排到了哪一刻"，真事件循环里等
# 它自己响一次，证明"到点能触发"且只发一次。

class _TickConfig:
    """主机配置替身（读写口与真 `Config` 同形；总开关与待办偏好都在这里）。"""

    def __init__(self, config_dir, *, scheduler_enabled: bool) -> None:
        self.dir = str(config_dir)
        self.instance_id = ""
        self.path = str(config_dir / "config.json")
        self.data = {
            "scheduler_enabled": bool(scheduler_enabled),
            "todo_reminder_enabled": True,
            "todo_reminder_lead_minutes": 0,
            "todo_reminder_speak": False,
            "system_notifications_enabled": True,
            "chat_agent_write_enabled": False,
        }

    def get(self, key, default=None):
        return self.data.get(key, default)

    def set(self, key, value):
        self.data[key] = value

    def chat_settings(self):
        return None


class _TickHost(TodoAssembly, SchedulerAssembly):
    """真装配族（`TodoAssembly` + `SchedulerAssembly`）+ 真服务，**只**换墙钟。

    谁在跑表只有 `todo_tick_owner` 一个结论：输入是两个事实（总开关要不要调度器、
    调度器真的起来了没有），不是两个可以互相猜的布尔。
    """

    def __init__(self, config, *, clock) -> None:
        self.config = config
        self.win = _FakeWin()
        self.modern_settings_dialog = None
        self.chat_settings_dialog = None
        self.notifies: list[tuple] = []
        self.todo_service = None
        self.todo_panel = None
        self.scheduler_service = None
        self.scheduler_panel = None
        self._clock = clock

    # ---- 待办服务的宿主面（与 `_FakeApp` 同一个最小面） -------------------

    def system_notify(self, title, message, *, on_click=None, duration_ms=5000):
        self.notifies.append((title, message, on_click))

    def ensure_audio_channel(self):
        return None

    # ---- 调度器的唯一构造点（`runtime.build_service` 的同一张接线，只换时钟） ----

    def _ensure_scheduler_service(self):
        if self.scheduler_service is None:
            self.scheduler_service = service_module.SchedulerService(
                config_dir=self.config.dir,
                instance_id="",
                store_override=store.SchedulerStore(self.config.dir),
                delivery=FakeDelivery(),
                presence_provider=lambda: engine.presence_snapshot(),
                enabled_provider=lambda: bool(self.config.get("scheduler_enabled", False)),
                coordinator_provider=lambda: None,
                tool_runner=None,
                clock=self._clock,
                confirmed_by=None,
                spawn=lambda name, target: target(),
                on_toggle=self.on_scheduler_toggled,
            )
        return self.scheduler_service

    def shutdown(self) -> None:
        service = self.scheduler_service
        if service is not None:
            try:
                service.stop()
            except Exception:  # noqa: BLE001 - 收尾失败不许连累后续用例
                pass
        todo = self.todo_service
        if todo is not None:
            try:
                todo.stop()
            except Exception:  # noqa: BLE001
                pass


def _assemble(tmp_path, clock, *, scheduler_enabled: bool = True):
    """按 `AppShell` 的启动顺序装配并同步（真装配族 + 真服务，时钟由调用方给）。"""
    host = _TickHost(_TickConfig(tmp_path, scheduler_enabled=scheduler_enabled), clock=clock)
    host.assemble_todo()
    host.assemble_scheduler()
    host._sync_todo_service()  # noqa: SLF001 - 启动顺序见 app.py（todo → scheduler）
    host._sync_scheduler_service()  # noqa: SLF001
    _LIVE_HOSTS.append(host)
    return host


def _boot(tmp_path, *, scheduler_enabled: bool, items=None):
    """按 `AppShell` 的启动顺序装配；返回"到点前 1 秒"的可注入时钟与那一刻。

    待办时间就是本地墙钟的 `HH:MM`（本函数从同一份墙钟推出 `due`），所以断言与时区
    无关；时钟只比 `due` 早 1 秒，接管后 `armed_delay_ms()` 应是 ≈1000ms（不用等 30s）。

    `items` 给空清单 = 空态接管（一条候选都没有的现场，见 P2-C）。
    """
    local_now = datetime.now().astimezone()
    due = (local_now + timedelta(minutes=10)).replace(second=0, microsecond=0)
    clock = MutableClock(due - timedelta(seconds=1))
    TodoStore(todo_items_path(tmp_path)).save(
        [new_todo_item("站会", "daily", due.strftime("%H:%M"))]
        if items is None
        else list(items)
    )
    return _assemble(tmp_path, clock, scheduler_enabled=scheduler_enabled), clock, due


def _pump_until(app, predicate, *, timeout: float = 5.0) -> bool:
    """真事件循环里等一个条件成立（不用固定 sleep 猜时序；预算给到 CI 慢机上）。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        app.processEvents(QEventLoop.ProcessEventsFlag.AllEvents, 20)
        if predicate():
            return True
        time.sleep(0.005)
    return bool(predicate())


def test_p2a_startup_enabled_arms_a_real_wakeup_for_the_next_todo(qt_app, tmp_path):
    """启动即开：接管后定时器必须真的排到下一次待办，并在那一刻响一次。"""
    host, clock, due = _boot(tmp_path, scheduler_enabled=True)
    service = host.scheduler_service
    assert host.todo_tick_owner == "scheduler"
    assert service._todo_source is not None  # noqa: SLF001
    assert host.todo_service._timer.isActive() is False  # noqa: SLF001

    assert service.timer.isActive() is True, "接管后排表必须真的起来（否则到点没人醒）"
    delay = service.armed_delay_ms()
    assert 900 <= delay <= 1100, f"排到的不是下一次待办（{delay}ms）"

    clock.moment = due + timedelta(seconds=2)
    assert _pump_until(qt_app, lambda: bool(host.win.bubbles)), "到点了却没有提醒"
    assert len(host.win.bubbles) == 1
    # 不会双发：再复算两次也不该冒出第二条（同一条 occurrence 只发一次）
    service.replan_now()
    service.replan_now()
    assert len(host.win.bubbles) == 1, "同一个 occurrence 不许再发一次"


def test_p2a_startup_disabled_keeps_own_tick_then_panel_enable_takes_over(qt_app, tmp_path):
    """启动关：待办自己跑；面板里打开总开关后必须接管+排表+到点响。"""
    host, clock, due = _boot(tmp_path, scheduler_enabled=False)
    assert host.scheduler_service is None
    assert host.todo_tick_owner == "todo"
    assert host.todo_service._timer.isActive() is True  # noqa: SLF001

    host.config.set("scheduler_enabled", True)  # 面板先落盘（同 _on_enabled_toggled）
    service = host._ensure_scheduler_service()  # noqa: SLF001 - 打开面板时懒建对象
    service.on_enabled_changed(True)  # 用户勾上「启用定时任务」

    assert host.todo_tick_owner == "scheduler"
    assert service._todo_source is not None  # noqa: SLF001
    assert host.todo_service._timer.isActive() is False  # noqa: SLF001
    assert service.timer.isActive() is True
    assert 900 <= service.armed_delay_ms() <= 1100

    clock.moment = due + timedelta(seconds=2)
    assert _pump_until(qt_app, lambda: bool(host.win.bubbles)), "接管后到点没有提醒"
    assert len(host.win.bubbles) == 1


def test_p2a_turning_it_off_stops_the_kernel_and_restores_the_own_tick(qt_app, tmp_path):
    """开→关：调度器停表并摘源，待办自己的 30s 表恢复。"""
    host, clock, due = _boot(tmp_path, scheduler_enabled=True)
    service = host.scheduler_service

    host.config.set("scheduler_enabled", False)
    service.on_enabled_changed(False)

    assert host.todo_tick_owner == "todo"
    assert service._todo_source is None  # noqa: SLF001
    assert service.timer.isActive() is False, "关掉后调度器不许还留着唤醒"
    assert host.todo_service._timer.isActive() is True, "关掉后待办必须自己继续跑"  # noqa: SLF001


def test_p2a_turning_it_back_on_takes_over_and_wakes_again(qt_app, tmp_path):
    """开→关→开：回到单一内核，并且重新排到下一次待办（不是"接管了但没表"）。"""
    host, clock, due = _boot(tmp_path, scheduler_enabled=True)
    service = host.scheduler_service

    host.config.set("scheduler_enabled", False)
    service.on_enabled_changed(False)
    host.config.set("scheduler_enabled", True)
    service.on_enabled_changed(True)

    assert host.todo_tick_owner == "scheduler"
    assert host.todo_service._timer.isActive() is False  # noqa: SLF001
    assert service._todo_source is not None  # noqa: SLF001
    assert service.timer.isActive() is True
    assert 900 <= service.armed_delay_ms() <= 1100

    clock.moment = due + timedelta(seconds=2)
    assert _pump_until(qt_app, lambda: bool(host.win.bubbles)), "重新接管后到点没有提醒"
    assert len(host.win.bubbles) == 1


def test_p2a_exactly_one_table_runs_in_every_state(qt_app, tmp_path):
    """四态总表：任意时刻恰好一套 tick——不会两套同时推进，也不会一套都没有。"""
    host, clock, due = _boot(tmp_path, scheduler_enabled=True)
    service = host.scheduler_service

    def active_tables() -> list[str]:
        tables = []
        if host.todo_service._timer.isActive():  # noqa: SLF001
            tables.append("todo")
        if service.timer.isActive():
            tables.append("scheduler")
        return tables

    assert active_tables() == ["scheduler"]  # 启动即开
    host.config.set("scheduler_enabled", False)
    service.on_enabled_changed(False)  # 开→关
    assert active_tables() == ["todo"]
    host.config.set("scheduler_enabled", True)
    service.on_enabled_changed(True)  # 关→开
    assert active_tables() == ["scheduler"]

    # 起点是"启动关"时也一样：装配完就只有待办自己那张表
    other, _clock, _due = _boot(tmp_path / "startup-off", scheduler_enabled=False)
    assert other.todo_service._timer.isActive() is True  # noqa: SLF001
    assert other.scheduler_service is None



def test_p2a_a_daily_todo_already_past_today_still_keeps_a_wakeup(qt_app, tmp_path):
    """今天那一档已经过了：表也必须留在明天的到点上（表一停，明天也不会响）。"""
    local = datetime.now().astimezone()
    noon = local.replace(hour=12, minute=0, second=0, microsecond=0)  # 本地今天 12:00
    TodoStore(todo_items_path(tmp_path)).save([new_todo_item("站会", "daily", "08:00")])
    host = _assemble(tmp_path, MutableClock(noon))
    service = host.scheduler_service
    assert host.todo_tick_owner == "scheduler"
    assert service.timer.isActive() is True, "今天这一档已过就停表的话，明天那一档永远不响"
    assert service.armed_delay_ms() == model.MAX_REARM_MS, (
        "明天那一档离得远，按重排上限一拍（不是 0 = 表停着）"
    )


def test_p2a_next_fire_looks_past_todays_occurrence(qt_app, tmp_path):
    """`next_fire` 的判据本身：daily 看两天、once 只看自己那天（都是纯函数）。"""
    reminder = _reminder(tmp_path)
    TodoStore(todo_items_path(tmp_path)).save([new_todo_item("站会", "daily", "08:00")])
    reminder.apply_config()
    source = TodoSource(reminder, scheduler=None, owns=True)

    moment = datetime(2026, 9, 4, 12, 0)  # 今天 08:00 已经过了
    nxt = source.next_fire(moment)
    assert nxt is not None and nxt.replace(tzinfo=None) == datetime(2026, 9, 5, 8, 0)

    # 提前档 5 分钟：今天 11:57 的提前档已过，下一次是明天 07:55（早于 08:00）
    reminder._prefs["lead_minutes"] = 5  # noqa: SLF001 - 纯函数入参，等价于 apply_config 的钳制结果
    nxt = source.next_fire(datetime(2026, 9, 4, 11, 57, 30))
    assert nxt is not None and nxt.replace(tzinfo=None) == datetime(2026, 9, 5, 7, 55)

    # once 条目过了自己那天就没有下一次（不许拿"明天"顶替）
    once = new_todo_item("交报告", "once", "08:00", "2026-09-04")
    TodoStore(todo_items_path(tmp_path)).save([once])
    reminder.apply_config()
    assert source.next_fire(datetime(2026, 9, 4, 12, 0)) is None


# ------------------------------------------------ P2-B：关掉「待办提醒」之后旧源必须退役
#
# 缺陷现场：`_sync_todo_service()` 关掉待办提醒时只 `todo_service.stop()` + 置空，**不告诉
# 调度器**。已接管的 `TodoSource` 仍攥着那个对象，而它的 `_prefs` 是关之前的快照
# （`enabled=True`）⇒ 调度器每一拍照旧按旧快照催条目、发提醒：用户关掉了待办提醒，
# 提醒却还在响。面板开着时更隐蔽——对象被保留下来（`todo_service` 仍是它），
# 「登记的还是同一个对象」也判不出它已经不该跑了。
#
# 所以退役必须由**待办族自己声明**（与 `attach_todo_tick_source` 对称）：它知道
# 「我这一族被关了」；调度器只把登记清掉、让状态机重新落地（`absent`：摘源、不起任何表）。

def test_p2b_turning_todo_reminders_off_retires_the_scheduler_source(qt_app, tmp_path):
    """关掉待办提醒 → 调度器摘源、归零，旧快照不许再发一条（真设置保存链）。"""
    host, clock, due = _boot(tmp_path, scheduler_enabled=True)
    service = host.scheduler_service
    stale = host.todo_service
    assert host.todo_tick_owner == "scheduler"
    assert service._todo_source is not None  # noqa: SLF001
    assert 900 <= service.armed_delay_ms() <= 1100

    host.config.set("todo_reminder_enabled", False)  # 设置页先落盘
    host._sync_todo_service()  # noqa: SLF001 - 真保存链里紧跟落盘的那一行

    assert host.todo_tick_owner == "absent", "没有待办服务在跑，归属只能是 absent"
    assert service._todo_source is None, "调度器不许再攥着已退役的源"  # noqa: SLF001
    assert service.timer.isActive() is False, "没有任务、没有源 → 零唤醒"
    assert host.todo_service is None, "待办提醒关掉后服务对象要释放"
    assert stale._timer.isActive() is False  # noqa: SLF001

    clock.moment = due + timedelta(seconds=2)  # 那一档到点了
    service.replan_now()  # 若旧源还在，这两拍就会把它发出来
    service.replan_now()
    assert host.win.bubbles == [], "关掉待办提醒后仍然收到提醒（旧快照还在发）"
    assert host.notifies == []
    # 迟到的一拍：`stop()` 不会撤回已经排进事件循环的 timeout，那一拍仍会摸到这个
    # 对象。退役不能只摘调度器的源——对象自己的偏好快照也必须是"关着"的。
    assert stale._prefs["enabled"] is False, "退役后服务自己的偏好快照也要关掉"  # noqa: SLF001
    stale._on_tick(due + timedelta(seconds=2))  # noqa: SLF001 - 迟到的那一拍
    assert host.win.bubbles == [], "退役之后迟到的 tick 也不许发提醒"
    assert stale.items()[0]["fired_due_slot"] is None, "关掉期间不许推进条目（戳没落）"

    # 调度器自己的同步路径也不许把旧源捡回来（配置里调度器仍开着）
    host._sync_scheduler_service()  # noqa: SLF001
    assert service._todo_source is None  # noqa: SLF001
    assert host.todo_tick_owner == "absent"


def test_p2b_turning_them_back_on_rebuilds_the_source_and_resumes(qt_app, tmp_path):
    """重新打开待办提醒 → 新服务对象、重新接管、窗内那一档补上且只发一次。"""
    host, clock, due = _boot(tmp_path, scheduler_enabled=True)
    service = host.scheduler_service
    stale = host.todo_service

    host.config.set("todo_reminder_enabled", False)
    host._sync_todo_service()  # noqa: SLF001
    clock.moment = due + timedelta(seconds=2)
    service.replan_now()
    assert host.win.bubbles == []

    host.config.set("todo_reminder_enabled", True)  # 设置页先落盘
    host._sync_todo_service()  # noqa: SLF001
    host._sync_scheduler_service()  # noqa: SLF001 - 真保存链就是这两行

    fresh = host.todo_service
    assert fresh is not None and fresh is not stale, "重新开启要重建服务对象"
    assert host.todo_tick_owner == "scheduler", "重新开启后必须回到单一内核"
    assert service._todo_source is not None  # noqa: SLF001
    assert fresh._timer.isActive() is False  # noqa: SLF001 - 接管后待办不再自己跑表
    assert service.timer.isActive() is True

    # 关掉期间到点的那一档在重新开启时补上（与旧 30s 表 `start()` 的补发同口径），
    # 且同一条 occurrence 只发一次。
    assert len(host.win.bubbles) == 1
    service.replan_now()
    service.replan_now()
    assert len(host.win.bubbles) == 1, "同一条 occurrence 不许再发一次"


def test_p2b_the_panel_open_door_also_retires_the_source(qt_app, tmp_path):
    """面板开着时对象被保留（`todo_service` 仍是它）：也得摘源，否则旧快照继续发。"""
    host, clock, due = _boot(tmp_path, scheduler_enabled=True)
    service = host.scheduler_service
    host.todo_panel = object()  # 待办面板开着（对象因此不会被释放）

    host.config.set("todo_reminder_enabled", False)
    host._sync_todo_service()  # noqa: SLF001

    retained = host.todo_service
    assert retained is not None, "面板还攥着它：对象要保留"
    assert host.todo_tick_owner == "absent"
    assert service._todo_source is None, "对象留着也得摘源"  # noqa: SLF001
    assert retained._timer.isActive() is False  # noqa: SLF001

    clock.moment = due + timedelta(seconds=2)
    service.replan_now()
    assert host.win.bubbles == []
    assert retained._prefs["enabled"] is False, "对象留着也要把偏好快照关掉"  # noqa: SLF001
    retained._on_tick(due + timedelta(seconds=2))  # noqa: SLF001 - 迟到的那一拍
    assert host.win.bubbles == [], "退役之后迟到的 tick 也不许发提醒"
    assert retained.items()[0]["fired_due_slot"] is None


# -------------------------------------- P2-C：改动待办条目必须唤醒当前 tick 宿主
#
# 缺陷现场（「空态接管之后新增的未来待办永远等不到唤醒」）：定时任务开着、没有任何
# schedule 任务、没有在途确认、待办为空（或没有未来候选）→ 接管**成功**，但
# `TodoSource.next_fire()` 返回 None ⇒ `rearm()` 零候选 ⇒ 调度器 `timer.stop()`；装配层
# 认定接管成功，于是待办自己的 30s 表也被停掉。此时用户在待办面板里新建一条未来待办：
# `set_items()` 只落盘并更新 `_items`（面板只刷新列表），**没有任何人重排**——保存成功、
# 界面显示"下一条"，到点却什么都不响（静默漏提醒）。
#
# 修法方向：待办族只提供"我变了"的通知口（**不 import 调度器**），由调度侧适配器
# （`TodoSource`，装配层构造）接到当前 tick 宿主，让它重算下一次唤醒。


def _boot_empty(tmp_path, *, scheduler_enabled: bool = True):
    """空态接管：接管成功但一条候选都没有（零唤醒）。"""
    return _boot(tmp_path, scheduler_enabled=scheduler_enabled, items=[])


def _spy_rearm(service) -> list:
    """给 `rearm()` 套一层计数（真实方法照常执行，只多记一次调用）。"""
    calls: list = []
    original = service.rearm

    def _counted():
        calls.append(True)
        return original()

    service.rearm = _counted  # type: ignore[method-assign]
    return calls


def test_p2c_adding_a_future_todo_after_an_empty_takeover_wakes_the_scheduler(qt_app, tmp_path):
    """空态接管 → 新增一条未来待办（**不重建服务**）→ 表要立刻排上并准时响一次。"""
    host, clock, due = _boot_empty(tmp_path)
    service = host.scheduler_service
    reminder = host.todo_service
    assert host.todo_tick_owner == "scheduler"
    assert service._todo_source is not None  # noqa: SLF001
    assert reminder._timer.isActive() is False  # noqa: SLF001 - 接管后待办不再自己跑表
    assert service.timer.isActive() is False, "空态：零候选 → 零唤醒（这是现场，不是缺陷）"

    # 用户新建一条未来待办（真保存路径：面板 → `TodoReminderService.set_items`）
    item = new_todo_item("站会", "daily", due.strftime("%H:%M"))
    assert reminder.set_items([item]) is True

    assert service.timer.isActive() is True, "新增待办之后必须有人真的会醒来"
    delay = service.armed_delay_ms()
    assert 900 <= delay <= 1100, f"排到的不是这条新待办的到点（{delay}ms）"
    assert reminder._timer.isActive() is False, "唤醒归调度器，待办自己的表仍然停着"  # noqa: SLF001

    clock.moment = due + timedelta(seconds=2)
    assert _pump_until(qt_app, lambda: bool(host.win.bubbles)), "新增的待办到点了却没有提醒"
    assert len(host.win.bubbles) == 1
    service.replan_now()
    service.replan_now()
    assert len(host.win.bubbles) == 1, "同一个 occurrence 不许再发一次"


def test_p2c_add_edit_disable_delete_and_clear_each_rearm_once(qt_app, tmp_path):
    """新增/编辑/停用/启用/删除/清空：每一种**各**重排一次，且排到的时刻正确。

    计数用一层薄 spy（真实 `rearm()` 照常执行）：要断言的正是"一次"，只看到排到哪一刻
    断不出"重排了两次"。
    """
    local = datetime.now().astimezone()
    soon = (local + timedelta(minutes=1)).replace(second=0, microsecond=0)
    far = soon + timedelta(minutes=30)
    TodoStore(todo_items_path(tmp_path)).save([])
    host = _assemble(tmp_path, MutableClock(soon - timedelta(seconds=5)))
    reminder, service = host.todo_service, host.scheduler_service
    assert host.todo_tick_owner == "scheduler"
    assert service.timer.isActive() is False
    rearms = _spy_rearm(service)

    first = new_todo_item("站会", "daily", soon.strftime("%H:%M"))
    reminder.set_items([first])  # 新增
    assert len(rearms) == 1
    assert 4500 <= service.armed_delay_ms() <= 5500

    second = new_todo_item("午饭", "daily", far.strftime("%H:%M"))
    reminder.set_items([first, second])  # 再加一条（更晚的）
    assert len(rearms) == 2
    assert 4500 <= service.armed_delay_ms() <= 5500, "更晚的条目不许把唤醒推后"

    reminder.set_items([dict(first, enabled=False), second])  # 停用最近的那条
    assert len(rearms) == 3
    assert service.armed_delay_ms() == model.MAX_REARM_MS, "只剩远处那条：按上限睡，不是停表"

    reminder.set_items([first, second])  # 重新启用
    assert len(rearms) == 4
    assert 4500 <= service.armed_delay_ms() <= 5500

    moved = dict(first, time=far.strftime("%H:%M"))
    reminder.set_items([moved, second])  # 编辑时间（推到远处）
    assert len(rearms) == 5
    assert service.armed_delay_ms() == model.MAX_REARM_MS

    reminder.set_items([moved])  # 删除一条
    assert len(rearms) == 6
    assert service.armed_delay_ms() == model.MAX_REARM_MS

    reminder.set_items([])  # 清空
    assert len(rearms) == 7
    assert service.timer.isActive() is False, "清空之后零候选 → 零唤醒"
    assert service.armed_delay_ms() == 0

    assert host.win.bubbles == [], "一路都没有到点，不该有提醒"
    assert reminder._timer.isActive() is False, "全程待办自己的表都停着"  # noqa: SLF001


def test_p2c_the_internal_stamp_write_does_not_trigger_another_rearm(qt_app, tmp_path):
    """`TodoSource.tick` 盖戳时的 `set_items` 不是**用户可见变化**：不许再触发重排。

    不做这个区分就是自我递归：`set_items` → 通知 → replan → tick → `set_items` → …
    """
    host, clock, due = _boot(tmp_path, scheduler_enabled=True)
    service = host.scheduler_service
    rearms = _spy_rearm(service)

    clock.moment = due + timedelta(seconds=2)
    service.replan_now()

    assert len(host.win.bubbles) == 1
    assert host.todo_service.items()[0]["fired_due_slot"] is not None, "盖戳要照常写回"
    assert rearms == [], "盖戳写回触发了重排（tick 里自我递归）"


def test_p2c_after_handing_the_tick_back_item_changes_do_not_wake_the_scheduler(qt_app, tmp_path):
    """消融方向：交还之后改条目**不许**把调度器叫醒（那是两套 tick 的前奏）。"""
    host, clock, due = _boot(tmp_path, scheduler_enabled=True)
    service = host.scheduler_service
    reminder = host.todo_service

    host.config.set("scheduler_enabled", False)
    service.on_enabled_changed(False)  # 同面板顺序：先落盘、再动内核
    assert host.todo_tick_owner == "todo"
    assert reminder._timer.isActive() is True  # noqa: SLF001

    rearms = _spy_rearm(service)
    later = (due + timedelta(minutes=5)).strftime("%H:%M")
    assert reminder.set_items([new_todo_item("站会", "daily", later)]) is True

    assert rearms == [], "交还之后调度器不许再被条目变更叫醒"
    assert service.timer.isActive() is False, "调度器自己的表保持停着"
    assert reminder._timer.isActive() is True, "跑表的是待办自己"  # noqa: SLF001


def test_p2c_a_todo_added_inside_the_grace_window_is_delivered_at_once(qt_app, tmp_path):
    """宽限窗内新增（或改到刚过一点）的待办要**当场交付**，不许等到明天。

    `next_fire()` 只返回严格晚于 now 的时刻（把"已经到点"塞回候选会被 `MIN_ARM_MS`
    钳成忙等），所以只重排不补一拍，这一次 occurrence 就永远发不出去。
    """
    local = datetime.now().astimezone()
    due = (local + timedelta(minutes=5)).replace(second=0, microsecond=0)
    clock = MutableClock(due + timedelta(minutes=2))  # 正点档过了 2 分钟，仍在 10 分钟宽限内
    TodoStore(todo_items_path(tmp_path)).save([])
    host = _assemble(tmp_path, clock)
    reminder, service = host.todo_service, host.scheduler_service
    assert service.timer.isActive() is False

    assert reminder.set_items([new_todo_item("站会", "daily", due.strftime("%H:%M"))]) is True

    assert len(host.win.bubbles) == 1, "窗内那一档要当场交付"
    assert reminder.items()[0]["fired_due_slot"] is not None, "交付过就要盖戳"
    assert service.timer.isActive() is True
    assert service.armed_delay_ms() == model.MAX_REARM_MS, "下一次是明天的正点档"

    service.replan_now()
    service.replan_now()
    assert len(host.win.bubbles) == 1, "同一个 occurrence 不许再发一次"


# ------------------------------- P2-D：挂起期间的条目变更只能"重排"，不能当场交付
#
# 缺陷现场（第四轮）：`on_todo_source_changed()` 只看 `_started` / `_todo_source`，于是
# **锁屏/挂起期间**改一条已经进窗的待办，它会当场补一拍并把戳盖掉——绕过了"挂起 = 不派发、
# 恢复后按 catchup 补"的既有不变量（`on_presence_change(True)` 明明撤了在途确认、停了表）。
# 用户侧的形态：锁屏时点不到面板，但设置页/外部写入同样会走到这里；戳一盖，恢复后也没有
# 那一条了。

def test_p2d_a_change_while_suspended_waits_for_resume(qt_app, tmp_path):
    """挂起期间新增一条**已经在窗内**的待办：不许交付、不许盖戳，恢复后补发一次。"""
    local = datetime.now().astimezone()
    due = (local + timedelta(minutes=5)).replace(second=0, microsecond=0)
    clock = MutableClock(due + timedelta(minutes=2))  # 正点档过了 2 分钟，仍在 10 分钟宽限内
    TodoStore(todo_items_path(tmp_path)).save([])
    host = _assemble(tmp_path, clock)
    service, reminder = host.scheduler_service, host.todo_service

    service.on_presence_change(True, "lock")  # 锁屏/挂起
    assert service.timer.isActive() is False

    assert reminder.set_items([new_todo_item("站会", "daily", due.strftime("%H:%M"))]) is True

    assert host.win.bubbles == [], "挂起期间不许当场交付（挂起 = 不派发）"
    assert reminder.items()[0]["fired_due_slot"] is None, "挂起期间不许盖戳（盖了恢复后就没这一条了）"
    assert service.timer.isActive() is False, "挂起期间不排表（恢复时走既有的 catchup）"

    service.on_presence_change(False, "resume")  # 恢复

    assert len(host.win.bubbles) == 1, "恢复后要按 catchup 补发这一次"
    assert reminder.items()[0]["fired_due_slot"] is not None
    assert service.timer.isActive() is True
    service.replan_now()
    service.replan_now()
    assert len(host.win.bubbles) == 1, "补发只有一次（不许双发）"


def test_p2d_a_future_todo_added_while_suspended_keeps_its_wakeup(qt_app, tmp_path):
    """挂起期间新增一条**未来**待办：当时零交付，恢复后照旧排到那一刻并只响一次。"""
    host, clock, due = _boot_empty(tmp_path)  # 时钟停在 due 前 1 秒
    service, reminder = host.scheduler_service, host.todo_service
    service.on_presence_change(True, "lock")

    assert reminder.set_items([new_todo_item("站会", "daily", due.strftime("%H:%M"))]) is True
    assert host.win.bubbles == []
    assert service.timer.isActive() is False, "挂起期间不排表"

    service.on_presence_change(False, "resume")
    assert host.win.bubbles == [], "还没到点，恢复时不该提前发"
    assert service.timer.isActive() is True
    delay = service.armed_delay_ms()
    assert 900 <= delay <= 1100, f"恢复后没排到这条待办的到点（{delay}ms）"

    clock.moment = due + timedelta(seconds=2)
    assert _pump_until(qt_app, lambda: bool(host.win.bubbles)), "恢复后到点仍然没有提醒"
    assert len(host.win.bubbles) == 1
    service.replan_now()
    service.replan_now()
    assert len(host.win.bubbles) == 1, "同一个 occurrence 不许再发一次"
