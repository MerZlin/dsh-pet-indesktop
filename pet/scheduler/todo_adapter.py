# -*- coding: utf-8 -*-
"""待办提醒 → 调度器数据源（SPEC v3 §2.10：单一内核 + 适配器 + 回退开关）。

**为什么不并存两套 tick**：两个定时器 = 两套"错过补偿"语义 + 两份盖戳状态，
`todo_reminder._fire_datetimes` 的注释已经记录过一次真实代价（跨午夜的提前档判定
不一致 → 用户等到午夜后才收到贴着正点的提醒）。这里让调度器成为**唯一 tick**，
待办条目作为**数据源**被映射成临时任务：

- 时间语义**不重写**：仍然调 `pet.todo.reminder.advance_todo_state`（纯函数、逐位不变），
  所以「提前档/正点档/宽限窗/出窗静默盖戳/once 归档」的行为与今天完全一致，
  `tests/test_todo_reminder.py` 的断言一行都不用改。
- **盖戳迁移是单向的**：启动时把 `todo_items.json` 里旧的 `fired_*_slot` 折成调度器的
  occurrence key 预置为"已触发"，由调度器接管；旧字段**保留不删**（回退时需要）。
- **回退开关**是内部常量 + 环境变量（`DSH_SCHEDULER_OWNS_TODO_TICK`，不作为配置项暴露）。
  解析失败或迁移冲突 → 自动回退到旧 30s 表，并留一行 `log.warning` + 面板可见提示。

本模块零 Qt。
"""

from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timedelta
from hashlib import sha256
from pathlib import Path

from ..todo import reminder as todo_reminder

__all__ = [
    "ENV_OWN_TICK",
    "OWN_TODO_TICK_DEFAULT",
    "TODO_PSEUDO_TASK",
    "TodoSource",
    "legacy_slot_keys",
    "owns_todo_tick",
    "todo_occurrence_key",
]

log = logging.getLogger(__name__)

#: 内部常量（D1 回退点）：调度器是否接管待办的 tick。**不作为配置项暴露**——
#: 它是实现期回退开关，不是用户设置。测试用环境变量覆盖。
OWN_TODO_TICK_DEFAULT = True
ENV_OWN_TICK = "DSH_SCHEDULER_OWNS_TODO_TICK"
#: 待办盖戳在调度器 state 里的伪任务 id（不与真实 task_id 冲突：uuid4().hex 不会是这个名字）。
TODO_PSEUDO_TASK = "__todo__"


def owns_todo_tick(environ=None) -> bool:
    env = os.environ if environ is None else environ
    raw = str(env.get(ENV_OWN_TICK, "") or "").strip().lower()
    if not raw:
        return OWN_TODO_TICK_DEFAULT
    return raw in ("1", "true", "yes", "on")


def todo_occurrence_key(item_id: str, slot: str) -> str:
    """待办 occurrence 的 key：`"todo:" + sha256(item_id|slot)[:16]`（§2.10.2）。"""
    body = f"{str(item_id)}|{str(slot)}"
    return "todo:" + sha256(body.encode("utf-8")).hexdigest()[:16]


def legacy_slot_keys(item: dict, *, lead_minutes: int, now: datetime,
                     grace_minutes: int = todo_reminder.DEFAULT_GRACE_MINUTES) -> list[str]:
    """把一条待办条目的旧槽位字符串折成调度器 key（迁移期一次性解析）。

    旧槽位形态见 `advance_todo_state`：`"{date}T{HH:MM}#{phase}"`。这里**不判触发**，
    只把"已经盖过戳的槽位"翻成 key——是否已触发由旧字段本身决定（它只在触发时写）。
    """
    item_id = str(item.get("id") or "")
    out: list[str] = []
    for field in ("fired_lead_slot", "fired_due_slot"):
        slot = item.get(field)
        if isinstance(slot, str) and slot:
            out.append(todo_occurrence_key(item_id, slot))
    return out


def _payload_slots(raw_items) -> list[str]:
    """从原始 JSON 里取**所有**槽位字符串（冲突检测用；不经过清洗）。"""
    slots: list[str] = []
    for raw in raw_items if isinstance(raw_items, list) else ():
        if not isinstance(raw, dict):
            continue
        for field in ("fired_lead_slot", "fired_due_slot"):
            value = raw.get(field)
            if isinstance(value, str) and value:
                slots.append(value)
    return slots


