# -*- coding: utf-8 -*-
"""聊天子系统入口：模型、服务与提供方。

**顶层零重量级 import（2026-10-30，助手启动卡顿第一刀）**：这个包以前在
``__init__`` 里直接 ``from .service import ChatService``，于是任何一句
``import pet.chat``（哪怕只要 ``agent_progress`` 这类叶子）都会把
``service → providers → agent_tools → urllib/ssl/certifi`` 整条链拉起来。
改成 PEP 562 模块级 ``__getattr__`` 之后，名字在**首次访问**时才加载：

* ``from pet.chat import ChatService`` —— ``_handle_fromlist`` 会走到
  ``__getattr__``，与以前等价（仍是同一个类对象）；
* ``pet.chat.ChatMessage`` 这类属性访问同理；
* ``from pet.chat import models`` / ``pet.chat.models`` 子模块写法不受影响
  （import 系统自己负责子模块）。

不要为了"省一行"把 ``.models`` / ``.service`` 加回顶层：``pet/chat/module.toml``
声明的 ``entry`` 是 ``pet.chat``，启动早期只做存在性检查、不 import，但一旦有人
``import pet.chat`` 就白付这 240 ms 级的账（实测见
``docs/PR-REPORT-STARTUP-IMPORT-2026-10-30.md``）。
"""

from __future__ import annotations

import importlib
from typing import Any

__all__ = ["ChatService", "ChatMessage", "ChatSession", "ChatSettings", "ProviderConfig"]

#: 名字 → 提供它的子模块。加载成功后写回 ``globals()``，之后按普通属性查表。
_LAZY_ATTRS: dict[str, str] = {
    "ChatMessage": ".models",
    "ChatSession": ".models",
    "ChatSettings": ".models",
    "ProviderConfig": ".models",
    "ChatService": ".service",
}


def __getattr__(name: str) -> Any:
    """PEP 562：首次访问才 import 提供该名字的子模块。"""
    module_name = _LAZY_ATTRS.get(name)
    if module_name is not None:
        value = getattr(importlib.import_module(module_name, __name__), name)
        globals()[name] = value  # 缓存：后续访问不再进这里
        return value
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))
