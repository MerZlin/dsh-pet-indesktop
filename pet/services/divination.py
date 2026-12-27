# -*- coding: utf-8 -*-
"""每日一签（``divination`` 功能模块）的服务装配族。

4.5.0 C 线第一刀：从 ``pet/app.py`` 的 ``AppShell`` 迁出。

**这块职责现在归这里**：

- ``_ensure_divination_service()``：唯一构造点（构造即 ``apply_config()``，顺手提交
  当天的语音预合成）；
- ``_sync_divination_service()``：按「模块闸 ∧ 行为开关」建/停；停用必须显式
  ``shutdown()``（服务持有跨天定时器，丢对象定时器还在，且代次 +1 作废已投递闭包）；
- ``_divination_speak_wanted()``：抽签语音是否要占用进程级音频通道。

**为什么归它**：抽签服务的寿命判据与构造/收口动作是同一件事的两面——尤其是
``shutdown()`` 的代次语义，拆到调用方去写就是"看起来删了、定时器还在"的经典漏洞。

**没有装配钩子（``assemble_*``）的原因**：抽签服务**没有启动槽**——``AppShell.__init__``
里不声明 ``divination_service``，靠 ``getattr(self, "divination_service", None)`` 判
「未建」，第一次 ``_sync_divination_service()``（``start()`` 里）或菜单「抽支签」时
才建。为不改这条既有语义，本刀不在 ``__init__`` 里补槽（补槽本身就是行为变化）。

**零行为变化**：方法体逐字节搬自 ``pet/app.py``，``self`` 仍是宿主 ``AppShell``；
唯一差异是个别方法体内相对 import 深度 +1。
"""
from __future__ import annotations

from .. import feature_activation as feature_activation_mod


class DivinationAssembly:
    """每日一签的装配面（``AppShell`` 的基类之一；调用顺序由 app.py 决定）。"""

    #: 进程级音频通道的登记（求值次序 40，与拆分前 ``_chime_wanted`` 的 ``or`` 链
    #: 逐位一致）：抽签语音要不要念，由本族的判据自己申报，通道不点名本族。
    CHIME_SPEAK_PREDICATES = ((40, "_divination_speak_wanted"),)

    def _divination_speak_wanted(self) -> bool:
        """抽签语音播报是否开启——它同样复用报时服务的音频通道。

        与节日语音同族：通道随报时开关一起被释放时，抽签语音就变成"有气泡没声音"。
        判定走抽签自己的配置清洗（`normalize_divination_config`，非法值回落默认），
        与抽签服务读的同一处实现，不另立第二份真值。

        模块未激活时同样返回 False：服务对象已被停掉/不建，再让 speak 键把共用
        音频通道留住就是"模块关了、声音通道还开着"。
        """
        if not feature_activation_mod.is_active("divination"):
            return False
        from ..divination import normalize_divination_config

        cfg = normalize_divination_config(self.config)
        return bool(cfg["enabled"] and cfg["speak"])

    # ------------------------------------------------------------ 每日一签（互动 · 趣味）
    def _ensure_divination_service(self):
        """懒创建抽签服务（纯逻辑 + 无定时器，创建很轻，但仍按开关懒建）。"""
        if getattr(self, "divination_service", None) is None:
            from ..divination.service import DivinationService

            self.divination_service = DivinationService(self)
            # 建好就刷一次配置：`apply_config()` 会顺手把今天的语音预合成提交掉，
            # 免得"服务建了但没人调 apply_config"时预热被漏掉。
            self.divination_service.apply_config()
        return self.divination_service

    def _sync_divination_service(self) -> None:
        """按开关同步抽签服务：关掉就释放，不留常驻对象。"""
        from ..divination import normalize_divination_config

        # 模块闸与行为开关合成一个判据：未激活时不建服务（不装 10 分钟跨天定时器、
        # 不提交预合成/重试链）；已在跑的走下面的 else 分支显式 shutdown()。
        if feature_activation_mod.is_active("divination") and normalize_divination_config(
            self.config
        )["enabled"]:
            self._ensure_divination_service().apply_config()
        elif getattr(self, "divination_service", None) is not None:
            # 停用要**显式收口**：服务持有跨天定时器，直接丢对象定时器还会留着。
            # shutdown() 同时把代次 +1，已投递的揭签/预热重试闭包整条作废。
            self.divination_service.shutdown()
            self.divination_service = None
