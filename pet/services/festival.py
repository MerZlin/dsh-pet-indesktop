# -*- coding: utf-8 -*-
"""节日提醒（``festival`` 功能模块）的服务装配族。

4.5.0 C 线第一刀：从 ``pet/app.py`` 的 ``AppShell`` 迁出。

**这块职责现在归这里**：

- ``_festival_wanted()``：唯一判据（``festival`` 模块闸 ∧
  ``festival_reminder_enabled``，总开关默认**关**——主动打扰型功能）；
- ``_ensure_festival_service()``：唯一构造点，import 收在构造点内；
- ``_sync_festival_service()``：启停 / 释放，并在末尾连带通知报时音频通道
  （节日语音走的是同一条通道，关掉后通道该不该释放由它决定）；
- ``_festival_speak_wanted()``：节日语音是否要占用音频通道；
- ``_chime_should_yield()``：报时到点前问「本分钟让不让位」的唯一实现（第二刀
  从语音族搬回本族：只有节日提醒知道这一分钟的答案）。

**为什么归它**：节日提醒的判据、构造点、30s tick 与「今日节日」手动触发用的服务
对象全在这里；``pet.festival.service`` 连带五份文案表实测 2.95MB
（tools/import_cost.py），「默认关着就不该常驻」这条约束只有构造点与判据同处一个
文件时才守得住。

**与报时通道的两处交界**（第二刀按职责收口，见 ``pet/services/chime_consumers.py``）：

1. 本族的 speak 判据在类上登记为 ``CHIME_SPEAK_PREDICATES``——「节日语音要占通道」
   是节日的事，通道只做并集；
2. ``_sync_festival_service`` 末尾经 ``_chime_consumers_changed()`` 告诉通道「使用者
   变了」；起/停通道、连带走回复朗读器的顺序仍只有通道那一份实现。**同步调用保留**：
   保存设置后立刻收敛依赖它当场生效，本刀不把它改成排队或回推。

**零行为变化**：方法体逐字节搬自 ``pet/app.py``（``_chime_should_yield`` 搬自
``pet/services/voice.py``，逐字同一实现），``self`` 仍是宿主 ``AppShell``；
唯一差异是个别方法体内相对 import 深度 +1。
"""
from __future__ import annotations

import logging

from .. import feature_activation as feature_activation_mod


class FestivalAssembly:
    """节日提醒的装配面（``AppShell`` 的基类之一；调用顺序由 app.py 决定）。"""

    #: 进程级音频通道的登记：本族的 speak 判据（求值次序 20，与拆分前
    #: ``_chime_wanted`` 的 ``or`` 链逐位一致）＋让位钩子。只有节日提醒知道
    #: 「这一分钟要不要说话」，所以让位判据也归本族，通道只负责注入。
    CHIME_SPEAK_PREDICATES = ((20, "_festival_speak_wanted"),)
    CHIME_YIELD_HOOK = "_chime_should_yield"

    def assemble_festival(self) -> None:
        """在 ``AppShell.__init__`` 的字段区装配本族：声明槽 + 按判据懒建。"""
        # 节日提醒：进程级单例（多窗共用调度器）。**默认关闭** → 不创建服务；
        # 由用户在设置里开启后 _sync_festival_service 才创建并跑 30s tick。
        self.festival_service = None
        if self._festival_wanted():
            self._ensure_festival_service()

    # -------------------------------------------------- 功能门控（节日语音：复用报时通道）
    def _festival_speak_wanted(self) -> bool:
        """节日语音是否开启——它复用报时服务的音频通道，因此会连带影响通道生命周期。

        总开关与模块闸都走 ``_festival_wanted``（模块未激活即"不要声音"），
        否则模块停用后光凭 speak 键就能把报时服务拉起来。
        """
        return bool(
            self._festival_wanted()
            and self.config.get("festival_reminder_speak", False)
        )

    # ------------------------------------------------------------ 功能门控（节日提醒）
    def _festival_wanted(self) -> bool:
        # 模块闸在行为开关之上：festival 模块未激活时连总开关都不看。
        # 本方法是「要不要有服务对象」的唯一判据（构造、启动同步、设置保存、
        # 外部变更全部经过它）；返回 False 既不建服务、也不跑 30s tick 与启动补提醒。
        if not feature_activation_mod.is_active("festival"):
            return False
        # 总开关默认关闭：主动打扰型功能，升级后不应突然冒出来。
        return bool(self.config.get("festival_reminder_enabled", False))

    def _ensure_festival_service(self):
        """懒创建节日提醒服务（仅在开启提醒/手动触发时创建）。

        pet.festival.service 连带 festival/calendar/data 与
        五份节日文案表，实测 2.95MB Python 堆（tools/import_cost.py）。总开关
        默认关闭（主动打扰型功能），关闭时整套文案表都不该常驻——import 收到
        构造点，开启/试听时按需付一次。
        """
        if getattr(self, "festival_service", None) is None:
            from ..festival.service import FestivalReminderService

            self.festival_service = FestivalReminderService(self)
        return self.festival_service

    def _sync_festival_service(self) -> None:
        """按配置启停节日提醒服务；关闭时释放服务对象。"""
        if self._festival_wanted():
            service = self._ensure_festival_service()
            if service.is_running():
                # 已在运行：设置保存只刷新配置，不重置 tick。
                service.apply_config()
            else:
                service.start()
        elif getattr(self, "festival_service", None) is not None:
            try:
                self.festival_service.stop()
            except Exception:
                logging.exception("停止节日提醒服务失败")
            self.festival_service = None
        # 节日语音复用报时服务的音频通道：本开关变化会改变"通道是否需要存在"，
        # 故必须连带通知通道侧重同步生命周期（关掉节日语音后若报时也关，通道应释放）。
        # 本族只陈述「使用者变了」；起/停通道与释放回复朗读器的顺序归通道自己。
        self._chime_consumers_changed()

    def _chime_should_yield(self, chime_slot: str) -> bool:
        """报时让位判定（注入到 ``VoiceChimeService.yield_slot``）。

        第二刀从语音族搬回本族：答案只取决于节日提醒自己的状态（今日是否节日、
        本分钟是否是设定点、``festival_reminder_speak`` 是否开），通道侧不再需要
        反向读 ``festival_service``。服务没建（总开关关着 / 模块未激活）就是
        「不让位」——报时照常。
        """
        service = getattr(self, "festival_service", None)
        if service is None:
            return False
        return service.should_speak_at(chime_slot)
