# -*- coding: utf-8 -*-
"""记忆服务的进程内绑定——`ChatMemory` 到底往哪写，由这一处决定。

## 为什么需要一层绑定

D5A 把记忆改成了 `pet-store` 里的独立事实域（三张表、单写者），产品侧的客户端是
`pet/chat/memory_client.py`，`ChatMemory` 多了一个 `service=` 关键字参数。但**谁在什么
时候把服务递进去**是个生命周期问题，不适合塞进十一个构造点各自回答：

- 引擎没起来（用户没开助手、二进制缺失、连接断了）时，这个进程没有服务可写；
- 服务不可用与"记忆是空的"是两件事（`memory_client` 的边界③），所以绑定层返回
  `None` 而不是一个总是报错的替身；
- 服务是**进程级**的（同一份记忆、同一个写者），不是每个窗口各开一个。

所以这里只做一件事：持有"怎么拿到服务"这一个函数。

## 默认值必须是"没有服务"

`current()` 在没有登记时返回 `None`，`ChatMemory` 于是走原来的文件模式——**行为与改造前
逐位相同**。这不是偷懒：一个进程里没有活着的引擎时，替它编一个服务就是编一份记忆。
反过来，登记了服务之后，十一个构造点就都按新契约走（scope 由服务端绑定、拒绝是一条
答复、跨角色共享）。

## 谁登记

`pet/assistant/harness_session.py` 在它真正持有一条可用连接时登记（那是产品里唯一
知道"引擎现在活着"的地方），连接失效时注销。绑定层自己不 spawn 引擎：聊天窗读一条
记忆不该顺手拉起一个子进程。

## 一条纪律

**不许**在绑定层缓存服务答案或记忆内容。服务判断"什么可见"（作用域裁决在权威侧），
绑定层缓一份就等于第二份真相；而缓一份"上次读到什么"会让用户改完记忆之后聊天窗还在
用旧的。`current()` 每次问一次工厂，工厂自己决定要不要复用连接。
"""
from __future__ import annotations

import logging
from typing import Any, Callable, Optional

log = logging.getLogger(__name__)

#: 返回"能用的记忆服务或 None"的函数。`None` = 本进程没有服务。
_Provider = Callable[[], Optional[Any]]

_provider: Optional[_Provider] = None


def use_provider(provider: Optional[_Provider]) -> None:
    """登记（或撤销）本进程怎么拿记忆服务。

    传 `None` 是"这个进程不再服务记忆"，之后 `current()` 立刻回到文件模式。撤销必须
    立即生效：引擎断了还继续递服务，就是把每次记忆写入变成一个必然失败的调用。
    """
    global _provider
    _provider = provider


def current() -> Optional[Any]:
    """本进程此刻能用的记忆服务，或者 `None`。

    工厂自己抛异常时按"没有服务"处理并记一行日志——记忆不可用不能让聊天窗报错，
    但也不能假装写成功：`ChatMemory` 在 `service is None` 时走文件模式，那条路径本身
    就是可用的、且与改造前一致。
    """
    provider = _provider
    if provider is None:
        return None
    try:
        service = provider()
    except Exception as exc:  # noqa: BLE001 - 拿不到服务不等于记忆出错
        log.warning("memory service provider failed; falling back to the file path: %s", exc)
        return None
    return service if service is not None else None


def persona_scope(character_id: Any) -> str:
    """把一个角色 id 变成记忆的 persona 作用域 id。

    空/缺省就是 `""`（= 不按角色收窄），**不**编一个占位身份：拿一个不存在的 persona
    id 去查记忆，答案永远是"没有"，而那就是一次假的空结果。
    """
    return str(character_id or "").strip()
