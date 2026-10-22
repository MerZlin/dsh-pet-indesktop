# -*- coding: utf-8 -*-
"""文件识别结果回写主对话会话（V1B-1，零 Qt、零网络）。

设计稿：``.scratch/personal-agent/SPEC-v1-beta.md`` §3.1。

链路：文件解读完成后，把「文件名 marker + 摘要」写成主会话里的一问一答。之后的
agent 从 history 天然看见它，不需要新工具、不需要每轮 system 注入、不需要新存储。

选会话口径：按「最近活动优先」**逐个轻量探测**（未落盘的待写快照按提交时刻、已落盘
会话按落盘那份快照的提交时刻/文件 mtime，两者混排成一条时间线倒序），读到第一条
``custom_title`` 不以 ``skip_title_prefix`` 开头的会话即停。
不做 ``SessionStore.list()`` 的全量解析——40 个会话实测 945 ms、80 个 2027 ms，而
本模块跑在 GUI 线程上（文件解读完成的回调里），全量解析会冻住桌宠动画。

摘要正文前的转述标记见 :func:`pet.file_digest.mark_untrusted_digest`：它是「模型
转述不可信文件内容」的产物，落进带 fs/web/memory 工具能力的主会话时不能伪装成
普通 assistant 输出。

只剩文件解读会话时新建一条普通会话：provider / system prompt 取**主配置**
``config.json``（聊天配置是进程级数据，真源在主配置；``config-slot-N.json`` 只是
每宠快照，见 ``pet/settings_slot_config.py`` 的分流说明）。

写盘走 ``SessionStore.append_messages`` 的异步提交，绝不在调用线程里 fsync。
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

from ..file_digest import mark_untrusted_digest
from .models import ChatMessage, ChatSettings
from .session_store import (
    SessionStore,
    _pending_activity_for_dir,
    _written_activity_for_dir,
)

log = logging.getLogger(__name__)

#: 文件解读会话标题前缀的**唯一来源**：file_interpret 建会话与这里筛会话都用它。
FILE_INTERPRET_TITLE_PREFIX = "文件解读："
#: 探测上限：连续这么多条都是文件解读会话/坏文件就不再往下看，改为新建会话。
MAX_PROBE_SESSIONS = 20


def _chat_defaults(config_dir) -> tuple[str, str]:
    """从**主配置** ``config.json`` 读新建会话要用的 provider / system prompt。

    聊天配置（服务商列表、当前服务商、默认系统提示）是进程级数据，真源是主配置；
    ``config-{identity}.json`` 只是那只宠的档案快照，读它会把聊天配置的陈旧副本
    当成默认值（中 6，同族缺陷见 ``pet/settings_slot_config.SlotRoutedConfig``）。

    读不到（文件缺失、坏 JSON、无 chat 段）就回演出厂默认值——这是新建普通会话的
    元信息，不是安全边界，不需要 fail-closed。
    """
    raw: object = {}
    try:
        raw = json.loads((Path(config_dir) / "config.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raw = {}
    chat = raw.get("chat") if isinstance(raw, dict) else None
    if not isinstance(chat, dict):
        chat = {}
    defaults = ChatSettings.defaults()
    provider = str(chat.get("active_provider") or defaults.active_provider)
    system_prompt = str(chat.get("default_system_prompt") or defaults.default_system_prompt)
    return provider, system_prompt


def _session_candidates(store: SessionStore, character_id: str) -> list:
    """按「最近活动优先」列候选会话 ``(session_id, 内容来源)``。

    来源是未落盘的待写快照（``bytes``）或磁盘文件（``Path``）。这里不解析会话内容
    （反序列化留给真正被探测到的那一两条），也不全量 ``list()``。

    **混排口径**（复核 R2 P3 / R3 阻断项）：两类来源必须用同一个量纲比较，不能给
    待写项 ``float("inf")``——那等于宣称"没落盘的一定比落盘的新"，A→B→A 之后 A 先
    落盘、更旧的 B 还 pending 时就会选中 B，摘要写进错的会话。现在的口径：
    - 待写项：``(提交时刻, 提交序号)``（``_AsyncWriter.pending_activity``）；
    - 已落盘文件：本进程写过的那份取**落盘快照的提交时刻与提交序号**
      （``_AsyncWriter.written_activity``，与待写项同一时钟同一序号空间）；本进程
      没写过的（别的进程/上一次运行）退回 ``(st_mtime, 0)``——Windows 文件时间戳按
      系统时钟刻度走（~15.6 ms 一跳），直接用 mtime 会在刻度缝里把新旧搞反；
    - 两者共用同一个排序键 ``(活动时刻, 提交序号, session_id)`` 倒序；序号只在同一
      时刻内定序（``time.time()`` 分辨率 ~1 ms，同刻提交很常见）。序号必须一起比较：
      只比时刻时同刻提交只能靠 session_id 兜底定序，而待写项有真实序号，于是「排空
      前」按序号选中最后提交的那条、「排空后」按 session_id 改选旧会话（复核 R3）；
    - 还有一条前提：worker 按提交序号升序消费（``_AsyncWriter._loop``），最终落盘
      顺序 == 最后提交顺序，mtime 兜底路径才代表"最近活动"。
    """
    folder = store.root / character_id
    snapshot = _pending_activity_for_dir(store.root, folder)
    written = _written_activity_for_dir(store.root, folder)
    candidates: list[tuple[float, int, str, object]] = []
    known: set = set()
    # 待写快照升序遍历（同一路径只有一条，payload 已是最新那份），各自带时刻与序号。
    for submitted_at, seq, path, payload in snapshot:
        known.add(path.stem)
        if payload is not None:
            candidates.append((submitted_at, seq, path.stem, payload))
    if folder.is_dir():
        for path in folder.glob("*.json"):
            if path.name == "memory.json" or path.stem in known:
                continue  # 对话记忆与会话同目录，但不是会话
            recorded = written.get(path)
            if recorded is not None:
                activity, seq = recorded
            else:
                try:
                    activity, seq = path.stat().st_mtime, 0
                except OSError:
                    continue
            candidates.append((activity, seq, path.stem, path))
    # 时刻倒序；同刻按提交序号倒序（待写项与已落盘项共用同一序号空间）；再同序
    # （本进程没写过的文件之间时刻完全相同时）按 session_id 倒序，只为结果确定，
    # 不代表谁更新。
    candidates.sort(key=lambda item: (item[0], item[1], item[2]), reverse=True)
    return [(session_id, source) for _, _, session_id, source in candidates[:MAX_PROBE_SESSIONS]]


def _probe_title(source) -> str | None:
    """只取会话标题（落盘键名 ``title`` == ``ChatSession.custom_title``）。

    读不出来返回 None（坏文件按「跳过」处理，不猜）。
    """
    try:
        raw = source if isinstance(source, bytes) else Path(source).read_text(encoding="utf-8")
        data = json.loads(raw)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    return str(data.get("title", data.get("custom_title")) or "")


def _main_session(store: SessionStore, character_id: str, prefix: str):
    """第一条标题不以 ``prefix`` 开头的会话；一条都没有返回 None。"""
    for session_id, source in _session_candidates(store, character_id):
        title = _probe_title(source)
        if title is None or title.startswith(prefix):
            continue
        session = store.load(session_id, character_id)
        if session is not None:
            return session
    return None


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

    - 只选**非文件解读**会话；没有就新建普通会话（provider/system prompt 取主配置）；
    - assistant 摘要正文带固定一行转述标记（幂等：调用方已标记就原样保留）；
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
    session = _main_session(store, character_id, prefix)
    if session is None:
        provider_id, system_prompt = _chat_defaults(config_dir)
        session = store.create(character_id, provider_id, system_prompt)

    messages = [
        ChatMessage("user", marker_text),
        ChatMessage("assistant", mark_untrusted_digest(digest_text)),
    ]
    synced, _absorbed = store.append_messages(session, messages)
    if synced is None:
        # 会话已被并发删除等边界：本地兜底（保持旧行为），仍然异步提交。
        session.messages.extend(messages)
        return bool(store.save(session))
    return True
