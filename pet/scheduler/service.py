# -*- coding: utf-8 -*-
"""定时任务服务：**一个 QTimer**、三条入口、派发编排、面板快照、撤回（SPEC v3 §2.3）。

设计纪律（逐条对应 spec，违反任一条都是验收会红的地方）：

1. **单 timer、动态重排**（§2.3.2）：`_timer` 是 `QTimer(singleShot)`；**没有任何启用中的
   任务时不 `start()`**——空转期零唤醒（S3 断言 `isActive() is False`）。
2. **`rearm()` 的下一个时刻严格大于 now**（§2.3.3）：到期点必须先在 `replan_now` 里被处置
   并推进，然后才允许重排；否则 `delay_ms` 会被钳到 `MIN_ARM_MS`，变成每 100 ms 转一圈的
   忙等。
3. **in-memory 状态是唯一真值，落盘是它的快照**（§2.9.3）：单写者 = GUI 线程。
4. **INV-3：先落盘盖戳再执行**（§2.9.2）：A3/A4 的盖戳 `fsync`，A1/A2 只原子替换。
   盖戳失败 → 该 occurrence 零执行、记 `failed/state_write_failed`，且**下次 tick 不重试**
   （内存里的盖戳保留，落盘的是"上一次成功的快照"）。
5. **INV-2：一个 occurrence 恰一条终态**：`_pending` 里的条目被弹出即"已认领"，
   重入只记 `scheduler_anomaly/already_terminal`。
6. **失败显式回报**（D17）：`failed` / `outcome_unknown` / 自动暂停三处可见（气泡一次、
   面板徽标与历史行、审计）。

三条入口（§2.3.4）：启动（`start`）、挂起/恢复（`on_presence_change`）、以及每次任务集
变化（创建/取消/暂停/恢复）；三者最后都汇到 `replan_now()` → `rearm()`。
"""

from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from PySide6.QtCore import QObject, QThread, Qt, QTimer, Signal

from .. import window_alerts
from . import actions as actions_module
from . import audit, engine, harness_action, model, policy, store, timeline

__all__ = ["SchedulerService", "ServiceDelivery", "PendingOccurrence"]

log = logging.getLogger(__name__)

#: 正常 tick 的"准时容差"（秒）= 一次重排窗口：Qt 定时器永远不会零误差回调，
#: 落在窗口内的到期点算准时；超出窗口的按 `catchup` 决定补不补（见 engine 的说明）。
_ON_TIME_SLACK_S = model.MAX_REARM_MS // 1000

#: 在途确认期间的重排间隔（秒）。只用来兜底发现"人走了"（§2.6.3）：撤回本身有事件
#: 驱动路径（`on_presence_change`），所以不必 100ms 一拍——那是被 `MIN_ARM_MS` 钳出来
#: 的空转（每拍一次 replan + 在场快照）。spec 只要求 ≤60s。
_PENDING_REARM_S = 5

#: `tool_error` 里**可自愈**的那两类：任务的参数定义过时了，重试/恢复都不会好。
#: 文案要给动作（取消后重新创建），否则用户只会反复点「恢复」。原因码来自
#: `pet.scheduler.runtime._args_contract_problem`，随 `ActionReport.detail` 到这里。
TOOL_CONTRACT_TEXT = {
    "tool_args_mismatch": "参数与工具契约对不上，这个任务的参数定义过时了，请取消后重新创建",
    "tool_args_type": "参数类型与工具契约对不上，这个任务的参数定义过时了，请取消后重新创建",
}

#: 失败审计里允许出现的 token 形状（操作名 / 决定类别 / 原因码）。白名单式校验是刻意的：
#: `note_reject()` 是**唯一**能把拒绝写进审计的口，任何非 ASCII、空值、超长、带标点
#: 的串都落不下来——模型给的标题、记忆正文、路径因此没有一条通道能混进 `code`/`detail`。
_REJECT_TOKEN = re.compile(r"\A[a-z][a-z0-9_]{0,31}\Z")
#: 任务 id 的形状（`uuid4().hex`，见 `model.build_task`）。同样按形状收：`note_reject`
#: 的调用方目前都传磁盘上的真 id，但"传进来什么就写什么"不是审计该有的口径。
_REJECT_TASK_ID = re.compile(r"\A[0-9a-fA-F]{6,64}\Z")


@dataclass
class PendingOccurrence:
    """一个已派发、等结局的 occurrence（`_pending` 的值）。"""

    task_id: str
    key: str
    planned_utc: str
    kind: str
    fsync: bool
    started_mono: float
    request_id: str = ""
    late_s: int = 0
    withdrawn: bool = False
    #: 派发那一刻是否**有人在场**（§2.8.2：`executed/ok` 只在"执行时无人"时进错过清单）。
    #: 存快照而不是收尾时再取一次：收尾可能比执行晚，那时用户已经回来了。
    present: bool = True


class ServiceDelivery:
    """呈现与在场三源的**唯一取用口**（把 Qt/app 细节挡在服务之外，测试可整体替换）。

    每个方法都是既有能力的一次薄转发，不新造语义：
    `quiet` → `window_alerts.quiet_blocked`，`bubble` → 主窗 `show_bubble`，
    `defer` → `window_alerts.defer_quiet`，`notify` → `app.system_notify`。
    """

    def __init__(self, app, presence) -> None:
        self._app = app
        self._presence = presence

    # ---- 在场三源 + 呈现面 ------------------------------------------------

    def presence(self) -> engine.Presence:
        return self._presence()

    # ---- 呈现 ------------------------------------------------------------

    def bubble(self, text: str, *, duration_ms: int = 8000) -> bool:
        app = self._app
        win = getattr(app, "win", None)
        if win is None or not callable(getattr(win, "show_bubble", None)):
            return False
        if not win.isVisible():
            return False
        try:
            return bool(win.show_bubble(text, duration_ms=duration_ms))
        except Exception:  # noqa: BLE001 - 呈现失败不许炸 tick
            log.exception("定时任务气泡呈现失败")
            return False

    def defer(self, text: str) -> None:
        try:
            window_alerts.defer_quiet(text)
        except Exception:  # noqa: BLE001
            log.exception("定时任务进错过清单失败")

    def notify(self, title: str, body: str) -> bool:
        app = self._app
        notify = getattr(app, "system_notify", None)
        if not callable(notify):
            return False
        try:
            notify(title, body, on_click=getattr(app, "open_scheduler_panel", None))
            return True
        except Exception:  # noqa: BLE001
            log.exception("定时任务桌面通知失败")
            return False

    def notifications_enabled(self) -> bool:
        config = getattr(self._app, "config", None)
        try:
            return bool(config.get("system_notifications_enabled", True))
        except Exception:  # noqa: BLE001
            return True


