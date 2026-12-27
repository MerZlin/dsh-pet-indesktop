# -*- coding: utf-8 -*-
"""定时任务调度器（Personal Agent v3 内核）的服务装配族。

v3 分支从 C 线之前切出，它的服务代码以**旧内联形态**加在 ``pet/app.py`` 里；
合流时按 C 线口径落到本模块（不复活内联形态），语义逐字节保留。

**这块职责现在归这里** —— 「这个进程要不要有一个调度器内核，以及它跟待办提醒、
会话在场状态怎么接」：

- ``_scheduler_wanted()``：唯一判据（``scheduler_enabled``；D15 默认关，开关在任务
  面板里、不在设置页）；
- ``_ensure_scheduler_service()``：唯一构造点（懒建；``runtime.build_service`` 返回
  ``None`` 时不算建成）；
- ``_sync_scheduler_service()``：按判据启停；
- ``_apply_todo_tick_state()``：**待办 tick 归谁的唯一结论**（v3 D1 单一内核）。输入
  只有两个事实——总开关要不要调度器、调度器真的起来了没有——输出只有一个归属
  （:class:`TodoTickOwner`）。面板、配置同步、待办服务启动三条路径都汇到这里；
- ``_on_suspend_changed()``：锁屏/挂起/恢复注入面（``session_watcher`` 的
  ``on_suspend_change``，legacy 拓扑走这里；overlay 由 ``OverlayShell`` 直接转发到
  同一个服务实例）。

**为什么归它**：这些判据全部只读 ``scheduler_enabled`` 与 ``scheduler_service`` 自身，
动作对象也只有 ``scheduler_service`` / ``scheduler_panel`` 两个槽。待办 tick 接管与
在场转发是**调度器对外部世界的两条唯一接口**，跟着调度器走才不会出现"服务停了、tick
没交还"或"锁屏没人通知内核"。

**为什么是状态机而不是两个布尔**（2026-10-24，缺陷 A）：曾经有两个地方各自记着"接管了
没有"（服务上的 ``_todo_source`` 与装配层的 ``_pending_todo_source``），于是"重新打开
总开关"这条路径上两者说不同的话——源摘着、表停着、待办自己的 30s 表也被停掉，谁都没在
跑表；而"默认关启动"的用户连源都没登记，面板里打开开关时无人可接管。现在只有
``_pending_todo_source``（**谁**是这个进程的待办服务，与开关无关）与
``_todo_tick_owner``（**现在**归谁）两个字段，后者永远由 :meth:`_todo_tick_desired`
现算、由 :meth:`_apply_todo_tick_state` 落地。

**没有动到的部分**：``open_scheduler_panel`` / ``_scheduler_panel_finished`` 留在
``app.py``（面板是用户命令面，与 ``open_todo_panel`` 同口径）。

**语义来源**：方法体搬自 v3 分支 ``pet/app.py``（内联形态），``self`` 仍是宿主
``AppShell``；体内相对 import 深度 +1（``..scheduler``）。
"""
from __future__ import annotations

import logging
from enum import Enum
from weakref import ref

_scheduler_app = None


def assembly_for(config):
    app = _scheduler_app() if _scheduler_app is not None else None
    if app is not None and getattr(config, "dir", None) == app.config.dir:
        return app
    return None


def set_scheduler_enabled(config, wanted: bool, service_provider, *, require_save=False) -> bool:
    """Persist the toggle before starting or stopping the scheduler."""
    key = "scheduler_enabled"
    previous = bool(config.get(key, False))
    if wanted == previous:
        return True
    save = getattr(config, "save", None)
    if require_save and not callable(save):
        return False
    capture = getattr(config, "capture_write_intent", None)
    restore = getattr(config, "restore_without_intent", None)
    intent = capture(key) if callable(capture) and callable(restore) else None
    try:
        config.set(key, wanted)
        saved = not callable(save) or save() is not False
    except Exception:  # noqa: BLE001 - a failed save may not start the scheduler
        logging.exception("保存定时任务开关失败")
        saved = False
    if not saved:
        try:
            if callable(restore):
                restore(key, previous, intent)
            else:
                config.set(key, previous)
        except Exception:  # noqa: BLE001 - never start after a failed save
            logging.exception("回退定时任务开关的内存值失败")
        return False
    service = service_provider()
    if service is not None:
        service.on_enabled_changed(wanted)
    return True