class TodoSource:
    """`TodoReminderService` 的调度侧适配器（每个进程一个）。"""

    def __init__(self, reminder_service, *, scheduler=None, owns=None, items_path=None) -> None:
        self._reminder = reminder_service
        self._scheduler = scheduler
        self._owns = owns_todo_tick() if owns is None else bool(owns)
        self._fallback_reason = ""
        self._items_path = Path(items_path) if items_path is not None else None
        if not self._owns:
            self._fallback_reason = "disabled_by_switch"

    # ---- 观测 ------------------------------------------------------------

    @property
    def active(self) -> bool:
        return self._owns

    @property
    def fallback_reason(self) -> str:
        return self._fallback_reason

    def items_path(self) -> Path | None:
        if self._items_path is not None:
            return self._items_path
        store = getattr(self._reminder, "_store", None)
        return getattr(store, "path", None)

    # ---- 回退 ------------------------------------------------------------

    def fall_back(self, reason: str) -> None:
        """停掉接管：调度器不再驱动待办 tick，旧 30s 表重新接手。"""
        if not self._owns:
            return
        self._owns = False
        self._fallback_reason = str(reason)
        log.warning("待办提醒回退为独立 30s tick（原因：%s）", reason)

    def precheck(self) -> bool:
        """启动期体检：解析失败 / 迁移冲突 → 回退。返回是否继续接管。"""
        if not self._owns:
            return False
        path = self.items_path()
        if path is not None:
            try:
                raw = json.loads(Path(path).read_text(encoding="utf-8"))
            except FileNotFoundError:
                return True  # 还没有条目文件：正常空态
            except (OSError, ValueError):
                self.fall_back("todo_items_unreadable")
                return False
            items = raw.get("items") if isinstance(raw, dict) else None
            slots = _payload_slots(items)
            if len(slots) != len(set(slots)):
                # 同一槽位出现两次（同一 item_id+slot 两个不同 key 的可观测形态）→ 回退。
                self.fall_back("migration_key_conflict")
                return False
        return True

    # ---- 迁移 ------------------------------------------------------------

    def migrate(self, *, now: datetime | None = None) -> int:
        """把旧槽位预置成"已触发"，返回迁移条数（单向：旧字段不删）。"""
        if not self._owns or self._scheduler is None:
            return 0
        prefs = getattr(self._reminder, "_prefs", {}) or {}
        lead = int(prefs.get("lead_minutes", 0) or 0)
        moment = now or datetime.now()
        keys: list[str] = []
        for item in self._reminder.items():
            keys.extend(legacy_slot_keys(item, lead_minutes=lead, now=moment))
        if not keys:
            return 0
        self._scheduler.todo_seed(keys)
        log.info("待办盖戳已迁移到调度器：%d 条", len(keys))
        return len(keys)

    # ---- tick ------------------------------------------------------------

    def tick(self, now) -> list[dict]:
        """调度器每 tick 调一次：推进待办并交付提醒（复用既有呈现链）。

        `now` 是 aware datetime；`advance_todo_state` 要的是本地 naive 时间——两者在此
        转换一次，绝不在别处各转一次（两份时区换算就是两份语义）。
        """
        if not self._owns:
            return []
        moment = now
        if isinstance(moment, datetime) and moment.tzinfo is not None:
            moment = moment.astimezone().replace(tzinfo=None)
        items = self._reminder.items()
        prefs = getattr(self._reminder, "_prefs", {}) or {}
        if not bool(prefs.get("enabled", True)):
            return []
        lead = int(prefs.get("lead_minutes", 0) or 0)
        slots = self._pending_slots(items, lead, moment)
        fires, new_items = todo_reminder.advance_todo_state(items, prefs, moment)
        if new_items != items:
            if not self._reminder.set_items(new_items):
                log.warning("待办条目落盘失败（提醒已发，盖戳下次重来）")
        delivered: list[dict] = []
        for fire in fires:
            slot = slots.get((fire.get("id"), fire.get("phase")))
            if not slot:
                continue
            key = todo_occurrence_key(fire.get("id"), slot)
            if self._scheduler is not None:
                if self._scheduler.todo_seen(key):
                    continue  # 迁移/上一拍已经投递过：绝不重复投递
                self._scheduler.todo_stamp(key)
            self._reminder._notify_fire(fire)
            delivered.append(fire)
        return delivered

    def _pending_slots(self, items, lead_minutes: int, now: datetime) -> dict:
        """本次 tick 里每档触发对应的旧槽位字符串（与 `advance_todo_state` 同一算法）。"""
        grace = timedelta(minutes=todo_reminder.DEFAULT_GRACE_MINUTES)
        out: dict = {}
        for item in items or ():
            if not isinstance(item, dict) or not item.get("enabled"):
                continue
            lead_dt, due_dt = todo_reminder._fire_datetimes(item, lead_minutes, now, grace)
            time_text = todo_reminder._normalize_hhmm(item.get("time")) or str(item.get("time") or "")
            for phase, fire_dt in (("lead", lead_dt), ("due", due_dt)):
                if fire_dt is None or now < fire_dt:
                    continue
                out[(item.get("id"), phase)] = f"{fire_dt.date().isoformat()}T{time_text}#{phase}"
        return out
