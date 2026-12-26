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
from datetime import date, datetime, timedelta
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


def _local_naive(moment) -> datetime:
    """aware → 本地 naive（`advance_todo_state` 要的就是这一种）。

    转换只在 `TodoSource` 里做一次：`tick()` 与 `next_fire()` 用同一份换算，两处
    各算一次时区就是两套语义。
    """
    if isinstance(moment, datetime) and moment.tzinfo is not None:
        return moment.astimezone().replace(tzinfo=None)
    return moment


def _upcoming_fires(item: dict, lead_minutes: int, now: datetime) -> list[datetime]:
    """一条待办接下来可能响的时刻（本地 naive，未过滤"已经过去"）。

    与 :func:`pet.todo.reminder.advance_todo_state` 的触发时刻同源（提前档 = 正点档 -
    `lead_minutes`；正点档 = 条目自己的 `HH:MM`），差别只在**看几天**：daily 是每天一次，
    所以要看今天与明天两档（今天那一档可能已经过去）；once 只有自己那天一次。
    """
    time_text = todo_reminder._normalize_hhmm(item.get("time"))
    if not time_text:
        return []
    hour, minute = (int(part) for part in time_text.split(":"))
    if str(item.get("kind") or "") == "daily":
        days = (now.date(), now.date() + timedelta(days=1))
    else:
        day_text = todo_reminder._normalize_iso_date(item.get("date"))
        if not day_text:
            return []
        days = (date.fromisoformat(day_text),)
    moments: list[datetime] = []
    for day in days:
        due = datetime(day.year, day.month, day.day, hour, minute)
        if lead_minutes > 0:
            moments.append(due - timedelta(minutes=lead_minutes))
        moments.append(due)
    return moments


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
        # 用户改了条目/启用状态 → 让当前 tick 宿主重算下一次唤醒（见 `_on_items_changed`）。
        # 接线在这里而不是待办族里：方向是「待办对外只报'我变了'」，谁在跑表是调度侧的事。
        # 不接管（回退开关关着）就不接线：那时表归待办自己，替它排表就是两套 tick。
        if self._owns:
            install = getattr(self._reminder, "set_change_notify", None)
            if callable(install):
                install(self._on_items_changed)

    # ---- 条目变更 → 重新唤醒 --------------------------------------------

    def _on_items_changed(self) -> None:
        """待办条目被用户改了：本服务的下一步唤醒可能已经变了，叫它重算。

        **为什么这条通知是必需的**：接管之后待办自己的 30s 表已经停了，本服务是待办
        唯一的 tick，而 `rearm()` 只按候选排表。空态接管（一条条目都没有 / 没有未来
        候选）成功时候选集为空 ⇒ `timer.stop()`；用户随后新增一条未来待办，没人通知
        就没人重排——保存成功、界面显示"下一条"，到点什么都不响（本批次修的缺陷）。

        自己盖戳写回条目时不会走到这里：`tick()` 的 `set_items(notify=False)`。
        回退/退役之后（`_owns` 为假）也不叫：那时表归待办自己，替它排表就是两套 tick。
        """
        if not self._owns:
            return
        notify = getattr(self._scheduler, "on_todo_source_changed", None)
        if not callable(notify):
            return
        notify()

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
        """停掉接管：调度器不再驱动待办 tick（**本方法不起任何表**）。

        表由装配层按归属决定：交还（`scheduler_disabled`）会 `start_own_tick()`；退役
        （`todo_source_absent`，用户关掉了待办提醒）则谁都不起——起表等于让一个关掉的
        提醒继续跑。所以这里只说"谁不再接管"，不说"回到 30s 表"（文案漂移，2026-10-24
        第三轮修正：旧文案在退役路径上描述了根本没发生的事）。
        """
        if not self._owns:
            return
        self._owns = False
        self._fallback_reason = str(reason)
        drop = getattr(self._reminder, "set_change_notify", None)
        if callable(drop):
            # 摘掉通知口：回退之后本适配器不再替待办排表，再来叫它就是替别人的表排表。
            drop(None)
        log.warning("待办提醒不再由调度器接管（回退原因：%s）；30s 表要不要起由装配层决定", reason)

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
        moment = _local_naive(now)
        items = self._reminder.items()
        prefs = getattr(self._reminder, "_prefs", {}) or {}
        if not bool(prefs.get("enabled", True)):
            return []
        lead = int(prefs.get("lead_minutes", 0) or 0)
        slots = self._pending_slots(items, lead, moment)
        fires, new_items = todo_reminder.advance_todo_state(items, prefs, moment)
        if new_items != items:
            # 盖戳写回**不是**用户可见变化：`notify=False` 才是对的。带通知写回会变成
            # 「通知 → 重排 → tick → 盖戳 → 通知」的自我递归。
            if not self._reminder.set_items(new_items, notify=False):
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

    # ---- 唤醒 ------------------------------------------------------------

    def next_fire(self, now):
        """下一次该醒的待办时刻（aware；与 :meth:`tick` 同一套算法），没有则 ``None``。

        **为什么必须有它**：接管之后本服务是待办唯一的 tick，而 `rearm()` 只按"候选
        时刻"排表。待办到点不算候选时，调度器自己没有任务就会把表停掉——接管成功、
        却永远没人推进待办，用户侧的形态是"设了提醒，到点什么都不响"。接管那一刻
        窗内还没交付的那一档由 `tick()` 当场交付（见 `attach_todo_source`），所以这里
        只返回**严格晚于** `now` 的时刻：把"已经到点"塞回来会得到 `now`，被
        `MIN_ARM_MS` 钳成 100ms 一拍的忙等（同 `_PENDING_REARM_S` 那条注释）。

        **daily 必须看两天**：`pet.todo.reminder._fire_datetimes` 只回答"现在该判哪一次
        occurrence"，所以"今天 08:00 那一档已经过了"的条目在那里拿不到未来时刻。只按它
        算的话，接管一个"只剩今天已过那一档"的待办会得到零候选 → 表停 → **明天也不会
        响**（本批次修的就是这一类"表停了"的失效模式）。
        """
        if not self._owns:
            return None
        moment = _local_naive(now)
        prefs = getattr(self._reminder, "_prefs", {}) or {}
        if not bool(prefs.get("enabled", True)):
            return None
        lead_minutes = int(prefs.get("lead_minutes", 0) or 0)
        best: datetime | None = None
        for item in self._reminder.items() or ():
            if not isinstance(item, dict) or not item.get("enabled"):
                continue
            for fire_dt in _upcoming_fires(item, lead_minutes, moment):
                if fire_dt <= moment:
                    continue
                if best is None or fire_dt < best:
                    best = fire_dt
        return None if best is None else best.astimezone()
