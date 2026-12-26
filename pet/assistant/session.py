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

import os
from dataclasses import replace
from pathlib import Path

from ..chat.memory import ChatMemory, memory_path
from ..chat import memory_binding
from ..chat.models import ChatSession
from ..chat.session_store import SessionStore
from . import session_branches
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
    return ChatMemory(
        memory_path_for(config),
        service=memory_binding.current(),
        persona_id=memory_binding.persona_scope(ASSISTANT_NAMESPACE),
    )


def session_path(config, session_id: str) -> Path:
    """某条助手会话的落盘路径（与 `SessionStore._path` 同公式，不调私有方法）。"""
    return store(config).root / ASSISTANT_NAMESPACE / f"{session_id}.json"


# ---------------------------------------------------------------- canonical 分支（撤回）
# 会话的读写与"活动分支"**同源**：两者都由 `session_path` 推出（分支记录是同一目录下、
# 同一 `session_id` 的 sidecar，`session_branches.sidecar_path`）。不建第二套用户可见
# 会话，也不建第二本分支登记表。
def visible_messages(config, session) -> list:
    """**唯一读侧**：这条会话在活动分支上看得到的消息（旧会话 = 原样全部）。

    提示词历史、面板显示、摘要压缩都走这一个函数；谁也不许自己拼第二份历史。
    """
    messages = list(getattr(session, "messages", ()) or ())
    session_id = str(getattr(session, "session_id", "") or "")
    if not session_id:
        return messages
    return session_branches.visible_messages(session_path(config, session_id), messages)


#: 本地命令消息的统一 origin 值（`/remember`、`/help` 等）；普通会话消息为空串。
ORIGIN_COMMAND = "command"


def is_command_message(message) -> bool:
    """这条消息是否属于本地命令（只看真实 origin，不按正文猜命令）。"""
    return str(getattr(message, "origin", "") or "") == ORIGIN_COMMAND


def model_history(config, session) -> list:
    """可进入模型上下文/摘要的活动分支历史：本地命令消息不进模型。"""
    return [message for message in visible_messages(config, session)
            if not is_command_message(message)]


def open_run(config, session, run_id) -> str:
    """一个回合开跑：把 `runId` 绑到**此刻**的活动分支，返回那条分支。

    绑定是进程内的事（不落盘）：这一回合之后无论多晚落盘，盖的都是它开跑时的分支——
    "撤回之后旧回合的迟到回答"因此不会跑进新分支。
    """
    path = session_path(config, str(getattr(session, "session_id", "") or ""))
    return session_branches.bind_run(path, run_id, session_branches.active_branch(path))


def flush_branch_records() -> int:
    """把"只在内存里"的分支记录补写进盘（**补写**的唯一入口，与 R2a 同一语义）。

    调用点：每个回合的装配（下一轮）、会话列表刷新（打开会话）、撤回入口。写不进去就
    原样留着——内存里的新分支绝不会因为一次写盘失败被丢掉。
    """
    return session_branches.flush_pending()


def stamp_for_write(config, session, messages, *, run_id="") -> str:
    """落盘前给这一批消息盖分支（**写路径唯一的盖章点**）；返回用了哪条分支。"""
    path = session_path(config, str(getattr(session, "session_id", "") or ""))
    return session_branches.stamp_for_write(path, messages, run_id=run_id)


def append_messages(config, session, messages, *, run_id="") -> tuple:
    """助手会话的追加入口：**先盖分支，再交给既有的 `SessionStore`**（不新造写盘通道）。"""
    stamp_for_write(config, session, messages, run_id=run_id)
    return store(config).append_messages(session, messages)


def append_panel_messages(store, session, messages, *, user_anchor, unwritten):
    """Keep rejected in-flight messages in the panel without treating them as saved."""
    synced, _absorbed, accepted = store.append_messages_with_status(
        session, messages, isolate_corrupt=False, user_anchor=user_anchor,
        unwritten_messages=unwritten.values() if user_anchor else ())
    if synced is not None and (accepted or user_anchor):
        if not accepted:
            unwritten.update((message.message_id, message) for message in messages)
        return synced, accepted
    return session, False


def has_reply(store, session_id, message_id) -> bool:
    session, _status = store.read_session(session_id, character_id())
    return session is not None and any(message.message_id == message_id for message in session.messages)


