# -*- coding: utf-8 -*-
"""「按计划自动推进」：一条 `class: goal` 的**定时项**，不是第二套定时器。

## 这一块补的是什么

调度器早就认识第四种动作类 `goal`（`pet/scheduler/model.py` 的 `_validate_action`、
`policy` 的 A3/L1/`catchup=none`、`service._ensure_goal()`，见 `harness_action.py`），
生产投递口 `goal.submitWindow` 也接上了；缺的一直是**用户能按到的那一下**：产品里没有
任何界面会创建一个 `class: goal` 的定时任务，于是"每隔 N 分钟自动推进一次"只存在于
配置与模型侧的动作里。本模块给目标判据层（`goal_page.GoalPage`）提供判定层——那一层只把
开关动作转成一次判定调用（`enable_schedule` / `disable_schedule` / `rearm_schedule`）。

## 三条不许让的规矩

1. **一条真源**：这里不建 timer、不读时钟、不写盘。创建走
   `SchedulerService.create_task`（既有创建面：`model.build_task` 的校验、凭据闸、
   确定性确认卡、审计、`rearm()`），撤销走 `cancel_task`。两个调度器并存时，
   "到点该谁响"永远答不出来。
2. **默认关**：本模块只回答"现在有没有那一条"，不回答"要不要有"。没人点过 = `False`；
   读一次状态、画一次卡片都不会创建任何东西。
3. **错过的时间窗不补跑**（`policy.catchup_default(class=goal) == "none"`）：这是调度器
   已有的默认，本模块**不覆写** `catchup`——它只把这句话写进卡片文案。补跑三个窗口
   等于同一份工作被买三次，正是长任务最容易出事的形态。

## 归属

定时项的 `character` 是**身份**不是参数（`model.build_task` 的 `valid_character_id`、
`scheduler/tools.py` 的 `character_mismatch`）：这一页建的东西归属助手自己
（`namespace.ASSISTANT_NAMESPACE`）。所以撤销时也只认归属自己的那一条——别的角色恰好
指向同一个目标 id 的任务，不归这个开关管。

本模块零 Qt：判定要能在没有窗口的进程里直接跑真值表。
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass

from ..scheduler import model as scheduler_model
from ..scheduler import policy as scheduler_policy
from ..scheduler import timeline as scheduler_timeline
from .namespace import ASSISTANT_NAMESPACE

__all__ = [
    "DEFAULT_INTERVAL_MIN",
    "MAX_INTERVAL_MIN",
    "MIN_INTERVAL_MIN",
    "MISSED_WINDOW_TEXT",
    "GoalSchedule",
    "GoalScheduleState",
    "interval_minutes",
]

#: 间隔的上下界**不在这里定**：取调度器自己的常量（`MIN_PERIOD_S` / `MAX_PERIOD_S`），
#: 否则"页面允许 1 分钟、调度器拒收"这种漂移只会以 `period_too_short` 出现在用户脸上。
MIN_INTERVAL_MIN = scheduler_model.MIN_PERIOD_S // 60
MAX_INTERVAL_MIN = scheduler_model.MAX_PERIOD_S // 60

#: 默认间隔（用户没改就按这个建）。半小时：够长到不像轮询，够短到当天能看见进展。
DEFAULT_INTERVAL_MIN = 30

#: 卡片上必须出现的那句话。措辞刻意与调度器语义逐字对齐：`catchup=none` 表示错过的
#: 窗口不补跑，而"应用没在运行"是最常见的错过原因（关机/睡眠期间不会唤醒机器）。
MISSED_WINDOW_TEXT = "错过的时间窗不补跑：应用没在运行时不会触发，回来也不补。"

#: 建不出定时项时的一句话（拒绝码 → 人话）。码是调度器的封闭集合
#: （`model.REJECT_CODES`），这里只翻译这一页真能撞上的几个。
_REFUSALS = {
    scheduler_model.REJECT_DENIED_DISABLED: "定时任务总开关是关着的，先在定时任务面板打开。",
    scheduler_model.REJECT_SCHEMA_INVALID: "这条定时项没通过校验（间隔或目标编号不合规）。",
    scheduler_model.REJECT_PERIOD_TOO_SHORT: (
        f"间隔要写 {MIN_INTERVAL_MIN}～{MAX_INTERVAL_MIN} 分钟之间的整数。"
    ),
    scheduler_model.REJECT_LIMIT_EXCEEDED: "定时任务已经到上限了，先取消不用的任务。",
    scheduler_model.REJECT_NO_SURFACE: "现在没有能显示确认卡的窗口，所以没有创建。",
    scheduler_model.REJECT_DENIED_BY_USER: "你在确认卡上取消了，没有创建。",
    scheduler_model.REJECT_STORE_BLOCKED: "定时项没能写进磁盘，请检查磁盘空间/权限。",
}

_NO_SERVICE = "定时任务这一块这会儿没在应用里跑，开了也不会触发。"
_DISABLED = "定时任务总开关是关着的，开了也不会触发。"


def _peek_scheduler():
    """进程里那个调度器（**只读**，不装配）：没有就是没有，不顺手建一个。"""
    from ..scheduler import runtime as scheduler_runtime

    return scheduler_runtime.peek_service()


def interval_minutes(value, *, default: int = DEFAULT_INTERVAL_MIN) -> int:
    """把输入框里的一串字变成分钟数；认不出来或越界都返回 ``0``。

    只有 ``None``（调用方没给这个参数）取默认值：输入框被清空是"用户没说"，不是"用户
    同意默认"——静默补一个数字会让界面上的空格和实际建出来的间隔对不上。``0`` 是"这个
    值不能用"的唯一表示，调用方负责把它变成一句人话；夹到边界也不行，那等于假装接受了
    用户写下的数字。
    """
    if value is None:
        return int(default)
    try:
        minutes = int(str(value).strip())
    except (TypeError, ValueError):
        return 0
    return minutes if MIN_INTERVAL_MIN <= minutes <= MAX_INTERVAL_MIN else 0


def _service_enabled(service) -> bool:
    probe = getattr(service, "is_enabled", None)
    if probe is None:
        return True
    try:
        return bool(probe())
    except Exception:  # noqa: BLE001 - 读不到按"关"处理（保守方向）
        return False


@dataclass(frozen=True)
class GoalScheduleState:
    """一张目标卡上那个开关的现状。`reason` 非空 = 现在开不了/开着也不触发。"""

    enabled: bool
    interval_min: int
    task_id: str = ""
    reason: str = ""

    def caption(self) -> str:
        """卡片上的一句话：状态 + 那句"错过的时间窗不补跑"。"""
        if self.enabled:
            head = f"已开启：每 {self.interval_min} 分钟自动推进一次。"
        else:
            head = "未开启：点了才会按计划自动推进。"
        if self.reason:
            head = f"{head}{self.reason}"
        return f"{head}{MISSED_WINDOW_TEXT}"


class GoalSchedule:
    """读/建/撤一条与某个后台目标绑定的定时项。

    `service_provider` 返回 `SchedulerService`（或一个同形状的替身），每次调用都重新取：
    调度器是懒建的，把它的引用存下来的那一版会在"页面先画、服务后建"时永远看到 `None`。
    """

    def __init__(self, *, service_provider=None, character: str = ASSISTANT_NAMESPACE,
                 default_interval_min: int = DEFAULT_INTERVAL_MIN) -> None:
        self._service_provider = service_provider or _peek_scheduler
        self._character = str(character or "")
        self._default_interval = int(default_interval_min)

    # ------------------------------------------------------------------ 读
    def service(self):
        try:
            return self._service_provider()
        except Exception:  # noqa: BLE001 - 取不到服务 = 这条能力不在，不是页面崩
            return None

    def _mine(self, service, goal_id: str) -> list[dict]:
        """归属自己、指向这个目标、还没被取消的定时项。"""
        wanted = str(goal_id or "")
        found = []
        for task in service.tasks():
            if str(task.get("state") or "") == scheduler_model.STATE_CANCELLED:
                continue
            if str(task.get("character") or "") != self._character:
                continue
            action = task.get("action") or {}
            if not isinstance(action, dict):
                continue
            if str(action.get("class") or "") != scheduler_policy.ACTION_GOAL:
                continue
            if str(action.get("goal_id") or "") != wanted:
                continue
            found.append(task)
        return found

    def state(self, goal_id: str) -> GoalScheduleState:
        service = self.service()
        if service is None:
            return GoalScheduleState(False, self._default_interval, reason=_NO_SERVICE)
        mine = self._mine(service, goal_id)
        if not mine:
            live = "" if _service_enabled(service) else _DISABLED
            return GoalScheduleState(False, self._default_interval, reason=live)
        task = mine[0]
        schedule = task.get("schedule") or {}
        try:
            period_s = int(schedule.get("period_s") or 0)
        except (TypeError, ValueError):
            period_s = 0
        minutes = period_s // 60 if period_s > 0 else self._default_interval
        reason = "" if _service_enabled(service) else _DISABLED
        return GoalScheduleState(
            True, minutes, task_id=str(task.get("task_id") or ""), reason=reason
        )

    # ------------------------------------------------------------------ 写
    def enable(self, goal_id: str, *, objective: str, interval_min=None) -> tuple[bool, str]:
        """建（或换成）一条定时项。返回 `(ok, 一句话)`。"""
        minutes = interval_minutes(interval_min, default=self._default_interval)
        if not minutes:
            return False, f"间隔要写 {MIN_INTERVAL_MIN}～{MAX_INTERVAL_MIN} 分钟之间的整数。"
        goal = str(goal_id or "").strip()
        if not goal:
            return False, "这条目标没有编号，刷新列表再试。"
        service = self.service()
        if service is None:
            return False, _NO_SERVICE
        if not _service_enabled(service):
            return False, _DISABLED
        current = self.state(goal)
        if current.enabled and current.interval_min == minutes:
            return True, f"已经在按计划推进了：每 {minutes} 分钟一次。"
        if current.enabled and not self.disable(goal)[0]:
            return False, "旧的定时项没能撤掉，所以没有建新的（否则会两条并发推进）。"
        # 间隔/归属都在 `build_task` 里再判一次：这里给的是**用户点出来的**那条意图，
        # 校验只有一个真源。`catchup` 刻意不写：goal 类的默认就是 `none`。
        draft = {
            "title": scheduler_model.clean_title(objective) or "推进后台目标",
            "kind": scheduler_timeline.KIND_EVERY,
            "schedule": {"period_s": minutes * 60},
            "action": {"class": scheduler_policy.ACTION_GOAL, "goal_id": goal},
            "character": self._character,
        }
        try:
            task, code = service.create_task(draft, turn=f"goal-page:{uuid.uuid4().hex}")
        except Exception as error:  # noqa: BLE001 - 建不出来是一句话，不是一次崩溃
            return False, f"没能建起来：{type(error).__name__}"
        if code:
            return False, _REFUSALS.get(code, f"没能建起来：{code}")
        if task is None:
            return False, "没能建起来：调度器没有给出任务，请刷新后重试。"
        return True, f"已开启：每 {minutes} 分钟自动推进一次。{MISSED_WINDOW_TEXT}"

    def disable(self, goal_id: str) -> tuple[bool, str]:
        """撤掉归属自己的那条定时项（取消是终态，不可恢复）。"""
        service = self.service()
        if service is None:
            return False, _NO_SERVICE
        mine = self._mine(service, goal_id)
        if not mine:
            return True, "本来就没有对应的定时项。"
        for task in mine:
            if not service.cancel_task(str(task.get("task_id") or "")):
                return False, "没能撤掉定时项（写盘失败），请到定时任务面板检查。"
        return True, "已关闭：不会再按计划自动推进。"

    def rearm(self) -> bool:
        """收尾：让调度器按现在的任务表重排一次 timer。**必须在 GUI 线程调用。**

        为什么需要这一下：开/关的动作跑在 worker 线程（建任务要等确认卡，最长 40 秒，
        不许卡住界面），而调度器的 `QTimer` 属于 GUI 线程——Qt 拒绝跨线程上表，于是
        `SchedulerService.rearm()` 在 worker 里只改了 `armed_delay_ms`，表并没有排上。
        少了这一下，开关"开着"但到点不响：一个死开关。
        """
        service = self.service()
        probe = getattr(service, "rearm", None) if service is not None else None
        if not callable(probe):
            return False
        try:
            probe()
        except Exception:  # noqa: BLE001 - 排表失败不该把一次成功的开/关说成失败
            return False
        return True
