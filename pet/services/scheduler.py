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
- ``_sync_scheduler_service()``：按判据启停；关闭时停内核、交还待办 tick、清 runtime
  单例（面板还开着则保留对象）；
- ``attach_todo_tick_source()`` / ``_attach_pending_todo_source()`` /
  ``_release_todo_source()``：待办 tick 的**接管与交还**（v3 D1 单一内核）。接管失败
  一律回退旧行为（``TodoReminderService.start_own_tick``），因为"没人 tick"比"两套都跑"
  更糟；
- ``_on_suspend_changed()``：锁屏/挂起/恢复注入面（``session_watcher`` 的
  ``on_suspend_change``，legacy 拓扑走这里；overlay 由 ``OverlayShell`` 直接转发到
  同一个服务实例）。

**为什么归它**：这些判据全部只读 ``scheduler_enabled`` 与 ``scheduler_service`` 自身，
动作对象也只有 ``scheduler_service`` / ``scheduler_panel`` 两个槽。待办 tick 接管与
在场转发是**调度器对外部世界的两条唯一接口**，跟着调度器走才不会出现"服务停了、tick
没交还"或"锁屏没人通知内核"。

**没有动到的部分**：``open_scheduler_panel`` / ``_scheduler_panel_finished`` 留在
``app.py``（面板是用户命令面，与 ``open_todo_panel`` 同口径）。

**语义来源**：方法体逐字节搬自 v3 分支 ``pet/app.py``（内联形态），``self`` 仍是宿主
``AppShell``；唯一差异是体内相对 import 深度 +1（``..scheduler``）。
"""
from __future__ import annotations

import logging


class SchedulerAssembly:
    """定时任务的装配面（``AppShell`` 的基类之一；调用顺序由 app.py 决定）。"""

    def assemble_scheduler(self) -> None:
        """在 ``AppShell.__init__`` 的字段区装配本族：紧跟待办提醒之后声明槽并按判据懒建。

        位置有意紧跟 ``TodoAssembly.assemble_todo``：调度器接管待办 tick 的前提是待办
        服务已经建好（v3 分支里这两段也是这个先后）。
        """
        # Personal Agent v3 定时任务调度器：进程级单例（多窗共用一个内核、一个 QTimer）。
        # 默认关闭（D15）：关着时不构造服务、不建 timer、零唤醒；开关在任务面板里。
        self.scheduler_service = None
        self.scheduler_panel = None
        if self._scheduler_wanted():
            self._ensure_scheduler_service()

    # ------------------------------------------------------------ 功能门控（定时任务 v3）
    def _scheduler_wanted(self) -> bool:
        """要不要有调度器对象（D15：默认关；开关在任务面板里，不在设置页）。"""
        return bool(self.config.get("scheduler_enabled", False))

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
        """按配置启停调度器；关闭且无面板打开时释放对象并交还待办 tick。"""
        if self._scheduler_wanted():
            service = self._ensure_scheduler_service()
            if service is None:
                return
            if not service.started:
                service.start()
            else:
                service.replan_now(catchup=True)
                service.rearm()
            self._attach_pending_todo_source()
        elif getattr(self, "scheduler_service", None) is not None:
            service = self.scheduler_service
            try:
                service.stop(cause="app_exit")
            except Exception:
                logging.exception("停止定时任务调度器失败")
            self.release_todo_tick()
            if getattr(self, "scheduler_panel", None) is None:
                from ..scheduler import runtime as scheduler_runtime

                scheduler_runtime.clear_service()
                self.scheduler_service = None

    def attach_todo_tick_source(self, todo_service) -> bool:
        """调度器接管待办 tick（v3 D1 单一内核）。返回 True = 别再起本服务 30s 表。

        判定只依赖"调度器被要求运行"这一个事实：接管失败的兜底在
        `_attach_pending_todo_source` 里（会重新把 30s 表起回来，宁可停在旧行为）。
        """
        if not self._scheduler_wanted():
            return False
        from ..scheduler.todo_adapter import owns_todo_tick

        if not owns_todo_tick():
            return False
        self._pending_todo_source = todo_service
        service = getattr(self, "scheduler_service", None)
        if service is not None and service.started:
            self._attach_pending_todo_source()
        return True

    def _attach_pending_todo_source(self) -> None:
        todo_service = getattr(self, "_pending_todo_source", None)
        service = getattr(self, "scheduler_service", None)
        if todo_service is None or service is None:
            return
        from ..scheduler.todo_adapter import TodoSource

        try:
            source = TodoSource(
                todo_service,
                scheduler=service,
                items_path=todo_service.store_path(),
            )
            if service.attach_todo_source(source):
                # 接管成功 = 待办自己的表必须停（单一内核）。重新打开总开关时会走到
                # 这里，而那时它那张 30s 表正被别人起回来。
                stopper = getattr(todo_service, "stop", None)
                if callable(stopper):
                    stopper()
                return
        except Exception:
            logging.exception("待办接入调度器失败，回退为独立 30s tick")
        # 兜底：停在旧行为（比"两套都不跑"安全）。
        fallback = getattr(todo_service, "start_own_tick", None)
        if callable(fallback):
            fallback()
        self._pending_todo_source = None

    def release_todo_tick(self) -> None:
        """关闭路径的唯一交还口：`_sync_scheduler_service` 与面板关开关都走这里。

        面板只调 `service.on_enabled_changed(False)`（它只该知道调度器自己），所以本
        方法作为回调注入给服务（`runtime.build_service` 的 `on_toggle`）——不是等人
        记得手调的口令。
        """
        self._release_todo_source()

    def on_scheduler_toggled(self, enabled: bool) -> None:
        """调度器开关变了（服务侧的注入回调，`runtime.build_service(on_toggle=...)`）。

        两个方向都要管：只交还不管接管，用户再把开关打开时就变成两套表。
        """
        if bool(enabled):
            self._attach_pending_todo_source()
        else:
            self._release_todo_source()

    def _release_todo_source(self) -> None:
        """调度器停下时把待办 tick 交还给它自己（否则提醒会静默停掉）。

        两件事一起做：①从服务上摘掉数据源（`detach_todo_source`），否则 timer 一恢复
        就变成两套表；②把待办自己的 30s 表起回来。
        `_pending_todo_source` **故意保留**：它不是"还挂着"的标记，而是"这是谁的 tick"
        的记忆——重新打开总开关时要靠它再接管一次。
        """
        todo_service = getattr(self, "_pending_todo_source", None)
        service = getattr(self, "scheduler_service", None)
        detach = getattr(service, "detach_todo_source", None)
        if callable(detach):
            try:
                detach("scheduler_disabled")
            except Exception:
                logging.exception("摘除待办数据源失败（待办仍会自己跑表）")
        if todo_service is not None:
            fallback = getattr(todo_service, "start_own_tick", None)
            if callable(fallback):
                fallback()

    def _on_suspend_changed(self, active: bool, reason: str = "") -> None:
        """锁屏/挂起/恢复（`session_watcher` 的回调是注入面，§2.3.4）。

        legacy 拓扑走本方法；overlay 拓扑由 `OverlayShell._on_suspend_changed` 转发到
        同一个服务实例（同一进程，直接调用不经信号）。
        """
        service = getattr(self, "scheduler_service", None)
        if service is None:
            return
        try:
            service.on_presence_change(bool(active), str(reason or ""))
        except Exception:
            logging.exception("定时任务在场变化处理失败")
