# -*- coding: utf-8 -*-
"""AI 对话自动压缩（滚动摘要）：只在发送侧替换较早历史，原文全量留在会话 JSON。

设计边界：
- 纯函数（``should_compact`` / ``plan_compaction`` / ``build_summary_request`` /
  ``render_summary_block``）零 Qt、零磁盘、可单测；
- 真正的摘要请求与写回由 :func:`schedule_compaction` 安排到后台线程，护栏与
  ``pet/chat/memory_extract.schedule_extraction`` 同款：功能模块未激活、开关关、
  阈值未到、同会话已有一次在途压缩 → 直接 False，不阻塞对话路径；
- 任何异常只写日志，绝不抛给 GUI；成功后才写 ``session.summary``，被摘要消息
  的 ``message_id`` 记入 ``covered``，供发送侧过滤；
- **不改会话 JSON 的 messages 顺序与内容**：后台只在 ``_io_lock_for`` 内
  load → 写 summary → save，跑在 GUI 线程的 append 不会被覆盖。
"""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass
from typing import Any, Callable, Iterable

from .. import feature_activation as _fa
from .models import ChatMessage, utc_now
from .providers import thinking_payload

log = logging.getLogger(__name__)

#: 摘要正文硬上限：超出截断并补省略号（prompt 要求模型控制在 400 字以内）。
SUMMARY_CHAR_CAP = 1200
#: 单条历史消息进摘要请求前的截断上限，避免压缩请求本身爆掉。
PER_MESSAGE_CHAR_CAP = 600
#: 摘要段的固定标题；空摘要不产生任何注入文本。
SUMMARY_HEADER = "【前情提要】"

#: 配置默认值 / 合法区间（config.py 的清洗夹取与这里保持同一口径）。
DEFAULT_TRIGGER_MESSAGES = 80
DEFAULT_TRIGGER_CHARS = 24000
DEFAULT_KEEP_RECENT = 12
TRIGGER_MESSAGES_RANGE = (20, 500)
TRIGGER_CHARS_RANGE = (4000, 200000)
KEEP_RECENT_RANGE = (4, 100)

SUMMARY_PROMPT = (
    "你是对话摘要助手。请把用户和桌宠的对话压缩成一段不超过 400 字的简体中文摘要。\n"
    "必须保留这些信息：\n"
    "1. 用户的偏好、习惯与明确设定；\n"
    "2. 双方约定过的事实（称呼、关系、承诺、重要事件）；\n"
    "3. 尚未完成的待办或约定；\n"
    "4. 当前场景状态与关系进展。\n"
    "不要编造对话中没有的内容，不要复述客套话，不要加入评论或分析。\n"
    "只输出摘要正文，不要标题，不要 Markdown 代码围栏。"
)

_ROLE_LABELS = {"user": "用户", "assistant": "助手", "system": "系统"}
_RESPONSE_CHAR_LIMIT = 4000


@dataclass
class CompactionPlan:
    """一次压缩的纯数据计划：要摘要的消息、累计覆盖 id、保留在历史里的消息。"""

    to_summarize: list[ChatMessage]
    covered_ids: tuple[str, ...]
    keep: list[ChatMessage]


def _message_id(message: Any) -> str:
    return str(getattr(message, "message_id", "") or "")


def _message_content(message: Any) -> str:
    return str(getattr(message, "content", "") or "")


def _bounded_int(value: Any, default: int, low: int, high: int) -> int:
    """配置 / 阈值容错：非数值回默认，数值夹到区间。"""
    try:
        number = int(float(value))
    except (TypeError, ValueError, OverflowError):
        return default
    return max(low, min(high, number))


def _threshold(value: Any) -> int | None:
    """should_compact 的严格阈值：非法 / 非正数返回 None（调用方按 False 处理）。"""
    try:
        number = int(float(value))
    except (TypeError, ValueError, OverflowError):
        return None
    return number if number > 0 else None


def _dedupe_ids(values: Iterable[Any] | None) -> list[str]:
    """按输入顺序去重；保持 covered 的既有顺序（滚动累加的稳定性）。"""
    ordered: list[str] = []
    seen: set[str] = set()
    for value in values or ():
        token = str(value or "").strip()
        if token and token not in seen:
            seen.add(token)
            ordered.append(token)
    return ordered


def uncovered_messages(messages: Iterable[ChatMessage] | None, covered_ids: Iterable[Any] | None) -> list[ChatMessage]:
    """发送侧视图：过滤掉已经被摘要覆盖的消息，其它保持原顺序。"""
    covered = set(_dedupe_ids(covered_ids))
    if not covered:
        return list(messages or ())
    return [m for m in (messages or ()) if _message_id(m) not in covered]