class SchedulerService(QObject):
    """调度器服务（AppShell 持有；全部逻辑跑在 GUI 线程）。"""

    #: 动作结局从 worker 线程回到 GUI 线程的唯一通道（queued signal）。
    action_finished = Signal(str, object)

    def __init__(
        self,
        *,
        config_dir,
        instance_id: str = "",
        store_override=None,
        delivery=None,
        presence_provider=None,
        enabled_provider=None,
        coordinator_provider=None,
        goal_submit=None,
        tool_runner=None,
        clock=None,
        tz=None,
        todo_source=None,
        confirmed_by=None,
        spawn=None,
        on_toggle=None,
    ) -> None:
        super().__init__()
        self._store = store_override or store.SchedulerStore(config_dir, instance_id)
        self._delivery = delivery
        self._presence_provider = presence_provider
        self._enabled_provider = enabled_provider
        self._coordinator_provider = coordinator_provider
        #: 后台目标的投递口（`submit_goal_window`）。装配层注入；`None` = 这条能力在这个
        #: 装配里不存在，A3-goal 的到点会记 `failed/goal_unavailable`，而不是假装投过。
        self._goal_submit = goal_submit
        self._tool_runner = tool_runner
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._tz = tz
        self._todo_source = todo_source
        self._confirmed_by = confirmed_by
        #: 总开关变化时通知装配层（`enabled: bool`）：关 → 交还待办 tick，开 → 重新
        #: 接管。面板只该知道调度器自己，所以"待办 tick 归谁"必须由装配层注入——
        #: 面板直接调 `_release_todo_source()` 就是又一次把两个对象的契约写死在一处。
        self._on_toggle = on_toggle
        #: 动作层的线程工厂（测试注入同步执行；产品用短命 daemon 线程）。
        self._spawn = spawn

        self._tasks: list[dict] = []
        self._state: dict = model.empty_state()
        self._pending: dict[str, PendingOccurrence] = {}
        self._withdrawn: set[str] = set()
        self._degraded = False
        self._suspended = False
        self._armed_delay_ms = 0
        self._tick_count = 0
        self._started = False
        self._bubbles_this_replan = 0
        self._coalesced_bubbles = 0
        self._last_missed: list[str] = []
        self._turn_confirms: dict[str, int] = {}

        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self._on_tick)

        self._notify = actions_module.NotifyAction(self._deliver_notify)
        self._tool = actions_module.ToolAction(
            self._run_tool, spawn=spawn or actions_module._spawn  # noqa: SLF001
        )
        self._exec = None
        self._goal = None
        self.action_finished.connect(self._finish_occurrence, Qt.ConnectionType.QueuedConnection)

    # ==================================================================
    # 装配与生命周期
    # ==================================================================

    def _ensure_exec(self):
        if self._exec is not None:
            return self._exec
        if self._coordinator_provider is None:
            return None
        try:
            coordinator = self._coordinator_provider()
        except Exception:  # noqa: BLE001 - 执行器装配失败 → A4 类动作记 tool_error
            log.exception("取执行协调器失败（定时执行暂不可用）")
            return None
        if coordinator is None:
            return None
        self._exec = actions_module.ExecAction(
            coordinator, spawn=self._spawn or actions_module._spawn  # noqa: SLF001
        )
        return self._exec

    def _ensure_goal(self):
        """第四种动作类的派发器；没有投递口就是"这条能力不存在"，不是一个假的成功。"""
        if self._goal is not None:
            return self._goal
        if self._goal_submit is None:
            return None
        self._goal = harness_action.HarnessGoalAction(
            self._goal_submit, spawn=self._spawn or actions_module._spawn
        )
        return self._goal

    def start(self) -> None:
        """启动入口：加载 → 恢复 → replan（补错过）→ rearm（§2.3.4 第一行）。"""
        if self._started:
            # 幂等：已经在跑就只补一次复算，绝不重跑恢复（那会把在途 occurrence
            # 误记成 `outcome_unknown`）。
            self.replan_now(catchup=True)
            self.rearm()
            return
        self.reload()
        self._recover()
        self._started = True
        self.replan_now(catchup=True)
        self.rearm()

    @property
    def started(self) -> bool:
        return self._started

    def stop(self, *, cause: str = "app_exit") -> None:
        self._timer.stop()
        self._started = False
        self.withdraw_pending(cause=cause)
        try:
            self._store.save_state(self._state, fsync=False)
        except Exception:  # noqa: BLE001 - 退出路径不许抛
            log.exception("定时任务状态在退出时落盘失败")

    def reload(self) -> None:
        """从磁盘重读任务定义与运行态（面板/对话侧共用的同一份真值）。"""
        loaded = self._store.load_tasks()
        tasks = list(loaded.value or ())
        # 「文件不存在」= 全新安装（不是损坏）：只有真解析失败才进降级。
        self._degraded = loaded.status == "corrupt"
        self._tasks = tasks
        state_loaded = self._store.load_state()
        self._state = state_loaded.value or model.empty_state()
        if state_loaded.corrupt and tasks:
            # §2.2.4：state 损坏/被删 **不许**当成"从没跑过"（那会一次性补发一批）。
            self._pause_all("state_corrupt")
            self._audit(audit.EVENT_ANOMALY, code="state_corrupt",
                        detail=str(state_loaded.status))
        elif loaded.corrupt:
            self._audit(audit.EVENT_ANOMALY, code="state_corrupt",
                        detail="tasks_unreadable")

    # ==================================================================
    # 观测（面板 / 对话侧共用）
    # ==================================================================

    @property
    def degraded(self) -> bool:
        return self._degraded

    @property
    def timer(self) -> QTimer:
        return self._timer

    def tick_count(self) -> int:
        return self._tick_count

    def store_paths(self) -> dict:
        return {
            "tasks": self._store.tasks_path,
            "state": self._store.state_path,
            "audit": self._store.audit_path,
        }

    def tasks(self) -> list[dict]:
        return [dict(task) for task in self._tasks]

    def enabled_tasks(self) -> list[dict]:
        return [task for task in self._tasks if task.get("state") == model.STATE_ENABLED]

    def task_by_id(self, task_id: str) -> dict | None:
        wanted = str(task_id or "")
        return next(
            (task for task in self._tasks if str(task.get("task_id")) == wanted), None
        )

    def runtime_of(self, task_id: str) -> dict:
        return model.task_runtime(self._state, str(task_id))

    def pending_keys(self) -> tuple[str, ...]:
        return tuple(self._pending)

    def snapshot(self, now: datetime | None = None) -> list[dict]:
        """面板每行要能回答的四个问题（§2.8.5）都在这里。"""
        moment = now or self._clock()
        rows: list[dict] = []
        for task in self._tasks:
            if task.get("state") == model.STATE_CANCELLED:
                # 取消是终态：不再出现在列表里（§4.2-S15 的"不再出现"断言）。
                continue
            task_id = str(task.get("task_id") or "")
            runtime = self.runtime_of(task_id)
            state = task.get("state")
            rows.append(
                {
                    "task_id": task_id,
                    "title": task.get("title") or "",
                    "kind": task.get("kind") or "",
                    "state": state,
                    "human_schedule": timeline.human_schedule(task),
                    "next_fire": (
                        timeline.next_fire_local_text(task, moment, tz=self._tz)
                        if state in (model.STATE_ENABLED, model.STATE_PAUSED)
                        else "不再触发"
                    ),
                    "last_end": dict(runtime.get("last_end") or {}) or None,
                    "last_end_text": _human_end(runtime.get("last_end")),
                    "paused_reason": runtime.get("paused_reason") or "",
                    "paused_text": _human_pause(runtime.get("paused_reason") or "", state,
                                                runtime.get("last_end")),
                    "row": policy.action_row(task.get("action")),
                    "row_label": policy.row_label(policy.action_row(task.get("action"))),
                    "action_text": policy.human_action(task.get("action")),
                    "absent_policy": policy.absent_policy_label(task.get("action")),
                    "deny_streak": int(runtime.get("deny_streak") or 0),
                    "fail_streak": int(runtime.get("fail_streak") or 0),
                    "badge": _row_badge(runtime),
                }
            )
        rows.sort(key=lambda item: (item["state"] != model.STATE_ENABLED, item["title"]))
        return rows

    def history(self, task_id: str, limit: int = 20) -> list[dict]:
        """某任务最近 `limit` 条审计记录（读不到就空列表：优雅降级，不报错）。"""
        wanted = str(task_id or "")
        records = self._store.read_audit_tail(limit=limit * 4)
        out = [
            record
            for record in records
            if wanted and str(record.get("task_id") or "") == wanted
        ]
        out.sort(key=lambda item: str(item.get("ts_wall") or ""), reverse=True)
        return out[:limit]

    def badge_count(self) -> int:
        """宠物任务入口的角标（`failed` / `outcome_unknown` / 自动暂停，D17）。"""
        count = 0
        for task in self._tasks:
            if task.get("state") == model.STATE_CANCELLED:
                continue
            runtime = self.runtime_of(str(task.get("task_id") or ""))
            if _row_badge(runtime):
                count += 1
        return count

    # ==================================================================
    # 三条入口
    # ==================================================================

    def _now(self) -> datetime:
        moment = self._clock()
        return moment if moment.tzinfo is not None else moment.astimezone()

    def _presence(self) -> engine.Presence:
        if self._presence_provider is None:
            return engine.presence_snapshot(suspended=self._suspended)
        try:
            presence = self._presence_provider()
        except Exception:  # noqa: BLE001 - 判定失败按"有人"（保守方向留给动作行）
            log.exception("在场判定失败，按在场处理")
            return engine.presence_snapshot(suspended=self._suspended)
        if self._suspended and not getattr(presence, "suspended", False):
            # 挂起状态由本服务自己记（`on_presence_change` 的唯一真值），provider 只给
            # 另外两源与呈现面——两处各记一份就会有一处忘记更新。
            return engine.presence_snapshot(
                quiet=getattr(presence, "quiet", False),
                suspended=True,
                idle_s=getattr(presence, "idle_s", 0.0),
                surface=getattr(presence, "surface", True),
                idle_cap_s=getattr(presence, "idle_cap_s", model.PRESENCE_IDLE_S),
            )
        return presence

    def attach_todo_source(self, source) -> bool:
        """接管待办 tick（§2.10）。`source.active` 为假 → 不接管（旧 30s 表继续跑）。

        接管**改了排表候选集**，所以成功之后必须做两件事（缺一就是"接管了却没唤醒"）：

        1. 立刻推进一拍：接管的这一瞬间窗内还没交付的那一档要当场交付（接管发生在
           用户刚打开开关/刚启动的时刻，那一档本来就该响）；
        2. 重新排表：待办的下一次到点是新的唤醒点。不重排时——调度器自己一条任务都
           没有、又没有在途确认——`rearm()` 没有任何候选，表会直接停掉，而待办自己的
           30s 表已经被停：**没有任何人在跑表**。
        """
        if source is None or not bool(getattr(source, "active", False)):
            return False
        precheck = getattr(source, "precheck", None)
        if callable(precheck) and not precheck():
            return False
        self._todo_source = source
        migrate = getattr(source, "migrate", None)
        if callable(migrate):
            try:
                migrate(now=self._now().astimezone().replace(tzinfo=None))
            except Exception:  # noqa: BLE001 - 迁移失败 → 回退（宁可停在旧行为）
                log.exception("待办盖戳迁移失败，回退为独立 30s tick")
                fall_back = getattr(source, "fall_back", None)
                if callable(fall_back):
                    fall_back("migration_failed")
                self._todo_source = None
                return False
        self._tick_todo_source(self._now())
        if self._started:
            self.rearm()
        return True

    def on_todo_source_changed(self) -> None:
        """待办条目/启用状态被用户改了：重算下一次唤醒（接管之后唯一的唤醒来源）。

        动作与 :meth:`attach_todo_source` 的成功路径**同一套**（先补一拍、再重排），
        区别只在触发者：那里是"刚接管"，这里是"数据变了"。空态接管（候选集为空 ⇒
        `rearm()` 停表）之后新增一条未来待办，只有这里重排才能把表排到那个时刻——
        不重排的形态是「保存成功、界面显示下一条、到点什么都不响」。

        补那一拍的理由同接管：新条目可能**当场就在窗内**（宽限窗里新建/改到刚过一点），
        只重排的话 `next_fire()` 返回的是严格晚于 now 的时刻，这一次就永远发不出去。

        **挂起期间（锁屏/睡眠）不补这一拍**：`on_presence_change(True)` 的语义是"不派发
        任何新动作、撤回在途确认、停表，恢复后按 `catchup` 补"。在这里当场交付会绕过
        那条不变量——屏幕锁着却把提醒发掉、戳也盖掉，恢复之后连 catchup 都没有那一条。
        所以挂起时只走 `rearm()`（`_suspended` 让它保持停表 = 保留唤醒决定），补发仍然
        只发生在恢复的 `replan_now(catchup=True)` 或恢复后的下一次 tick。
        """
        if not self._started or self._todo_source is None:
            return
        if not self._suspended:
            self._tick_todo_source(self._now())
        self.rearm()

    def detach_todo_source(self, reason: str = "scheduler_disabled") -> None:
        """松开待办数据源：之后本服务的 tick 不再驱动待办。

        与 :meth:`attach_todo_source` 对称。**只交还表却不摘源**会留下一条更隐蔽的
        双表路径：用户重新打开开关时调度器 timer 恢复、`_todo_source` 还在，待办
        自己的 30s 表也已经被叫起来了 —— 两套 tick 同时推进同一批条目。
        `reason` 落进 `TodoSource.fallback_reason`（面板/日志据此说明回退原因）。

        摘源同样**改了排表候选集**（与挂源对称）：表可能只是为待办的下一次到点排的，
        不重排就会留下一个"没人要的唤醒"（调度器自己没有任务时更明显——本该停表）。
        """
        source = self._todo_source
        self._todo_source = None
        if source is None:
            return
        fall_back = getattr(source, "fall_back", None)
        if callable(fall_back):
            try:
                fall_back(str(reason or "scheduler_disabled"))
            except Exception:  # noqa: BLE001 - 回退标记失败不许挡住交还
                log.exception("待办数据源回退标记失败")
        if self._started:
            self.rearm()

    def on_enabled_changed(self, enabled: bool) -> None:
        """总开关变化（面板/配置变更）：开 → 起表补一次；关 → 撤在途确认并停表。

        两条路径都通知装配层（`on_toggle`）：关的时候要把待办 tick **交还**给待办
        服务（否则面板里关掉总开关以后，提醒会静默停摆——没人 tick）；开的时候要
        重新接管（否则待办自己的 30s 表与调度器 tick 会同时跑，正是 §2.10 单一内核
        要消灭的形态）。
        """
        if bool(enabled):
            if not self._started:
                # 面板里第一次勾上开关：走完整启动（加载 → 恢复 → 补错过 → 重排）。
                self.start()
            else:
                self.replan_now(catchup=True)
                self.rearm()
            self._notify_toggle(True)
            return
        # 用户关掉开关 = 明确的意图，不是"人走了"：撤回但不进错过清单。
        self.withdraw_pending(cause="absent", missed=False)
        self._timer.stop()
        self._armed_delay_ms = 0
        self._notify_toggle(False)

    def _notify_toggle(self, enabled: bool) -> None:
        """通知装配层开关变了；钩子出错不许影响开关本身的结论。"""
        hook = self._on_toggle
        if not callable(hook):
            return
        try:
            hook(bool(enabled))
        except Exception:  # noqa: BLE001 - 交还/接管失败留日志，不改开关状态
            log.exception("定时任务开关变化通知装配层失败（enabled=%s）", bool(enabled))

    def on_presence_change(self, active: bool, reason: str = "") -> None:
        """挂起/锁屏/恢复（§2.3.4 第二、三行；`session_watcher` 的回调是注入面）。"""
        self._suspended = bool(active)
        if active:
            # 挂起期间：不派发任何新动作、撤回在途确认、停表（避免恢复瞬间堆积 tick）。
            self.withdraw_pending(cause="absent")
            self._timer.stop()
            return
        self.replan_now(catchup=True)
        self.rearm()

    def _on_tick(self) -> None:
        self._tick_count += 1
        # 先看在场：确认等待中丢了在场要主动撤回（§2.6.3），而不是等 60s 过期。
        if self._pending:
            presence = self._presence()
            if not policy.presence_present(presence):
                self.withdraw_pending(cause="absent")
        self.replan_now(catchup=False)
        self.rearm()

    # ==================================================================
    # replan
    # ==================================================================

    def replan_now(self, *, catchup: bool = False) -> None:
        """按"现在"重算全部到期 occurrence，并逐条派发/收尾（§2.3.5）。"""
        now = self._now()
        enabled = self._is_enabled()
        presence = self._presence()
        result = engine.replan(
            self._tasks,
            self._state,
            now,
            presence,
            grace_s=model.MISSED_GRACE_S,
            tz=self._tz,
            enabled=enabled,
            catchup_slack_s=0 if catchup else _ON_TIME_SLACK_S,
        )
        self._state = result.state
        self._bubbles_this_replan = 0
        self._coalesced_bubbles = 0
        self._last_missed = []
        for label, task_id in result.anomalies:
            self._audit(audit.EVENT_ANOMALY, code=label, task_id=task_id)
        self._tick_todo_source(now)
        for decision in result.decisions:
            task = self.task_by_id(decision.task_id)
            if task is None:
                continue
            if decision.is_dispatch:
                self._dispatch_occurrence(task, decision, now, presence)
            else:
                self._close_occurrence(task, decision, now)
        for task_id in result.finished:
            self._set_task_state(task_id, model.STATE_FINISHED, reason="", now=now)
        self._flush_bubbles()

    def _row_of(self, task) -> str:
        return policy.action_row(task.get("action") if isinstance(task, dict) else None)

    def _dispatch_occurrence(self, task, decision, now: datetime, presence=None) -> None:
        task_id = str(task.get("task_id") or "")
        runtime = model.task_runtime(self._state, task_id)
        row = self._row_of(task)
        fsync = row in (policy.ROW_TOOL_WRITE, policy.ROW_EXEC)
        runtime.setdefault("dispatched", []).append(
            {
                "key": decision.key,
                "planned_utc": decision.planned_utc,
                "kind": decision.dispatch,
                "request_id": "",
            }
        )
        self._audit(
            audit.EVENT_OCCURRENCE_DUE,
            task_id=task_id,
            occurrence_key=decision.key,
            occurrence_utc_iso=decision.planned_utc,
            character=str(task.get("character") or ""),
            planned_utc=decision.planned_utc,
            late_s=int(decision.late_s),
        )
        if not self._store.save_state(self._state, fsync=fsync):
            # INV-3：盖戳落盘失败 → **不执行**（内存里保留盖戳，下一次 tick 不重试）。
            runtime["dispatched"] = [
                item for item in runtime.get("dispatched") or [] if item.get("key") != decision.key
            ]
            self._record_end(
                task,
                decision.key,
                decision.planned_utc,
                engine.END_FAILED,
                "state_write_failed",
                fsync=fsync,
                now=now,
                detail="dispatch_stamp_failed",
            )
            return
        self._pending[decision.key] = PendingOccurrence(
            task_id=task_id,
            key=decision.key,
            planned_utc=decision.planned_utc,
            kind=decision.dispatch,
            fsync=fsync,
            started_mono=time.monotonic(),
            late_s=int(decision.late_s),
            present=policy.presence_present(presence),
        )
        self._audit(
            audit.EVENT_OCCURRENCE_DISPATCHED,
            task_id=task_id,
            occurrence_key=decision.key,
            occurrence_utc_iso=decision.planned_utc,
            character=str(task.get("character") or ""),
            dispatch_kind=decision.dispatch,
            request_id=None,
        )
        on_done = lambda report: self._from_action(decision.key, report)  # noqa: E731
        try:
            if decision.dispatch == engine.DECISION_DISPATCH_NOTIFY:
                self._notify.dispatch(task, decision, on_done=on_done)
            elif decision.dispatch == engine.DECISION_DISPATCH_TOOL:
                self._tool.dispatch(task, decision, on_done=on_done)
            elif decision.dispatch == engine.DECISION_DISPATCH_GOAL:
                action = self._ensure_goal()
                if action is None:
                    on_done(
                        actions_module.ActionReport(
                            engine.END_FAILED, "goal_unavailable", detail="no_submit_provider"
                        )
                    )
                else:
                    action.dispatch(task, decision, on_done=on_done)
            else:
                action = self._ensure_exec()
                if action is None:
                    on_done(
                        actions_module.ActionReport(
                            engine.END_FAILED, "exec_failed", detail="exec_unavailable"
                        )
                    )
                else:
                    action.dispatch(task, decision, on_done=on_done)
        except Exception:  # noqa: BLE001 - 派发异常按内部错误收尾
            log.exception("定时任务派发失败")
            self._finish_occurrence(
                decision.key,
                actions_module.ActionReport(engine.END_FAILED, "internal_error"),
            )

    def _close_occurrence(self, task, decision, now: datetime) -> None:
        """结局当场已定（错过的/被跳过的）——写终态、审计、计数，必要时进错过清单。"""
        row = self._row_of(task)
        fsync = row in (policy.ROW_TOOL_WRITE, policy.ROW_EXEC)
        self._audit(
            audit.EVENT_OCCURRENCE_DUE,
            task_id=str(task.get("task_id") or ""),
            occurrence_key=decision.key,
            occurrence_utc_iso=decision.planned_utc,
            character=str(task.get("character") or ""),
            planned_utc=decision.planned_utc,
            late_s=int(decision.late_s),
        )
        self._record_end(
            task,
            decision.key,
            decision.planned_utc,
            decision.status or engine.END_SKIPPED,
            decision.code or "internal_error",
            fsync=fsync,
            now=now,
            detail=decision.detail,
            exec_status="",
            exec_code="",
        )
        if decision.code in (
            "beyond_grace",
            "superseded_by_newer",
            "absent",
            "no_surface",
            "egress_not_allowed",
            "busy",
        ):
            self._note_missed(task, decision)

    def _record_end(
        self,
        task,
        key: str,
        planned_utc: str,
        status: str,
        code: str,
        *,
        fsync: bool,
        now: datetime,
        detail: str = "",
        duration_ms: int | None = None,
        request_id: str = "",
        exec_status: str = "",
        exec_code: str = "",
        condition_result=None,
        hard: bool = False,
    ) -> None:
        """写一条 occurrence 终态（**唯一出口**，INV-2）：state → 审计 → 计数 → 暂停。"""
        task_id = str(task.get("task_id") or "")
        self._pending.pop(key, None)
        self._withdrawn.discard(key)
        self._state, paused_reason = engine.apply_end(
            self._state,
            task_id=task_id,
            key=key,
            status=status,
            code=code,
            now=now,
            planned_utc=planned_utc,
            hard=hard,
            # 终态原因码一起持久化：气泡错过或重启之后，面板才说得出「参数定义过时，
            # 请取消后重新创建」（`tool_error` 这一个码压不住这类可自愈的失败）。
            detail=detail,
        )
        if not self._store.save_state(self._state, fsync=fsync):
            # 结局写不出去：置 fail_streak 并在面板标"记录失败"（§2.8.2 写失败策略）。
            runtime = model.task_runtime(self._state, task_id)
            runtime["fail_streak"] = int(runtime.get("fail_streak") or 0) + 1
        ok = self._audit(
            audit.EVENT_OCCURRENCE_END,
            task_id=task_id,
            occurrence_key=key,
            occurrence_utc_iso=planned_utc,
            character=str(task.get("character") or ""),
            status=status,
            code=code,
            duration_ms=duration_ms,
            request_id=request_id or None,
            exec_status=exec_status or None,
            exec_code=exec_code or None,
            condition_result=condition_result,
            planned_utc=planned_utc,
            detail=detail or None,
        )
        if not ok:
            runtime = model.task_runtime(self._state, task_id)
            runtime["fail_streak"] = int(runtime.get("fail_streak") or 0) + 1
        if paused_reason:
            self._set_task_state(task_id, model.STATE_PAUSED, reason=paused_reason, now=now)
        if status in (engine.END_FAILED, engine.END_UNKNOWN):
            self._note_failure(task, status, code, reason=detail)

    def _from_action(self, key: str, report) -> None:
        """动作结局的统一入口（可能来自 worker 线程：跨线程一律走 queued signal）。"""
        app_thread = QThread.currentThread()
        if app_thread is not self.thread():
            self.action_finished.emit(str(key), report)
            return
        self._finish_occurrence(str(key), report)

    def _finish_occurrence(self, key: str, report) -> None:
        pending = self._pending.get(key)
        if pending is None:
            # 已被撤回/已收尾：只记诊断，不写第二条终态（INV-2 / S9）。
            self._audit(audit.EVENT_ANOMALY, code="already_terminal")
            return
        task = self.task_by_id(pending.task_id)
        if task is None:
            self._record_end(
                {"task_id": pending.task_id},
                key,
                pending.planned_utc,
                engine.END_FAILED,
                "internal_error",
                fsync=pending.fsync,
                now=self._now(),
                detail="task_missing",
            )
            return
        report = report if isinstance(report, actions_module.ActionReport) else None
        if report is None:
            report = actions_module.ActionReport(engine.END_FAILED, "internal_error")
        status, code = report.status, report.code
        condition_result = None
        condition = task.get("condition")
        if status in (engine.END_EXECUTED, engine.END_FAILED) and isinstance(condition, dict):
            passed = engine.condition_passes(condition, report.view)
            condition_result = "pass" if passed else "false"
            if passed is False and status == engine.END_EXECUTED:
                status, code = engine.END_SKIPPED, "condition_false"
        duration_ms = int(max(0.0, (time.monotonic() - pending.started_mono) * 1000.0))
        request_id = report.request_id or pending.request_id
        pending.request_id = request_id
        if request_id:
            for entry in model.task_runtime(self._state, pending.task_id).get("dispatched") or []:
                if entry.get("key") == key:
                    entry["request_id"] = request_id
        self._record_end(
            task,
            key,
            pending.planned_utc,
            status,
            code,
            fsync=pending.fsync,
            now=self._now(),
            detail=report.detail,
            duration_ms=duration_ms,
            request_id=request_id,
            exec_status=report.exec_status,
            exec_code=report.exec_code,
            condition_result=condition_result,
            hard=report.detail == "hard",
        )
        if (
            status == engine.END_EXECUTED
            and code == "ok"
            and pending.kind == engine.DECISION_DISPATCH_TOOL
            and not pending.present
        ):
            # §2.8.2 表：A2 在无人时执行成功 → **进错过清单**（回来汇总汇报，含一行结果
            # 摘要），当场不弹任何东西。有人在场时不进——否则每次安静的执行都变成打扰。
            self._note_missed_code(task, "executed_absent", detail=_result_excerpt(report.view))

    # ==================================================================
    # 撤回（§2.6.3 / §2.11-V3）
    # ==================================================================

    def withdraw_pending(self, *, cause: str, task_id: str = "", missed: bool | None = None) -> int:
        """撤回在途确认。`cause` ∈ {`absent`, `task_cancelled`, `app_exit`}。

        只对 `exec` 类在途请求有意义（A1/A2 是瞬时动作，没有"在途确认"）。撤回用 v2 的
        `request_cancel`，终态码仍是 v2 的 `denied/cancelled_before_start`；occurrence 侧
        按撤回原因归并成 `denied/withdrawn_absent` 或 `denied/withdrawn_task_cancelled`。

        `missed` 决定是否进错过清单（§2.8.2 表：`withdrawn_absent` 进、
        `withdrawn_task_cancelled` 不进）。缺省按 `cause == "absent"` 推：只有"人走了/
        挂起了"才是错过；用户自己取消任务或关掉调度器不是。
        """
        if cause not in ("absent", "task_cancelled", "app_exit"):
            raise ValueError(f"未知的撤回原因：{cause!r}")
        code = "withdrawn_task_cancelled" if cause == "task_cancelled" else "withdrawn_absent"
        note_missed = (cause == "absent") if missed is None else bool(missed)
        action = self._ensure_exec()
        withdrawn = 0
        for key, pending in list(self._pending.items()):
            if pending.kind != engine.DECISION_DISPATCH_EXEC:
                continue
            if task_id and pending.task_id != str(task_id):
                continue
            request_id = pending.request_id or (action.pending_request_id(key) if action else "")
            if action is not None and request_id:
                action.cancel(request_id, "cancelled")
            task = self.task_by_id(pending.task_id) or {"task_id": pending.task_id}
            self._audit(
                audit.EVENT_OCCURRENCE_WITHDRAWN,
                task_id=pending.task_id,
                occurrence_key=key,
                occurrence_utc_iso=pending.planned_utc,
                character=str(task.get("character") or ""),
                cause=cause,
            )
            self._withdrawn.add(key)
            self._pending.pop(key, None)
            self._record_end(
                task,
                key,
                pending.planned_utc,
                engine.END_DENIED,
                code,
                fsync=pending.fsync,
                now=self._now(),
                request_id=request_id,
            )
            if note_missed:
                self._note_missed_code(task, code)
            withdrawn += 1
        return withdrawn

    # ==================================================================
    # 任务集变更（面板 / 对话侧共用同一份真值）
    # ==================================================================

    def _save_tasks(self) -> bool:
        return self._store.save_tasks(self._tasks)

    def _set_task_state(self, task_id: str, state: str, *, reason: str, now: datetime) -> bool:
        task = self.task_by_id(task_id)
        if task is None:
            return False
        previous = task.get("state")
        if previous == state:
            return True
        task["state"] = state
        runtime = model.task_runtime(self._state, task_id)
        if state == model.STATE_PAUSED:
            runtime["paused_reason"] = str(reason or "user")
        elif state in (model.STATE_ENABLED, model.STATE_FINISHED):
            runtime["paused_reason"] = ""
        if not self._save_tasks():
            task["state"] = previous
            return False
        if state == model.STATE_PAUSED:
            self._audit(audit.EVENT_TASK_PAUSED, task_id=task_id, reason=str(reason or "user"))
        elif state == model.STATE_ENABLED and previous == model.STATE_PAUSED:
            self._audit(audit.EVENT_TASK_RESUMED, task_id=task_id, reason="user")
        self._store.save_state(self._state, fsync=False)
        return True

    def pause_task(self, task_id: str, *, reason: str = "user") -> bool:
        if self._set_task_state(task_id, model.STATE_PAUSED, reason=reason, now=self._now()):
            self.rearm()
            return True
        self.note_reject("schedule_pause", model.REJECT_STORE_BLOCKED,
                         task_id=str(task_id or ""), decision="store_blocked")
        return False

    def resume_task(self, task_id: str) -> bool:
        runtime = model.task_runtime(self._state, str(task_id))
        runtime["deny_streak"] = 0
        runtime["fail_streak"] = 0
        if self._set_task_state(task_id, model.STATE_ENABLED, reason="user", now=self._now()):
            self.replan_now(catchup=True)
            self.rearm()
            return True
        self.note_reject("schedule_resume", model.REJECT_STORE_BLOCKED,
                         task_id=str(task_id or ""), decision="store_blocked")
        return False

    def cancel_task(self, task_id: str) -> bool:
        """取消一个任务（终态，不可恢复）：撤回它在途的确认、置 cancelled、重排。"""
        task = self.task_by_id(task_id)
        if task is None:
            return False
        self.withdraw_pending(cause="task_cancelled", task_id=task_id)
        previous = task.get("state")
        if previous == model.STATE_CANCELLED:
            return True
        task["state"] = model.STATE_CANCELLED
        if not self._save_tasks():
            task["state"] = previous
            self.note_reject("schedule_cancel", model.REJECT_STORE_BLOCKED,
                             task_id=str(task_id or ""), decision="store_blocked")
            return False
        self._audit(
            audit.EVENT_TASK_CANCELLED, task_id=str(task_id), state_from=str(previous or "")
        )
        self.rearm()
        return True

    def pause_all(self, *, reason: str = "user") -> int:
        count = 0
        for task in list(self._tasks):
            if task.get("state") == model.STATE_ENABLED:
                if self._set_task_state(
                    str(task.get("task_id")), model.STATE_PAUSED, reason=reason, now=self._now()
                ):
                    count += 1
        self.rearm()
        return count

    def _pause_all(self, reason: str) -> None:
        for task in self._tasks:
            if task.get("state") == model.STATE_ENABLED:
                task["state"] = model.STATE_PAUSED
                model.task_runtime(self._state, str(task.get("task_id")))["paused_reason"] = reason
        self._save_tasks()
        self._store.save_state(self._state, fsync=False)

    def match_task_prefix(self, prefix: str) -> tuple[list[dict], str]:
        """按 `task_id` 前缀找任务：唯一命中 / `not_found` / `ambiguous_id`。"""
        body = str(prefix or "").strip().lower()
        candidates = [
            task
            for task in self._tasks
            if task.get("state") != model.STATE_CANCELLED
            and str(task.get("task_id") or "").lower().startswith(body)
        ]
        if not body:
            return [], model.REJECT_NOT_FOUND
        if not candidates:
            return [], model.REJECT_NOT_FOUND
        if len(candidates) > 1:
            exact = [
                task for task in candidates if str(task.get("task_id") or "").lower() == body
            ]
            if len(exact) == 1:
                return exact, ""
            return candidates, model.REJECT_AMBIGUOUS_ID
        return candidates, ""

    # ==================================================================
    # 创建（§2.7.2 四步）
    # ==================================================================

    def _confirm_budget_left(self, turn: str) -> bool:
        used = int(self._turn_confirms.get(str(turn or ""), 0))
        return used < model.MAX_SCHEDULE_CONFIRMS_PER_TURN

    def _note_confirm(self, turn: str) -> None:
        key = str(turn or "")
        self._turn_confirms[key] = int(self._turn_confirms.get(key, 0)) + 1
        if len(self._turn_confirms) > 32:
            for stale in list(self._turn_confirms)[:-16]:
                self._turn_confirms.pop(stale, None)

    def _refund_confirm(self, turn: str) -> None:
        """`no_surface` 退还一次计数：没展示就不占预算（与 v2 T6 同口径）。

        只退"确实没有展示"这一种；拒绝与超时都不退（拒绝/超时是用户看过了的决定）。
        """
        key = str(turn or "")
        used = int(self._turn_confirms.get(key, 0))
        if used <= 1:
            self._turn_confirms.pop(key, None)
            return
        self._turn_confirms[key] = used - 1

    def create_task(self, draft, *, turn: str = "") -> tuple[dict | None, str]:
        """`schedule_create` 的可信端实现；返回 `(task, code)`（`code==""` 表示成功）。

        每个失败分支都留一条最小审计（`note_reject`）：原因码 + 决定类别，正文零。
        没有这一步时，"用户说了一句「每天十点提醒我」而什么都没发生"在磁盘上只有沉默，
        事后无法区分「模型没建」和「用户拒了卡」。
        """
        now = self._now()

        def _reject(code: str, *, decision: str = "") -> tuple[None, str]:
            self.note_reject("schedule_create", code, decision=decision)
            return None, code

        if not self._is_enabled():
            return _reject(model.REJECT_DENIED_DISABLED)
        if not self._confirm_budget_left(turn):
            return _reject(model.REJECT_LIMIT_EXCEEDED)
        task, code = model.build_task(
            draft,
            now=now,
            existing=self._tasks,
            created_from_turn=turn,
            tz=self._tz,
        )
        if code:
            return _reject(code)
        # 凭据闸的第一道，在**创建期**：任务定义本身明文落盘（`scheduler-tasks*.json`），
        # 等到点再拦等于先把密钥写进磁盘。位置刻意在预算计数与确认卡之前——命中时
        # 零落盘、零弹卡、零确认预算。到点执行还有 `ChatMemory.add` 的第二道闸。
        code = memory_credential_reject_code(task)
        if code:
            return _reject(code)
        presence = self._presence()
        if not presence.surface:
            return _reject(model.REJECT_NO_SURFACE, decision="no_surface")
        card = self.build_card(task, now=now)
        # **展示即计数**（与 v2 T5 同口径）：拒绝/超时都**不退还**。反过来的实现（允许
        # 之后才 +1）会让工具循环把"连拒"变成"每次都没允许过"，于是第 4、第 5 次还能
        # 一直弹卡。这里计数在调用确认面之前：真弹出来了就占一格。
        self._note_confirm(turn)
        decision = self._ask_creation(card)
        if decision == "no_surface":
            # 没展示（建不出窗口）→ 不占预算：显示故障不许变成"少授权"。
            self._refund_confirm(turn)
            return _reject(model.REJECT_NO_SURFACE, decision="no_surface")
        if decision != "allow":
            # 拒绝与超时都是零落盘（§2.7.2：超时视为拒绝，不自动创建）。
            # 审计里区分两者：卡没等到答案 ≠ 用户点了取消。
            return _reject(
                model.REJECT_DENIED_BY_USER,
                decision="card_timeout" if decision == "expired" else "card_denied",
            )
        self._tasks.append(task)
        if not self._save_tasks():
            self._tasks = [item for item in self._tasks if item.get("task_id") != task["task_id"]]
            return _reject(model.REJECT_STORE_BLOCKED, decision="store_blocked")
        # 状态文件在建第一条任务时就落一份空态：这样"tasks 存在但 state 缺失"只可能是
        # 真的被删（§2.2.4 按损坏处理），而不是全新安装 —— 否则第一次重启就会把刚建的
        # 任务全部按"状态损坏"暂停，那是把 fail-closed 用错了地方。
        self._store.save_state(self._state, fsync=False)
        next3 = [timeline.format_iso_utc(item) for item in timeline.next_fires(task, now, 3, tz=self._tz)]
        self._audit(
            audit.EVENT_TASK_CREATED,
            task_id=str(task["task_id"]),
            character=str(task.get("character") or ""),
            kind=str(task.get("kind") or ""),
            action_class=str((task.get("action") or {}).get("class") or ""),
            effective_tier=policy.effective_tier(task.get("action")),
            silent_eligible=policy.is_silent_eligible(task.get("action")),
            catchup=str(task.get("catchup") or ""),
            human_schedule=timeline.human_schedule(task),
            next3_utc=next3,
            # 卡证据：确认人永远是**用户**（v3 没有任何预授权/代理确认的形态）。
            confirmed_by="user",
        )
        self.rearm()
        return task, ""

    def build_card(self, task, *, now: datetime | None = None) -> dict:
        """确认卡的数据（§2.7.3 的字段全集，全部由程序生成/复算）。"""
        moment = now or self._now()
        action = task.get("action") or {}
        fires = timeline.next_fires(task, moment, 3, tz=self._tz)
        local = [item.astimezone(self._tz or timeline.local_zone()) for item in fires]
        row = policy.action_row(action)
        params = action.get("params") or action.get("args") or {}
        return {
            "title": str(task.get("title") or ""),
            "human_schedule": timeline.human_schedule(task),
            "next": [f"{_weekday(item)} {item.strftime('%Y-%m-%d %H:%M')}" for item in local],
            "timezone": str((self._tz or timeline.local_zone()) or ""),
            "action": policy.human_action(action),
            # 正文参数（`memory_remember` 的 `text`、`fs_write` 的 `content`）**必须上卡**：
            # 用户批准的是"到点把这句话写进记忆/写进文件"，把它藏起来等于让人看不见
            # 授权内容就批准一次持久写入。控制字符清掉、超长截断显示（落盘内容不截）。
            "params": {str(key): _param_text(value) for key, value in dict(params).items()},
            "condition": _condition_text(task.get("condition")),
            "tier": policy.row_label(row),
            "absent_policy": policy.absent_policy_label(action),
            "egress": bool(task.get("allow_absent_egress")),
            "catchup": str(task.get("catchup") or ""),
            "character": str(task.get("character") or ""),
            "timeout_s": model.SCHEDULE_CONFIRM_TIMEOUT_S,
        }

    def _ask_creation(self, card: dict) -> str:
        asker = self._confirmed_by
        if hasattr(asker, "confirm"):
            asker = asker.confirm
        if not callable(asker):
            # 没有确认面 = 不能创建（fail-closed：绝不"没人点也建"）。
            return "no_surface"
        try:
            return str(asker(card))
        except Exception:  # noqa: BLE001 - 确认面异常按拒绝处理（fail-closed）
            log.exception("创建确认卡异常")
            return "deny"

    # ==================================================================
    # 重排（§2.3.3）
    # ==================================================================

    def rearm(self) -> None:
        """按最早的下一个计划时刻重排单次 timer；没有候选就停表（零唤醒）。"""
        if self._suspended or self._degraded:
            self._timer.stop()
            self._armed_delay_ms = 0
            return
        now = self._now()
        enabled = self._is_enabled()
        candidates: list[datetime] = []
        if enabled:
            for task in self.enabled_tasks():
                runtime = model.task_runtime(self._state, str(task.get("task_id") or ""))
                nxt = timeline.next_planned_after(
                    task,
                    now,
                    last_planned_utc=runtime.get("last_planned_utc") or "",
                    tz=self._tz,
                )
                if nxt is not None:
                    candidates.append(nxt)
        if self._todo_source is not None and enabled:
            # 待办也是**候选**：接管的语义是"本服务的 tick 驱动待办"，所以下一档待办
            # 到点必须是一个真实唤醒点。不把它算进来的形态是「接管成功、表却停了」——
            # 调度器自己没有任务时 `rearm()` 无候选 → `timer.stop()` → 待办到点不响。
            nxt = self._todo_next_fire(now)
            if nxt is not None:
                candidates.append(nxt)
        if self._pending:
            # 在途确认期间保持 ≤60s 一拍（撤回要靠它发现"人走了"，§2.6.3），但**不是**
            # 100ms 一拍：旧实现把 `now` 塞进候选，被 `MIN_ARM_MS` 钳成 10Hz，每一拍都
            # 要 replan 一次并取一遍在场快照。撤回本身有事件驱动路径（`on_presence_change`），
            # 这里的定时只是兜底，5s 足够。
            candidates.append(now + timedelta(seconds=_PENDING_REARM_S))
        if not candidates:
            self._timer.stop()
            self._armed_delay_ms = 0
            return
        delay_ms = int((min(candidates) - timeline.as_utc(now)).total_seconds() * 1000)
        delay_ms = max(model.MIN_ARM_MS, min(model.MAX_REARM_MS, delay_ms))
        self._armed_delay_ms = delay_ms
        self._timer.start(delay_ms)

    def _todo_next_fire(self, now: datetime):
        """待办数据源给出的下一次唤醒时刻（算不出来/没有数据源 → ``None``）。"""
        getter = getattr(self._todo_source, "next_fire", None)
        if not callable(getter):
            return None
        try:
            return getter(now)
        except Exception:  # noqa: BLE001 - 算不出来只少一个唤醒点，不许炸掉重排
            log.exception("待办下一次触发时刻算不出来（本次不参与排表）")
            return None

    def _tick_todo_source(self, now: datetime) -> None:
        """驱动一次待办数据源（接管后本服务就是待办的唯一 tick，§2.10）。"""
        source = self._todo_source
        if source is None:
            return
        try:
            source.tick(now)
        except Exception:  # noqa: BLE001 - todo 数据源失败不许影响调度
            log.exception("待办数据源 tick 失败")

    def armed_delay_ms(self) -> int:
        return self._armed_delay_ms

    # ==================================================================
    # 待办数据源（§2.10：单一内核，待办只是数据源）
    # ==================================================================

    def _todo_runtime(self) -> dict:
        return model.task_runtime(self._state, "__todo__")

    def todo_seen(self, key: str) -> bool:
        return str(key) in (self._todo_runtime().get("fired") or ())

    def todo_stamp(self, key: str) -> None:
        model.remember_fired(self._todo_runtime(), str(key))
        self._store.save_state(self._state, fsync=False)

    def todo_seed(self, keys) -> None:
        runtime = self._todo_runtime()
        for key in keys or ():
            model.remember_fired(runtime, str(key))
        self._store.save_state(self._state, fsync=True)

    # ==================================================================
    # 崩溃恢复（§2.8.4，启动时一次，顺序固定）
    # ==================================================================

    def _recover(self) -> None:
        now = self._now()
        for task in self._tasks:
            runtime = model.task_runtime(self._state, str(task.get("task_id") or ""))
            entries = list(runtime.get("dispatched") or [])
            if not entries:
                continue
            last_end = runtime.get("last_end") or {}
            for entry in entries:
                already = str(last_end.get("planned_utc") or "") == str(entry.get("planned_utc") or "")
                if already:
                    continue
                self._audit(
                    audit.EVENT_OCCURRENCE_END,
                    task_id=str(task.get("task_id") or ""),
                    occurrence_key=str(entry.get("key") or ""),
                    occurrence_utc_iso=str(entry.get("planned_utc") or ""),
                    character=str(task.get("character") or ""),
                    status=engine.END_UNKNOWN,
                    code="crash_after_dispatch",
                    request_id=str(entry.get("request_id") or "") or None,
                    planned_utc=str(entry.get("planned_utc") or "") or None,
                )
                self._state, paused = engine.apply_end(
                    self._state,
                    task_id=str(task.get("task_id") or ""),
                    key=str(entry.get("key") or ""),
                    status=engine.END_UNKNOWN,
                    code="crash_after_dispatch",
                    now=now,
                    planned_utc=str(entry.get("planned_utc") or ""),
                )
                if paused:
                    self._set_task_state(
                        str(task.get("task_id")), model.STATE_PAUSED, reason=paused, now=now
                    )
            model.task_runtime(self._state, str(task.get("task_id") or ""))["dispatched"] = []
        self._store.save_state(self._state, fsync=False)

    # ==================================================================
    # 呈现
    # ==================================================================

    def _deliver_notify(self, task, decision) -> actions_module.ActionReport:
        text = _notify_text(task, decision)
        delivery = self._delivery
        if delivery is None:
            return actions_module.ActionReport(engine.END_DELIVERED, "ok")
        presence = self._presence()
        if not policy.presence_present(presence):
            delivery.defer(text)
            self._coalesced_bubbles += 1
            return actions_module.ActionReport(engine.END_DELIVERED, "ok")
        if self._bubble(text):
            return actions_module.ActionReport(engine.END_DELIVERED, "ok")
        if delivery.notifications_enabled() and delivery.notify("定时任务", text):
            return actions_module.ActionReport(engine.END_DELIVERED, "ok")
        delivery.defer(text)
        self._coalesced_bubbles += 1
        return actions_module.ActionReport(engine.END_DELIVERED, "ok")

    def _bubble(self, text: str) -> bool:
        if self._bubbles_this_replan >= model.MAX_BUBBLES_PER_REPLAN:
            self._coalesced_bubbles += 1
            return True
        delivery = self._delivery
        if delivery is None:
            return False
        if delivery.bubble(text):
            self._bubbles_this_replan += 1
            return True
        return False

    def _flush_bubbles(self) -> None:
        if not self._coalesced_bubbles:
            return
        count = self._coalesced_bubbles
        self._coalesced_bubbles = 0
        text = f"还有 {count} 条定时提醒（已合并）"
        if self._bubbles_this_replan < model.MAX_BUBBLES_PER_REPLAN:
            self._bubble(text)
        else:
            if self._delivery is not None:
                self._delivery.defer(text)

    def _note_missed(self, task, decision) -> None:
        self._note_missed_code(task, str(getattr(decision, "code", "") or ""))

    def _note_missed_code(self, task, code: str, *, detail: str = "") -> None:
        """把一条"该发生却没发生在你眼前"的 occurrence 记进错过清单（§2.8.2 末列）。

        走既有 `defer` 通道（免打扰暂存队列），不新增 toast：清单只在用户回来时汇总
        汇报一次。`code` 一般是 occurrence 结局码；`executed_absent` 是**清单专用**的
        描述键（结局仍是 `executed/ok`，只是当时无人）。
        """
        label = {
            "beyond_grace": "错过了",
            "superseded_by_newer": "被更新的一次取代",
            "absent": "你不在，跳过了",
            "no_surface": "没有可显示的窗口，跳过了",
            "egress_not_allowed": "无人时不允许联网，跳过了",
            "busy": "执行器正忙，跳过这一次",
            "withdrawn_absent": "你离开了，已撤回",
            "executed_absent": "你不在，已按计划执行",
        }.get(code, code)
        text = f"⏰ 定时任务「{task.get('title')}」（{label}"
        if detail:
            text += f"：{detail}"
        text += "）"
        self._last_missed.append(text)
        if self._delivery is not None:
            self._delivery.defer(text)

    def _note_failure(self, task, status: str, code: str, *, reason: str = "") -> None:
        """D17：失败必须看得见——一次气泡（可合并）+ 面板徽标（读数在 `badge_count`）。

        `reason` 是这次失败的**具体原因码**（`ActionReport.detail`）：`tool_error` 这一个
        码涵盖了所有工具失败，但对"参数与工具契约不符"这类**可自愈**的失败，只说
        「工具报错」等于没说——用户按「恢复」按多少次都不会好，必须取消后重建任务。
        所以这两类原因码单独换成带动作的文案（见 :data:`TOOL_CONTRACT_TEXT`）。
        """
        label = "结果未知" if status == engine.END_UNKNOWN else "失败"
        detail = {
            "tool_error": "工具报错",
            "exec_failed": "执行失败",
            "state_write_failed": "状态没能保存，这次没执行",
            "presentation_failed": "呈现失败",
            "internal_error": "内部错误",
            "crash_after_dispatch": "上次退出时在执行中",
        }.get(code, code)
        if code == "tool_error":
            detail = TOOL_CONTRACT_TEXT.get(str(reason or ""), detail)
        text = f"⚠️ 定时任务「{task.get('title')}」{label}（{detail}）"
        if self._delivery is not None and not self._bubble(text):
            self._delivery.defer(text)

    # ==================================================================
    # 内部：状态与审计
    # ==================================================================

    def _is_enabled(self) -> bool:
        if self._enabled_provider is None:
            return True
        try:
            return bool(self._enabled_provider())
        except Exception:  # noqa: BLE001 - 开关读不到按"关"处理（保守方向）
            return False

    def is_enabled(self) -> bool:
        """总开关的只读快照（页面要说"现在开了也不触发"时用它，别去读私有字段）。"""
        return self._is_enabled()

    def _run_tool(self, name: str, args: dict, *, character: str = ""):
        """工具面的唯一入口；`character` 决定记忆写进**哪个角色**（工具面按它装配）。"""
        if self._tool_runner is None:
            return False, "tool_unavailable", ""
        return self._tool_runner(name, args, character=character)

    def note_reject(self, operation: str, code: str, *, task_id: str = "",
                    decision: str = "") -> bool:
        """一次**没有完成**的 `schedule_*` 调用（拒绝 / 取消 / 超时 / 落盘失败）。

        落的是事实，不是正文：`scheduler_anomaly` 事件，`code` 是原因码，`detail` 是
        「操作名/决定类别」。任务定义（`scheduler-tasks*.json`）与运行态仍然零写入——
        §2.7.4 的「零落盘」管的是**持久意图**，不是"这件事没发生过"。

        三个 token 都过 :data:`_REJECT_TOKEN` / :data:`_REJECT_TASK_ID`：模型给的标题、
        记忆正文、路径没有任何一条通道能进 `code`/`detail`（`audit.build_event` 的
        400 字符与字段名禁令是第二道）。认不出的原因码落成 `unknown_reject`——审计
        只说"有人试过、被挡住了"，不猜被什么挡住。
        """
        tokens = [token for token in (_reject_token(operation), _reject_token(decision)) if token]
        detail = "/".join(tokens) or "rejected"
        return self._audit(
            audit.EVENT_ANOMALY,
            task_id=_reject_task_id(task_id),
            code=_reject_token(code) or "unknown_reject",
            detail=detail,
        )

    def _audit(self, event: str, *, task_id: str = "", **fields) -> bool:
        try:
            record = audit.build_event(
                event,
                task_id=task_id,
                occurrence_key=fields.pop("occurrence_key", ""),
                occurrence_utc_iso=fields.pop("occurrence_utc_iso", ""),
                character=fields.pop("character", ""),
                status=fields.pop("status", ""),
                code=fields.pop("code", ""),
                ts_wall=self._now(),
                ts_mono=time.monotonic(),
                **fields,
            )
        except audit.AuditSchemaError:
            log.exception("定时任务审计事件不合规（已拒绝写入）：%s", event)
            return False
        return self._store.append_audit(audit.encode(record))


