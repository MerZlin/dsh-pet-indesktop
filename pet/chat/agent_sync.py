# -*- coding: utf-8 -*-
"""文件识别结果回写主对话会话（V1B-1，零 Qt、零网络）。

设计稿：``.scratch/personal-agent/SPEC-v1-beta.md`` §3.1。

链路：文件解读完成后，把「文件名 marker + 摘要」写成主会话里的一问一答。之后的
agent 从 history 天然看见它，不需要新工具、不需要每轮 system 注入、不需要新存储。

选会话口径：``SessionStore.list(character_id)`` 已按 ``updated_at`` 倒序，取第一条
``custom_title`` 不以 ``skip_title_prefix`` 开头的会话；只剩文件解读会话时新建一条
普通会话（provider/system prompt 从当前配置文件读取，缺省回演出厂默认）。

写盘走 ``SessionStore.append_messages`` 的异步提交，绝不在调用线程里 fsync。
"""

from __future__ import annotations

import json
from pathlib import Path

from .models import ChatMessage, ChatSettings
from .session_store import SessionStore

#: 文件解读会话标题前缀的**唯一来源**：file_interpret 建会话与这里筛会话都用它。
FILE_INTERPRET_TITLE_PREFIX = "文件解读："


def _chat_defaults(config_dir, instance_id: str) -> tuple[str, str]:
    """从当前配置文件读新建会话要用的 provider / system prompt。

    读不到（文件缺失、坏 JSON、无 chat 段）就回演出厂默认值——这是新建普通会话的
    元信息，不是安全边界，不需要 fail-closed。
    """
    identity = str(instance_id or "").strip()
    name = f"config-{identity}.json" if identity else "config.json"
    raw: object = {}
    try:
        raw = json.loads((Path(config_dir) / name).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raw = {}
    chat = raw.get("chat") if isinstance(raw, dict) else None
    if not isinstance(chat, dict):
        chat = {}
    defaults = ChatSettings.defaults()
    provider = str(chat.get("active_provider") or defaults.active_provider)
    system_prompt = str(chat.get("default_system_prompt") or defaults.default_system_prompt)
    return provider, system_prompt


def append_to_main_session(
    config_dir,
    instance_id: str,
    character_id: str,
    marker: str,
    text: str,
    *,
    skip_title_prefix: str,
) -> bool:
    """把一对（user marker, assistant 摘要）写进主会话；返回写盘是否被接受。

    - 只选**非文件解读**会话；没有就新建普通会话；
    - ``append_messages`` 返回 ``(None, False)``（会话被并发删除等边界）时按
      app.py 既有口径本地兜底 append + save；
    - 任何异常都不在这里吞：调用方（app/file_interpret）负责静默跳过，避免把
      回写失败伪装成解读失败。
    """
    marker_text = str(marker or "")
    digest_text = str(text or "")
    if not marker_text and not digest_text:
        return False

    store = SessionStore(config_dir, instance_id)
    prefix = str(skip_title_prefix or "")
    sessions = store.list(character_id)
    session = next(
        (item for item in sessions if not str(item.custom_title or "").startswith(prefix)),
        None,
    )
    if session is None:
        provider_id, system_prompt = _chat_defaults(config_dir, instance_id)
        session = store.create(character_id, provider_id, system_prompt)

    messages = [
        ChatMessage("user", marker_text),
        ChatMessage("assistant", digest_text),
    ]
    synced, _absorbed = store.append_messages(session, messages)
    if synced is None:
        # 会话已被并发删除等边界：本地兜底（保持旧行为），仍然异步提交。
        session.messages.extend(messages)
        return bool(store.save(session))
    return True