def should_compact(messages, *, trigger_messages, trigger_chars) -> bool:
    """未覆盖消息条数 ≥ trigger_messages 或总字符数 ≥ trigger_chars 即触发。

    入参应当是**未覆盖**的消息（调用方先用 :func:`uncovered_messages` 过滤）。
    空列表 / 阈值非法（非数值、≤0）→ False，不抛。
    """
    message_limit = _threshold(trigger_messages)
    char_limit = _threshold(trigger_chars)
    if message_limit is None or char_limit is None:
        return False
    items = list(messages or ())
    if not items:
        return False
    if len(items) >= message_limit:
        return True
    return sum(len(_message_content(m)) for m in items) >= char_limit


def plan_compaction(messages, covered_ids, *, keep_recent) -> CompactionPlan:
    """只摘要「未覆盖且不在尾部 keep_recent 条之内」的消息，保持原顺序。

    ``covered_ids`` 单调累加：返回的 tuple 先保留既有顺序，再按消息顺序追加
    本批新覆盖的 id；``keep`` 是发送侧仍保留的未覆盖消息（尾部 N 条）。
    """
    items = list(messages or ())
    covered_order = _dedupe_ids(covered_ids)
    covered = set(covered_order)
    keep_count = _bounded_int(keep_recent, DEFAULT_KEEP_RECENT, 0, len(items))
    cutoff = max(0, len(items) - keep_count)
    to_summarize: list[ChatMessage] = []
    keep: list[ChatMessage] = []
    new_ids: list[str] = []
    new_id_set: set[str] = set()
    for index, message in enumerate(items):
        message_id = _message_id(message)
        if message_id and message_id in covered:
            continue
        if index < cutoff:
            to_summarize.append(message)
            if message_id and message_id not in new_id_set:
                new_id_set.add(message_id)
                new_ids.append(message_id)
        else:
            keep.append(message)
    return CompactionPlan(to_summarize, tuple(covered_order + new_ids), keep)


def render_summary_block(text) -> str:
    """摘要正文 → system 段；空 / 纯空白返回空串（发送侧因此逐字节回到旧行为）。"""
    body = str(text or "").strip()
    return f"{SUMMARY_HEADER}\n{body}" if body else ""


def _cap_summary(text) -> str:
    body = str(text or "").strip()
    if len(body) > SUMMARY_CHAR_CAP:
        return body[:SUMMARY_CHAR_CAP] + "…"
    return body


def build_summary_request(prev_summary, to_summarize) -> list[dict[str, Any]]:
    """旧摘要 + 新一批消息 → 一条非流式 summarization 请求（system + user）。"""
    lines: list[str] = []
    previous = str(prev_summary or "").strip()
    if previous:
        lines.append("【已有摘要】")
        lines.append(previous)
        lines.append("")
    lines.append("【待摘要对话】")
    for message in to_summarize or ():
        role = str(getattr(message, "role", "") or "").strip().lower()
        label = _ROLE_LABELS.get(role, role or "消息")
        content = _message_content(message).strip()
        if len(content) > PER_MESSAGE_CHAR_CAP:
            content = content[:PER_MESSAGE_CHAR_CAP]
        lines.append(f"{label}: {content}")
    return [
        {"role": "system", "content": SUMMARY_PROMPT},
        {"role": "user", "content": "\n".join(lines)},
    ]


#: 同一会话只允许一次压缩在途（进程内；键 = session_id）。
_inflight: set[str] = set()
_inflight_lock = threading.Lock()


def _setting_int(config, key: str, default: int, low: int, high: int) -> int:
    try:
        value = config.get(key, default)
    except Exception:  # noqa: BLE001 - 配置替身/损坏只该回默认，不该打断对话
        return default
    return _bounded_int(value, default, low, high)


def schedule_compaction(
    *,
    config,
    store,
    session_id: str,
    character_id: str,
    messages,
    covered_ids=(),
    prev_summary="",
    provider,
    provider_config,
    on_summary: Callable[[str, dict[str, Any], str], None] | None = None,
) -> bool:
    """护栏全过后在**后台线程**安排一次滚动摘要；返回这次有没有真的安排上。

    本函数只做微秒级的同步护栏检查（特性门 / 开关 / 阈值 / 在途锁），真正的
    摘要请求与写回全在后台线程；对话路径不被压缩阻塞，异常只写日志。
    """
    try:
        if not _fa.is_active("chat"):
            return False
        if not bool(config.get("chat_auto_compact", True)):
            return False
        sid = str(session_id or "").strip()
        if not sid:
            return False
        trigger_messages = _setting_int(
            config, "chat_compact_trigger_messages", DEFAULT_TRIGGER_MESSAGES, *TRIGGER_MESSAGES_RANGE)
        trigger_chars = _setting_int(
            config, "chat_compact_trigger_chars", DEFAULT_TRIGGER_CHARS, *TRIGGER_CHARS_RANGE)
        keep_recent = _setting_int(
            config, "chat_compact_keep_recent", DEFAULT_KEEP_RECENT, *KEEP_RECENT_RANGE)
        uncovered = uncovered_messages(messages, covered_ids)
        if not should_compact(
            uncovered, trigger_messages=trigger_messages, trigger_chars=trigger_chars):
            return False
        plan = plan_compaction(messages, covered_ids, keep_recent=keep_recent)
        if not plan.to_summarize:
            return False
        with _inflight_lock:
            if sid in _inflight:
                return False
            _inflight.add(sid)
        try:
            thread = threading.Thread(
                target=_run_safely,
                args=(
                    sid,
                    character_id,
                    plan.to_summarize,
                    plan.covered_ids,
                    str(prev_summary or ""),
                    provider,
                    provider_config,
                    store,
                    on_summary,
                ),
                daemon=True,
                name=f"chat-compact-{sid[:8]}",
            )
            thread.start()
        except Exception:
            with _inflight_lock:
                _inflight.discard(sid)
            raise
        return True
    except Exception:
        log.exception("对话压缩调度失败（已静默）: %s", session_id)
        return False