# ---------------------------------------------------------------- 纯展示辅助

_WEEKDAYS = "一二三四五六日"


def _reject_token(value) -> str:
    """失败审计的 token 清洗：不合形状的一律变空串（宁可少一个词，不落正文）。"""
    text = str(value or "")
    return text if _REJECT_TOKEN.match(text) else ""


def _reject_task_id(value) -> str:
    """任务 id 清洗：不是 `uuid4().hex` 形状的一律不写（审计只记摘要，不记任意文本）。"""
    text = str(value or "")
    return text if _REJECT_TASK_ID.match(text) else ""


def _weekday(moment: datetime) -> str:
    return f"周{_WEEKDAYS[moment.weekday()]}"


def _param_text(value) -> str:
    """卡片上的一行参数值：纯文本清洗 + 限长（**只影响显示**，不改落盘内容）。"""
    if not isinstance(value, str):
        return str(value)
    cleaned = model.clean_text(value, limit=model.MAX_ARG_CHARS)
    if len(cleaned) <= model.CARD_PARAM_CHARS:
        return cleaned
    return cleaned[: model.CARD_PARAM_CHARS] + "…"


def memory_credential_reject_code(task) -> str:
    """创建期凭据闸：写记忆的正文命中凭据形态 → 拒绝码；否则空串。

    **为什么必须在这里也判一次**：`memory_remember` 的正文会被原样写进
    `scheduler-tasks*.json`（task 就是"到点做什么"的全部定义）。只留到点的那道闸
    （`ChatMemory.add`）意味着密钥先以明文落了一次盘，之后才被拒——凭据一旦落盘，
    删任务也救不回来。

    失败方向取**拒绝**：闸本身读不到（记忆模块导入失败这类异常）不能变成"放行"。
    """
    if not policy.is_memory_write(task.get("action") if isinstance(task, dict) else None):
        return ""
    args = (task.get("action") or {}).get("args") or {}
    text = str(args.get("text") or "")
    try:
        from ..chat.memory import credential_kind
    except Exception:  # noqa: BLE001 - 判定不可用 → 保守拒绝（绝不放行）
        log.warning("创建期凭据闸不可用（记忆模块导入失败），本条记忆任务按拒绝处理")
        return model.REJECT_MEMORY_CREDENTIAL
    return model.REJECT_MEMORY_CREDENTIAL if credential_kind(text) else ""


