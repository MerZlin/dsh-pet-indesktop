# -*- coding: utf-8 -*-
"""助手的会话 / 记忆视图（S1）：薄封装，**不新造写盘通道**。

形状（设计稿 §4.2）：助手的一切落在 `sessions[-<instance>]/assistant/`——
会话 `<session_id>.json` + sidecar `.meta`、记忆 `memory.json`、dream 旁路 `.dream/`。
达到这一点不需要改 `SessionStore` / `memory_path`：它们本来就只按
`character_id` 一个参数决定目录，助手用保留 id 当这个参数即可（§4.1 有实测输出）。

三条纪律：

- 写盘只走 `SessionStore.save` / `append_messages` / `save_absorbing` 与 `ChatMemory`
  （同一把 io 锁、同一个异步 writer、"拒绝可观测"语义），本模块不自己 open 文件；
- **不迁移角色记忆**：角色的 `memory.json` 不被复制、不被引用、不被软链接；
- 本模块是唯一知道"助手 = 哪个 character_id"的地方，其它模块只调这里的函数。
"""

from __future__ import annotations

from pathlib import Path

from ..chat.memory import ChatMemory, memory_path
from ..chat.models import ChatSession
from ..chat.session_store import SessionStore
from .namespace import ASSISTANT_NAMESPACE


def character_id() -> str:
    """助手在存储层的身份（= 保留命名空间）。"""
    return ASSISTANT_NAMESPACE


def _instance_id(config) -> str:
    """实例隔离后缀与会话层同一口径（`slot-0`/空 = 不带后缀）。"""
    return str(getattr(config, "instance_id", "") or "")


def store(config) -> SessionStore:
    """助手的会话库视图（根 = `sessions[-<instance>]`，与聊天同一套实现）。"""
    return SessionStore(str(getattr(config, "dir", "")), _instance_id(config))


def memory_path_for(config) -> Path:
    """助手记忆文件：`sessions[-<instance>]/assistant/memory.json`。"""
    return memory_path(str(getattr(config, "dir", "")), _instance_id(config), ASSISTANT_NAMESPACE)


def memory(config) -> ChatMemory:
    """助手记忆（四层 + 凭据闸 + 三锁，全部复用 `ChatMemory`）。"""
    return ChatMemory(memory_path_for(config))


def session_path(config, session_id: str) -> Path:
    """某条助手会话的落盘路径（与 `SessionStore._path` 同公式，不调私有方法）。"""
    return store(config).root / ASSISTANT_NAMESPACE / f"{session_id}.json"


def session_dir(config) -> Path:
    """助手命名空间目录（不存在时不要预先创建：首次写入时才建）。"""
    return store(config).root / ASSISTANT_NAMESPACE


def has_session_file(config, session_id: str) -> bool:
    """这条会话在磁盘上有没有文件（「复制路径」给不给这一项只看它）。

    还没有落盘的新会话没有路径可复制：菜单里不出现这一项，也不许临时编一个
    「将来会写到这里」的路径给用户。
    """
    if not str(session_id or ""):
        return False
    return session_path(config, session_id).is_file()


def new_session(config, *, provider_id: str = "", system_prompt: str = "") -> ChatSession:
    """新建一条**未落盘**的助手会话（`character_id` 固定为命名空间）。"""
    return ChatSession.create(ASSISTANT_NAMESPACE, str(provider_id or ""), str(system_prompt or ""))
