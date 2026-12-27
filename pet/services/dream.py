# -*- coding: utf-8 -*-
"""记忆 dream 整理调度器（``chat`` 功能模块的驻留线程）的装配族。

4.5.0 C 线第一刀：从 ``pet/app.py`` 的 ``AppShell`` 迁出。

**这块职责现在归这里**：「这个进程要不要有一个 dream 整理 daemon 线程，以及它
怎么接上聊天记忆的读写面」。门控在**构造之前**（chat 模块未激活 / 纯桌宠构建 →
一个线程都不起），定时闸门（``chat_memory_dream_enabled``，默认关）在 ``should_run``
内部判，所以默认配置下即使线程在也不会改写用户数据。

**为什么归它**：调度器的四个注入面（``memory_path_of`` / ``run_once`` /
``any_inflight`` / ``is_extracting``）全是聊天记忆的内部实现，``pet.chat`` 的四个
子模块在这里被同时需要；散在 app.py 里时，纯桌宠构建那条 ``ImportError`` 兜底读
起来像在给 app.py 做特例。

**``assemble_dream()`` 只声明槽**：真正的装配在 ``_start_dream_scheduler()``，由
``AppShell.__init__`` 末尾（``_shared`` 就绪之后）调用——两段分开保留了拆分前
「槽先声明、线程后启动」的时序。

**零行为变化**：方法体逐字节搬自 ``pet/app.py``，``self`` 仍是宿主 ``AppShell``；
唯一差异是 ``_start_dream_scheduler`` 体内五个相对 import 的深度 +1。
"""
from __future__ import annotations


class DreamAssembly:
    """dream 整理调度器的装配面（``AppShell`` 的基类之一）。"""

    def assemble_dream(self) -> None:
        """声明调度器槽（``None`` = 未装配）；线程由 ``_start_dream_scheduler`` 起。"""
        #: dream 整理调度器（SPEC-v2c-dream §6.4）：`None` = 未装配（chat 未激活 /
        #: 纯桌宠构建）。它只承载一个常驻 daemon 线程，退出时在
        #: ``_flush_chat_memory_hits`` 同一处 stop。
        self._dream_scheduler = None

    # ------------------------------------------------------------ dream 整理
    def _start_dream_scheduler(self) -> "object | None":
        """装配 dream 整理调度器（SPEC-v2c-dream §6.4）：一个常驻 daemon 线程。

        门控在**构造之前**（AGENTS：inactive 模块的服务不构造）：chat 功能未激活
        或本进程不启用聊天时不建调度器，也就没有线程、没有定时唤醒。
        定时闸门（``chat_memory_dream_enabled``，默认**关**）在
        ``should_run`` 内部判，所以默认配置下即使线程在，也不会自动改写用户数据。
        """
        if not getattr(self.instance, "enable_chat", False):
            return None
        try:
            from .. import feature_activation as _fa
            from ..chat import memory as chat_memory
            from ..chat import memory_dream as dream
        except ImportError:            # 纯桌宠构建没有 chat 模块
            return None
        if not _fa.is_active("chat"):
            return None
        config = self.instance.config

        def _memory_path():
            character = str(config.get("character") or "")
            return chat_memory.memory_path(
                config.dir, getattr(config, "instance_id", ""), character)

        from ..chat import memory_binding

        def _run_once(*, path, now, trigger):
            mem = chat_memory.ChatMemory(
                path,
                service=memory_binding.current(),
                persona_id=memory_binding.persona_scope(
                    config.get("character") or ""),
            )
            return dream.run_once(mem, config=config, now=now, trigger=trigger)

        def _any_inflight():
            from ..chat.service import any_inflight
            return any_inflight()

        def _is_extracting(path):
            from ..chat.memory_extract import is_extracting
            return is_extracting(path)

        scheduler = dream.DreamScheduler(
            config=config,
            memory_path_of=_memory_path,
            run_once=_run_once,
            any_inflight=_any_inflight,
            is_extracting=_is_extracting,
        )
        self._dream_scheduler = scheduler
        scheduler.start()
        return scheduler