def _condition_text(condition) -> str:
    if not isinstance(condition, dict):
        return "无条件"
    kind = condition.get("type") or model.CONDITION_ALWAYS
    params = condition.get("params") or {}
    if kind == model.CONDITION_ALWAYS:
        return "无条件"
    if kind == model.CONDITION_STATUS_IN:
        return "结局属于：" + "、".join(str(item) for item in params.get("status") or ())
    if kind == model.CONDITION_OUTPUT_CONTAINS:
        return f"结果包含：{params.get('text')!r}"
    return f"{params.get('field')} {params.get('op')} {params.get('value')}"


def _result_excerpt(view) -> str:
    """错过清单里的一行结果摘要（首段、压空白、限长）。"""
    text = view.get("text") if isinstance(view, dict) else ""
    body = " ".join(str(text or "").split())
    return body if len(body) <= 80 else body[:80] + "…"


def _notify_text(task, decision) -> str:
    title = str(task.get("title") or "定时提醒")
    text = f"⏰ {title}"
    late_s = int(getattr(decision, "late_s", 0) or 0)
    if late_s > 60:
        planned = timeline.parse_iso_utc(getattr(decision, "planned_utc", ""))
        if planned is not None:
            local = planned.astimezone(timeline.local_zone())
            text += f"（原定 {local.strftime('%H:%M')}，延迟 {late_s // 60} 分钟）"
    return text