def _run_safely(
    session_id: str,
    character_id: str,
    to_summarize: list[ChatMessage],
    covered_ids: tuple[str, ...],
    prev_summary: str,
    provider,
    provider_config,
    store,
    on_summary: Callable[[str, dict[str, Any], str], None] | None,
) -> None:
    """后台线程入口：失败只写日志，异常绝不穿出线程；出口必清在途标记。"""
    try:
        _run(session_id, character_id, to_summarize, covered_ids,
             prev_summary, provider, provider_config, store, on_summary)
    except Exception:
        log.exception("对话压缩失败（已静默）: %s", session_id)
    finally:
        with _inflight_lock:
            _inflight.discard(session_id)


def _run(
    session_id: str,
    character_id: str,
    to_summarize: list[ChatMessage],
    covered_ids: tuple[str, ...],
    prev_summary: str,
    provider,
    provider_config,
    store,
    on_summary: Callable[[str, dict[str, Any], str], None] | None,
) -> None:
    request = build_summary_request(prev_summary, to_summarize)
    raw = _complete(provider, request, provider_config)
    text = _cap_summary(raw)
    if not text:
        return
    summary = {"text": text, "covered": list(covered_ids), "updated_at": utc_now()}
    session_updated_at = _commit_summary(store, character_id, session_id, summary)
    if not session_updated_at:
        return
    if callable(on_summary):
        try:
            on_summary(session_id, summary, session_updated_at)
        except Exception:
            # 回调只用于通知前端刷新内存快照；失败不影响已落盘的 summary
            log.exception("对话压缩回调失败（已静默）: %s", session_id)


def _commit_summary(store, character_id: str, session_id: str, summary: dict[str, Any]) -> str:
    """在会话读写锁内 load → 写 summary → save，避免覆盖并发追加的新消息。

    返回落盘后的 ``session.updated_at``；失败/会话已删返回空串。前端据此同步
    ``updated_at``，避免下次 append 把这次纯摘要写入误判成「外部新增消息」。
    """
    root = getattr(store, "root", None)
    if root is None:
        fresh = store.load(session_id, character_id)
        if fresh is None:
            return ""
        fresh.summary = dict(summary)
        if not store.save(fresh):
            return ""
        return str(getattr(fresh, "updated_at", "") or "")
    from .session_store import _io_lock_for  # 同进程读-改-写唯一串行口（不新增写盘通道）

    with _io_lock_for(root):
        fresh = store.load(session_id, character_id)
        if fresh is None:
            return ""
        fresh.summary = dict(summary)
        if not store.save(fresh):
            return ""
        return str(getattr(fresh, "updated_at", "") or "")


def _complete(provider, messages: list[dict[str, Any]], config) -> str:
    """轻量非流式调用，复用既有网络层（与记忆提炼同款，不新建网络通道）。"""
    complete_json = getattr(provider, "_complete_json", None)
    if callable(complete_json):
        payload: dict[str, Any] = {
            "model": config.model,
            "messages": messages,
            "stream": False,
            "max_tokens": 600,
            "temperature": 0.2,
        }
        payload.update(thinking_payload(config, force_disable=True))
        message = complete_json(payload, config, None)
        content = message.get("content") if isinstance(message, dict) else ""
        return str(content or "")[:_RESPONSE_CHAR_LIMIT]
    cancel = threading.Event()
    parts: list[str] = []
    used = 0
    for chunk in provider.stream(messages, config, cancel):
        if not isinstance(chunk, str):
            continue  # StreamEvent（reasoning/status）：摘要只看正文
        parts.append(chunk)
        used += len(chunk)
        if used >= _RESPONSE_CHAR_LIMIT:
            cancel.set()
            break
    return "".join(parts)[:_RESPONSE_CHAR_LIMIT]
