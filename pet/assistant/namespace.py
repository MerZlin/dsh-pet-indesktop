# -*- coding: utf-8 -*-
"""助手命名空间（S0）：唯一字符串 + 保留角色 id 判据。

**为什么助手要用一个"伪角色 id"当命名空间**（设计稿 §4.1/§4.7）：助手的一切按
`character_id` 索引的东西——会话目录、`memory.json`、`.dream/`、审计行的
`character` 字段、定时任务的 `character` 归属、时间线的会话反查目录——都已经
按这一个参数工作。用保留字符串 `assistant` 就能换到独立目录，**零改动既有存储
代码**；代价是这个目录会出现在 `sessions[-<instance>]/` 下，因此必须同时落四道
防线（安装期拒绝 / 发现期跳过 / 常量与 AST 守卫 / sessions 根不全局枚举）。

**核心侧为什么还各有一份**（`pet/catalog.py` 的 `ASSISTANT_NAMESPACE` /
`RESERVED_CHARACTER_IDS`）：依赖方向是"助手可以 import 核心，核心不许 import 助手"
（设计稿 §2.3）。no-chat 变体把 `pet.chat` 与 `pet.assistant` **一起**排除，核心模块
一旦反向 import 本模块，那些变体里连角色安装都会崩。两份由
`tests/test_assistant_namespace.py::test_core_and_assistant_reserved_sets_do_not_drift`
钉住逐元素相等。
"""

from __future__ import annotations

#: 助手命名空间字符串——**全仓唯一来源**。除 `pet/catalog.py` 的保留集外，
#: 任何模块引用它都必须经本常量（AST 守卫见 `tests/test_assistant_guards.py`）。
ASSISTANT_NAMESPACE = "assistant"

#: 保留字符 id：合法路径组件、但不是"角色"。目前只有助手命名空间一个。
RESERVED_CHARACTER_IDS = frozenset({ASSISTANT_NAMESPACE})


def is_reserved_character_id(value) -> bool:
    """这个 id 是不是保留命名空间（不可作为角色安装/切换/被发现）。"""
    return str(value or "") in RESERVED_CHARACTER_IDS