def _contract_detail_text(detail) -> str:
    """终态原因码 → 面板上的一句话（只在**可自愈**的契约错误上换文案）。

    `tool_error` 把所有工具失败压成一个词：参数契约那两类（`tool_args_mismatch` /
    `tool_args_type`）**恢复没有用**（参数定义没变），必须取消后重建任务。这条文案与
    失败气泡（`TOOL_CONTRACT_TEXT`）同一口径，但面板读的是**持久化**的 `detail`，
    所以用户漏看气泡、或者重启应用之后仍然看得见该做什么。
    """
    return TOOL_CONTRACT_TEXT.get(str(detail or ""), "")


def _human_end(last_end) -> str:
    if not isinstance(last_end, dict) or not last_end.get("status"):
        return "还没有执行过"
    status = str(last_end.get("status") or "")
    code = str(last_end.get("code") or "")
    # 契约错误（可自愈）按持久化的原因码换文案：不许退回泛化的「工具报错」。
    if code == "tool_error":
        contract = _contract_detail_text(last_end.get("detail"))
        if contract:
            return f"上次：失败（{contract}）"
    mapping = {
        ("delivered", "ok"): "上次：已提醒",
        ("executed", "ok"): "上次：执行成功",
        ("skipped", "condition_false"): "上次：条件不满足，没有报告",
        ("skipped", "absent"): "上次：你不在，跳过了",
        ("skipped", "no_surface"): "上次：没有窗口，跳过了",
        ("skipped", "egress_not_allowed"): "上次：无人时不允许联网，跳过了",
        ("skipped", "busy"): "上次：执行器正忙，跳过",
        ("skipped", "paused"): "上次：任务已暂停",
        ("skipped", "scheduler_disabled"): "上次：定时任务未开启",
        ("denied", "denied_by_user"): "上次：你拒绝了",
        ("denied", "expired"): "上次：确认框没人应答，已过期",
        ("denied", "withdrawn_absent"): "上次：你离开了，已撤回",
        ("denied", "withdrawn_task_cancelled"): "上次：任务被取消，已撤回",
        ("denied", "denied_exec_disabled"): "上次：执行功能已被禁用",
        ("failed", "tool_error"): "上次：失败（工具报错）",
        ("failed", "exec_failed"): "上次：失败（执行失败）",
        ("failed", "state_write_failed"): "上次：失败（状态没能保存）",
        ("failed", "presentation_failed"): "上次：失败（呈现失败）",
        ("failed", "internal_error"): "上次：失败（内部错误）",
        ("missed", "beyond_grace"): "上次：当时应用没在运行，错过了",
        ("missed", "superseded_by_newer"): "上次：被更新的一次取代",
        ("outcome_unknown", "crash_after_dispatch"): "上次：结果未知（退出时正在执行）",
    }
    return mapping.get((status, code), f"上次：{status}/{code}")


