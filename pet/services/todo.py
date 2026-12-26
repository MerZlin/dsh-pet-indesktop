# -*- coding: utf-8 -*-
"""待办提醒（``todo`` 功能模块）的服务装配族。

4.5.0 C 线第一刀：从 ``pet/app.py`` 的 ``AppShell`` 迁出。

**这块职责现在归这里** —— 「待办提醒服务要不要存在、何时建、何时停、面板还开着
时对象能不能释放」整条判据链：

- ``_todo_wanted()``：唯一判据（``todo`` 模块闸 ∧ ``todo_reminder_enabled``）；
- ``_ensure_todo_service()``：唯一构造点（懒建）；
- ``_sync_todo_service()``：按判据启停 / 释放（面板还开着则保留对象）；
- ``_todo_speak_wanted()``：待办语音播报是否要占用进程级音频通道。

**为什么归它**：三条判据读的都是 ``todo`` 模块自己的配置键与模块闸，动作对象也
只有 ``todo_service`` / ``todo_panel`` 两个槽。「模块关了会不会还有 30s 定时器在
跑」这类问题，拆开后只有一个文件要看。``_todo_speak_wanted`` 也留在这里：**要不要
念出来是待办的事**，音频通道只是执行面（通道判据在 ``pet/services/voice.py`` 汇总）。

**零行为变化**：方法体逐字节搬自 ``pet/app.py``（原 ``AppShell`` 上同名方法），
``self`` 仍是宿主 ``AppShell``（本模块作为基类挂上去），实现一行未改，也没有任何
import 深度调整——本族的构造点用的全是模块级 import。
"""
from __future__ import annotations

import logging

from .. import feature_activation as feature_activation_mod
from ..todo.reminder import TodoReminderService


class TodoAssembly:
    """待办提醒的装配面（``AppShell`` 的基类之一；调用顺序由 app.py 决定）。"""

    #: 进程级音频通道的登记（求值次序 50，与拆分前 ``_chime_wanted`` 的 ``or`` 链
    #: 逐位一致）：待办语音播报要不要念，由本族的判据自己申报。
    CHIME_SPEAK_PREDICATES = ((50, "_todo_speak_wanted"),)

    def assemble_todo(self) -> None:
        """在 ``AppShell.__init__`` 的字段区装配本族：先声明两个槽，再按判据懒建。

        调用点留在 ``network_info_dialog`` 槽之后，与拆分前 ``__init__`` 里服务
        对象的构造顺序逐行一致。
        """
        # 待办提醒：进程级单例（多窗共用一个调度器，避免每窗一个定时器重复通知），
        # Phase 1 门控：默认懒创建——配置关闭时不构造、不跑 30s 定时器；关闭且
        # 无面板打开时释放。win 引用在服务 tick 时经本类 win 属性动态读主窗，
        # 角色热切换重建窗口后无需重绑（PR72 上游版挂 PetApp；本分支归 AppShell）。
        self.todo_service = None
        self.todo_panel = None
        if self._todo_wanted():
            self._ensure_todo_service()

    # ------------------------------------------------------------ 功能门控（待办提醒）
    def _todo_wanted(self) -> bool:
        # 模块闸在行为开关之上：todo 模块未激活时连总开关都不看。本方法是
        # 「要不要有服务对象」的唯一判据（构造、启动同步、设置保存、外部变更
        # 全部经过它），返回 False 即不建服务、不起 30s tick。
        if not feature_activation_mod.is_active("todo"):
            return False
        return bool(self.config.get("todo_reminder_enabled", True))

    def _ensure_todo_service(self):
        """懒创建待办提醒服务（仅在使用待办/打开面板时创建）。"""
        if getattr(self, "todo_service", None) is None:
            self.todo_service = TodoReminderService(self)
        return self.todo_service

    def _sync_todo_service(self) -> None:
        """按配置启停待办提醒服务；关闭且无面板打开时释放服务对象。"""
        if self._todo_wanted():
            service = self._ensure_todo_service()
            timer = getattr(service, "_timer", None)
            if timer is not None and callable(getattr(timer, "isActive", None)) and timer.isActive():
                # 已在运行：设置保存只刷新偏好/条目，不重置 30s tick。
                service.apply_config()
            elif callable(getattr(service, "start", None)):
                service.start()
        elif getattr(self, "todo_service", None) is not None:
            released = self.todo_service
            try:
                released.stop()
            except Exception:
                logging.exception("停止待办提醒服务失败")
            # 退役要**由本族声明**（`attach_todo_tick_source` 的反方向）：调度器只知道
            # "我挂着一个 TodoSource"，它读不出"待办提醒被关了"——不通知就会拿着旧的
            # 条目副本与关之前的 `_prefs` 快照继续发提醒（面板开着、对象被保留时连
            # "是不是同一个对象"都判不出来）。顺序在 `stop()` 之后：先停表再摘源，
            # 中间不留给两套 tick 同时推进的窗口。
            # 快照本身也要跟着关：摘源只管调度器那一侧，对象还可能被面板保活，而任何
            # 迟到的一拍（排队中的 timeout、回退路径起的表）读的都是 `_prefs`。留着
            # 关之前的 `enabled=True`，那一拍就会照旧推进条目、照旧发提醒——正是本条
            # 退役要消灭的"旧快照"。重读配置（唯一真值）比另记一个标志少一份真相。
            refresh = getattr(released, "apply_config", None)
            if callable(refresh):
                try:
                    refresh()
                except Exception:
                    logging.exception("退役后刷新待办提醒偏好失败")
            retire = getattr(self, "retire_todo_tick_source", None)
            if callable(retire):
                try:
                    retire(released)
                except Exception:
                    logging.exception("通知调度器「待办源已退役」失败")
            # 面板持有 app 引用并动态读取 todo_service；面板还开着时保留对象。
            if getattr(self, "todo_panel", None) is None:
                self.todo_service = None

    def _todo_speak_wanted(self) -> bool:
        """待办语音播报是否开启——它同样复用报时服务的音频通道。

        与节日语音同族：通道随报时开关一起被释放时，待办提醒就变成"有气泡没声音"
        （开关能存、点了没声的死开关）。总开关关掉时待办服务自己也不跑，故两者都要。
        模块未激活同样算"不要"——否则模块停用后光凭一个 speak 键就能把
        VoiceChimeService（20s tick + edge-tts 线程）拉起来（`_todo_wanted` 已含模块闸）。
        """
        return bool(
            self._todo_wanted()
            and self.config.get("todo_reminder_speak", False)
        )