#: 列表 preview 的进程内缓存：`会话路径 → (签名, preview)`，上限见 `MAX_PREVIEW_CACHE`。
#: 签名同时含**会话文件**与**分支记录**（fork 只动后者），所以撤回之后不会读到陈旧值。
_PREVIEW_CACHE: dict[str, tuple] = {}
MAX_PREVIEW_CACHE = 256


def _stat_signature(path) -> tuple:
    try:
        info = Path(str(path)).stat()
    except OSError:
        return (0, 0, 0)
    return (info.st_mtime_ns, info.st_size, getattr(info, "st_ino", 0))


def _branch_records(folder) -> set:
    """一次枚举拿到"哪些会话有分支记录"（会话 id 集合）。

    为什么不在每个 meta 上 `is_file()`：那是一次目录项系统调用 ×会话数（Windows 上一
    次 ~50 µs，20 条会话就是 1 ms 的列表开销）。这里一次 `scandir` 换掉全部探测，
    与 `session_search._candidates` 同一做法。
    """
    names = set()
    suffix = session_branches.SIDECAR_SUFFIX
    try:
        with os.scandir(folder) as entries:
            for entry in entries:
                name = entry.name
                if not name.endswith(suffix):
                    continue
                try:
                    if not entry.is_file():
                        continue
                except OSError:
                    continue
                names.add(name[: -len(suffix)])
    except OSError:
        return set()
    return names


def _canonical_preview(config, base, meta, records):
    """活动分支上的「第一条非空用户消息」；没有分支记录时返回 ``None``（= 用 store 的原值）。

    **只有 fork 过的会话才多付一次读取**：没有分支记录的会话（含全部旧会话）一次文件
    都不读，缓存里也不留条目——列表成本与改造前逐位相同。
    """
    if meta.session_id not in records:
        return None
    path = session_path(config, meta.session_id)
    record = session_branches.sidecar_path(path)
    try:
        info = record.stat()
        on_disk = (info.st_mtime_ns, info.st_size)
    except OSError:
        on_disk = (0, 0)                 # 只在内存里（写盘失败过）或刚被删
    token = session_branches.record_token(path)
    if on_disk == (0, 0) and not token:
        return None                      # 既没盘上的记录、内存里也没有 ⇒ 旧会话，原样返回
    signature = (_stat_signature(path), on_disk, token)
    key = str(path)
    cached = _PREVIEW_CACHE.get(key)
    if cached is not None and cached[0] == signature:
        return cached[1]
    session = base.load(meta.session_id, character_id())
    if session is None:
        return None
    messages = session_branches.visible_messages(path, list(getattr(session, "messages", ()) or ()))
    preview = ""
    for message in messages:
        if str(getattr(message, "role", "")) == "user" and str(getattr(message, "content", "")).strip():
            preview = str(message.content)
            break
    _PREVIEW_CACHE[key] = (signature, preview)
    while len(_PREVIEW_CACHE) > MAX_PREVIEW_CACHE:
        _PREVIEW_CACHE.pop(next(iter(_PREVIEW_CACHE)))
    return preview


def list_meta(config) -> list:
    """助手会话列表（`SessionMeta`），**preview 取自活动分支**。

    列表路径一律走这里：撤回之后标题/预览不许还写着那条被撤回的话。只有 fork 过的会话
    需要重算（读一次会话 + 一次有界缓存），旧会话原样返回 store 的 meta。
    """
    base = store(config)
    flush_branch_records()        # 自愈补写（与 session_store 的 `_heal_meta` 同一条纪律）
    metas = base.list_meta(character_id())
    if not metas:
        return metas
    records = _branch_records(base.root / character_id()) | session_branches.sessions_with_records()
    if not records:
        return metas                  # 一条 fork 过的会话都没有：与改造前逐位相同
    out = []
    for meta in metas:
        preview = _canonical_preview(config, base, meta, records)
        out.append(meta if preview is None else replace(meta, preview=preview))
    return out


def forget_preview_cache() -> None:
    """测试用：丢掉列表 preview 缓存（模拟重启）。"""
    _PREVIEW_CACHE.clear()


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


def new_session(config, *, provider_id: str = "", system_prompt: str = "",
                workspace: str = "") -> ChatSession:
    """新建一条**未落盘**的助手会话（`character_id` 固定为命名空间）。"""
    return ChatSession.create(
        ASSISTANT_NAMESPACE, str(provider_id or ""), str(system_prompt or ""),
        workspace=str(workspace or ""),
    )