def _human_pause(reason: str, state: str, last_end=None) -> str:
    if state != model.STATE_PAUSED:
        return ""
    # 自动暂停的原因如果是**可自愈**的参数契约错误，劝「恢复」就是骗人：参数定义没变，
    # 恢复之后下一次还是同一条失败。换成可执行的动作（取消后重建任务）。
    if str(reason or "") == "fail_streak":
        contract = _contract_detail_text(
            (last_end or {}).get("detail") if isinstance(last_end, dict) else "")
        if contract:
            return f"连续 {model.FAIL_STREAK_PAUSE} 次失败的同一个原因：{contract}"
    return {
        "deny_streak": f"连续 {model.DENY_STREAK_PAUSE} 次被拒绝，已暂停（点此恢复）",
        "fail_streak": f"连续 {model.FAIL_STREAK_PAUSE} 次失败，已暂停（点此恢复）",
        "exec_disabled": "执行功能被禁用，已暂停（重启并重新启用后恢复）",
        "state_corrupt": "状态文件损坏，已暂停，请检查",
        "user": "已手动暂停（点此恢复）",
    }.get(reason or "user", "已暂停")


def _row_badge(runtime) -> str:
    """面板/宠物入口的角标（`failed` / `outcome_unknown` / 自动暂停，D17）。"""
    last_end = runtime.get("last_end") or {}
    status = str(last_end.get("status") or "")
    if status in (engine.END_FAILED, engine.END_UNKNOWN):
        return "!"
    if int(runtime.get("fail_streak") or 0) > 0:
        # 「记录失败」（结局写不出去）也必须在面板上看得见（§2.8.2 写失败策略 / D17）。
        return "!"
    if str(runtime.get("paused_reason") or "") in ("deny_streak", "fail_streak", "state_corrupt"):
        return "!"
    return ""