class TodoTickOwner(str, Enum):
    """待办 tick 的归属（**唯一真值**：谁在跑表只有这一个结论）。"""

    ABSENT = "absent"        # 没有待办服务（模块未激活 / 提醒关闭 / 尚未创建）
    TODO = "todo"            # 待办服务自己的 30s 表
    SCHEDULER = "scheduler"  # 调度器唯一 tick（``TodoSource`` 已挂上）


class SchedulerAssembly:
    """定时任务的装配面（``AppShell`` 的基类之一；调用顺序由 app.py 决定）。"""

    def assemble_scheduler(self) -> None:
        """在 ``AppShell.__init__`` 的字段区装配本族：紧跟待办提醒之后声明槽并按判据懒建。

        位置有意紧跟 ``TodoAssembly.assemble_todo``：调度器接管待办 tick 的前提是待办
        服务已经建好（v3 分支里这两段也是这个先后）。
        """
        # Personal Agent v3 定时任务调度器：进程级单例（多窗共用一个内核、一个 QTimer）。
        # 默认关闭（D15）：关着时不构造服务、不建 timer、零唤醒；开关在任务面板里。
        global _scheduler_app
        _scheduler_app = ref(self)
        self.scheduler_service = None
        self.scheduler_panel = None
        # 「谁的 tick」两件事分开记：`_pending_todo_source` 是**谁**（与总开关无关，
        # 关着也要记——否则面板里打开开关时无人可接管）；`_todo_tick_owner` 是**现在
        # 归谁**（只在 `_apply_todo_tick_state` 里写）。
        self._pending_todo_source = None
        self._todo_tick_owner = TodoTickOwner.ABSENT
        if self._scheduler_wanted():
            self._ensure_scheduler_service()

    # ------------------------------------------------------------ 观测（唯一真值）
    @property
    def todo_tick_owner(self) -> str:
        """当前由谁推进待办 tick：``"todo"`` / ``"scheduler"`` / ``"absent"``。"""
        return getattr(self, "_todo_tick_owner", TodoTickOwner.ABSENT).value

    # ------------------------------------------------------------ 功能门控（定时任务 v3）
    def _scheduler_wanted(self) -> bool:
        """要不要有调度器对象（D15：默认关；开关在任务面板里，不在设置页）。"""
        return bool(self.config.get("scheduler_enabled", False))

    def _scheduler_running(self) -> bool:
        """调度器是不是**真的在跑**（对象在 ≠ 表在跑；面板里勾上开关才 start）。"""
        service = getattr(self, "scheduler_service", None)
        return bool(service is not None and getattr(service, "started", False))

    def _ensure_scheduler_service(self):
        """懒创建调度器（进程级单例；关着时不构造、不建 QTimer、零唤醒）。"""
        if getattr(self, "scheduler_service", None) is None:
            from ..scheduler import runtime as scheduler_runtime

            service = scheduler_runtime.build_service(self)
            if service is not None:
                self.scheduler_service = service
                scheduler_runtime.set_service(service)
        return getattr(self, "scheduler_service", None)

    def _sync_scheduler_service(self) -> None:
        """按配置启停唯一内核；停表后保留写者结算已提交的工作。

        配置关闭走 ``scheduler_disabled`` 语义（与面板关闭同口）：等待返回的记忆
        occurrence 必须作废并盖戳，重新开启后不得复活；真正的退出仍由
        ``services/app_exit.py`` 以 ``app_exit`` 保留等待态跨重启。
        """
        if self._scheduler_wanted():
            service = self._ensure_scheduler_service()
            if service is not None:
                if not service.started:
                    service.start()
                else:
                    service.replan_now(catchup=True)
                    service.rearm()
        else:
            service = getattr(self, "scheduler_service", None)
            if service is not None:
                try:
                    service.stop(cause="scheduler_disabled")
                except Exception:  # noqa: BLE001 - 停止失败不许挡住交还
                    logging.exception("停止定时任务调度器失败")
        self._apply_todo_tick_state()

    # ------------------------------------------------------------ 待办 tick 归属
    def attach_todo_tick_source(self, todo_service) -> bool:
        """待办服务启动时来登记；返回 ``True`` =「别起你自己的 30s 表」。

        登记**不看总开关**：``_pending_todo_source`` 是"这是谁的 tick"的记忆，不是
        "是否已经接管"的标记。默认关启动的用户就是靠它，面板里打开开关之后才有人可
        接管（见 :meth:`_apply_todo_tick_state`）。

        返回值是**当下的结论**（真接管成功才算 ``True``），不是"以后会接管"的预测：
        预测型返回值会让待办服务停掉自己的表，而接管方还没把表排上——那正是"两套都
        停着"的形态。
        """
        if todo_service is not None:
            self._pending_todo_source = todo_service
        self._apply_todo_tick_state()
        return getattr(self, "_todo_tick_owner", TodoTickOwner.ABSENT) is TodoTickOwner.SCHEDULER

    def _todo_tick_desired(self) -> TodoTickOwner:
        """该由谁跑表：只读事实，不猜。

        事实只有两个：总开关要不要调度器（``_scheduler_wanted``）、调度器真的起来了
        没有（``_scheduler_running``）。再加一条实现期回退开关（``owns_todo_tick``，
        不是用户设置）。
        """
        if getattr(self, "_pending_todo_source", None) is None:
            return TodoTickOwner.ABSENT
        if not self._scheduler_wanted() or not self._scheduler_running():
            return TodoTickOwner.TODO
        from ..scheduler.todo_adapter import owns_todo_tick

        if not owns_todo_tick():
            return TodoTickOwner.TODO
        return TodoTickOwner.SCHEDULER

    def _apply_todo_tick_state(self) -> str:
        """把「该由谁跑表」落到现实，并记下**实际**归属。返回归属值。

        接管失败（`TodoSource` 体检/迁移不通过、服务拒绝）一律回退到待办自己的 30s
        表：``没有人 tick`` 比 ``两套都跑`` 更糟（v3 D1 的既有取舍）。

        ``absent``（没有登记的源）分支只做一件：**把调度器上残留的挂载摘掉**。它既
        不起待办的表（源已经退役，起表等于让一个关掉的提醒继续跑），也不碰
        ``_pending_todo_source``（那已经由调用方清掉或从来没设过）。
        """
        desired = self._todo_tick_desired()
        if desired is TodoTickOwner.SCHEDULER and self._attach_pending_todo_source():
            self._todo_tick_owner = TodoTickOwner.SCHEDULER
            return self._todo_tick_owner.value
        if desired is TodoTickOwner.ABSENT:
            self._detach_todo_source("todo_source_absent")
            self._todo_tick_owner = TodoTickOwner.ABSENT
            return self._todo_tick_owner.value
        self._release_todo_source()
        self._todo_tick_owner = TodoTickOwner.TODO
        return self._todo_tick_owner.value

    def _attach_pending_todo_source(self) -> bool:
        """把待办源挂到调度器上（状态机 SCHEDULER 分支的唯一动作）。

        成功 → 停掉待办自己的表（单一内核）；任何一步失败 → ``False`` 让状态机回退。
        `_pending_todo_source` **不清空**：它是"谁"的记忆，接管失败也要留着，否则下次
        重新打开开关又变成无源可接管。
        """
        todo_service = getattr(self, "_pending_todo_source", None)
        service = getattr(self, "scheduler_service", None)
        if todo_service is None or service is None:
            return False
        from ..scheduler.todo_adapter import TodoSource

        try:
            source = TodoSource(
                todo_service,
                scheduler=service,
                items_path=todo_service.store_path(),
            )
            if service.attach_todo_source(source):
                # 接管成功 = 待办自己的表必须停（单一内核）。接管这一步已经把表排到
                # 待办的下一次到点（`SchedulerService.attach_todo_source`），所以这里
                # 停掉它不会留下"没人醒"的窗口。
                stopper = getattr(todo_service, "stop", None)
                if callable(stopper):
                    stopper()
                return True
        except Exception:  # noqa: BLE001 - 接入失败回退旧行为，不许炸掉开关
            logging.exception("待办接入调度器失败，回退为独立 30s tick")
        return False

    def retire_todo_tick_source(self, todo_service=None) -> None:
        """待办服务**退役**（提醒被关掉 / 服务被释放）：这个源不再有效。

        与 :meth:`attach_todo_tick_source` 对称的**待办族声明面**：只有待办族知道"我这
        一族被关了"，调度器不该去读它的配置判据（那是第二个真值）。退役之后登记的源
        清空、状态机按事实落地（``absent``：摘源、不起任何表）——旧 `TodoSource` 攥着
        的对象与关之前的 `_prefs` 快照从此再也拿不到一拍，用户关掉待办提醒就真的不再
        收到提醒。

        `todo_service` 用来防错配：只有"退役的正是当前登记的那个对象"才清（面板开着
        时对象会被保留，重新开启时可能已经换成新对象）。不传则按"登记的源退役"处理。
        """
        source = getattr(self, "_pending_todo_source", None)
        if source is None:
            return
        if todo_service is not None and source is not todo_service:
            return
        self._pending_todo_source = None
        self._apply_todo_tick_state()

    def release_todo_tick(self) -> None:
        """交还请求：把「该由谁跑表」重新算一遍并按结论落地。

        它**不是**无条件的摘源——结论只由事实决定（总开关 + 调度器是否真在跑）。名字
        保留自上一批（那时的关闭路径从这里交还），现在关闭路径同样经过状态机，所以它
        与 `on_scheduler_toggled` / `_sync_scheduler_service` 是同一个口。
        """
        self._apply_todo_tick_state()

    def on_scheduler_toggled(self, enabled: bool) -> None:
        """调度器开关变了（服务侧的注入回调，`runtime.build_service(on_toggle=...)`）。

        两个方向都走同一个状态机，**`enabled` 参数刻意不参与判定**：开关的真值是配置
        （面板先落盘、再动内核），拿这个通知参数当第二个真值就是"两个布尔互相猜"。
        参数只为匹配注入点签名（`SchedulerService._notify_toggle` 传一个 bool）。
        """
        self._apply_todo_tick_state()

    def _release_todo_source(self) -> None:
        """把待办 tick 交还给它自己（否则提醒会静默停掉）。

        两件事一起做：①从服务上摘掉数据源（`detach_todo_source`），否则 timer 一恢复
        就变成两套表；②把待办自己的 30s 表起回来。
        `_pending_todo_source` **故意保留**：它不是"还挂着"的标记，而是"这是谁的 tick"
        的记忆——重新打开总开关时要靠它再接管一次。
        """
        self._detach_todo_source("scheduler_disabled")
        todo_service = getattr(self, "_pending_todo_source", None)
        if todo_service is not None:
            fallback = getattr(todo_service, "start_own_tick", None)
            if callable(fallback):
                fallback()

    def _detach_todo_source(self, reason: str) -> None:
        """只把数据源从调度器上摘掉（**不**碰待办自己的表）。"""
        service = getattr(self, "scheduler_service", None)
        detach = getattr(service, "detach_todo_source", None)
        if not callable(detach):
            return
        try:
            detach(str(reason or "scheduler_disabled"))
        except Exception:  # noqa: BLE001 - 摘源失败要留日志，但不挡住别的动作
            logging.exception("摘除待办数据源失败")

    def _on_suspend_changed(self, active: bool, reason: str = "") -> None:
        """锁屏/挂起/恢复（`session_watcher` 的回调是注入面，§2.3.4）。

        legacy 拓扑走本方法；overlay 拓扑由 ``OverlayShell._on_suspend_changed`` 转发到
        同一个服务实例（同一进程，直接调用不经信号）。
        """
        self._scheduler_suspended = bool(active)
        host = getattr(self, "_schedule_host_operations", None)
        if host is not None and active:
            host.withdraw("no_surface")
        service = getattr(self, "scheduler_service", None)
        if service is None:
            return
        try:
            service.on_presence_change(bool(active), str(reason or ""))
        except Exception:  # noqa: BLE001 - 在场变化处理失败不许炸掉会话事件
            logging.exception("定时任务在场变化处理失败")
