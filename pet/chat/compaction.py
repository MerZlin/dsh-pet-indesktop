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
from .roleplay_state import clean_state, merge_extraction, split_summary_response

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

#: 扮演状态 v2（4.5.0 P2-1）：**追加**在摘要指令之后，只在本次会话已有扮演状态时
#: 才发出去（没有状态时请求逐字节等于旧行为，非扮演用户零 token 成本）。
#: 结构化抽取复用这一次既有压缩请求——不新增任何 LLM 调用，也不新增写盘通道；
#: 产出由 `roleplay_state.split_summary_response` 解析，与摘要同锁一次 save。
STATE_PROMPT = (
    "\n\n另外，如果这段对话是场景扮演，请在摘要正文之后另起一段，输出本场的结构化状态。"
    "格式严格如下（`【状态】` 单独一行，后面只跟这两行）：\n"
    "【状态】\n"
    "在场人物：<名字：一个特征；名字：一个特征>\n"
    "未收束线索：<线索；线索>\n"
    "约束：在场人物最多 5 个，每个名字不超过 12 字、特征不超过 20 字；"
    "未收束线索最多 3 条，每条不超过 40 字；两项之间一律用中文分号「；」分隔，"
    "没有内容就把那个冒号后留空。"
    "不是场景扮演、或确实没有内容时，不要输出【状态】这一段。状态段里不要写评论。"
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


def build_summary_request(prev_summary, to_summarize, *, roleplay=False) -> list[dict[str, Any]]:
    """旧摘要 + 新一批消息 → 一条非流式 summarization 请求（system + user）。

    ``roleplay=True``（v2，本会话已有扮演状态）时在摘要指令之后**追加**一段结构化
    状态抽取的说明：同一次请求、同一份输出里既拿摘要也拿状态，不新增 LLM 调用。
    默认 False 时请求逐字节等于旧行为——非扮演用户的成本与覆盖面一个字都没变。
    """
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
        {"role": "system", "content": SUMMARY_PROMPT + (STATE_PROMPT if roleplay else "")},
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
    # v2（扮演状态）：本会话**已经有**扮演状态时，才让这次压缩顺手产出结构化状态段。
    # 决策完全由数据决定（没有状态 = 请求逐字节等于旧行为），不新增配置键、不新增
    # 参数、不新增 LLM 调用。读快照在后台线程，与写回的那一次 load 是两次独立读。
    base_state = _session_roleplay(store, character_id, session_id)
    request = build_summary_request(prev_summary, to_summarize, roleplay=bool(base_state))
    raw = _complete(provider, request, provider_config, max_tokens=800 if base_state else 600)
    # 无论有没有扮演状态都切掉状态段：摘要正文会被注入 system，混进一个【状态】块
    # 就是第二类垃圾。字段只在**已有状态**时才用（v2 不替 v1 起头）。
    text, fields = split_summary_response(raw)
    text = _cap_summary(text)
    if not text:
        return
    roleplay = merge_extraction(base_state, fields) if base_state else {}
    summary = {"text": text, "covered": list(covered_ids), "updated_at": utc_now()}
    session_updated_at = _commit_summary(
        store, character_id, session_id, summary, roleplay=roleplay or None,
        expect_scene_rev=str(base_state.get("scene_rev") or ""))
    if not session_updated_at:
        return
    if callable(on_summary):
        try:
            on_summary(session_id, summary, session_updated_at)
        except Exception:
            # 回调只用于通知前端刷新内存快照；失败不影响已落盘的 summary
            log.exception("对话压缩回调失败（已静默）: %s", session_id)


def _session_roleplay(store, character_id: str, session_id: str) -> dict[str, Any]:
    """读当前会话的扮演状态（后台线程里读；读不到/读失败一律空）。

    空 = 这个会话没有扮演状态 = 这次压缩按旧行为跑（请求不带状态段）。
    状态本身由 `ChatSession.from_dict` 走 `roleplay_state.clean_state` 清洗过，
    这里再 `clean_state` 一次是为了挡住"调用方自己塞进去的 dict"（真源仍是同一个）。
    """
    try:
        session = store.load(session_id, character_id)
    except Exception:  # noqa: BLE001 - 读会话失败不该让这次压缩整批失败
        log.exception("压缩前读取扮演状态失败（已静默）: %s", session_id)
        return {}
    if session is None:
        return {}
    return clean_state(getattr(session, "roleplay", None))


def _commit_summary(
    store, character_id: str, session_id: str, summary: dict[str, Any],
    *, roleplay: dict[str, Any] | None = None, expect_scene_rev: str = "",
) -> str:
    """在会话读写锁内 load → 写 summary（+ 可选的扮演状态）→ **一次** save。

    ``roleplay`` 为 None = 这次压缩没有可信的状态产出（解析失败/越界/没有扮演状态），
    此时一个字节都不动它——保留旧状态是设计稿写明的要求（宁可旧，不要错）。
    有产出时与 summary 在**同一个会话对象、同一次 save** 里落盘：不会出现
    「摘要换了、状态还是旧的」这种半截组合，也不新增第二条写盘通道。

    ``expect_scene_rev`` 是**发起这次压缩时**盘上状态的场景指纹（
    `roleplay_state.scene_rev`）。提交时拿它与锁内刚读到的 fresh 状态比对
    （2026-10-24 复核缺陷 2）：压缩请求是后台跑的，期间用户可能已经换卡——这次
    摘要总结的还是旧卡的历史，它的 cast/threads 属于旧场景，挂到新卡的
    `scene_rev` 上就是错状态。不一致时**保留 fresh 状态、丢掉抽取结果**，
    summary 照常写（摘要与"当前是哪一版场景卡"无关，压掉的历史该被压掉）。

    返回落盘后的 ``session.updated_at``；失败/会话已删返回空串。前端据此同步
    ``updated_at``，避免下次 append 把这次纯摘要写入误判成「外部新增消息」。
    """
    root = getattr(store, "root", None)
    if root is None:
        fresh = store.load(session_id, character_id)
        if fresh is None:
            return ""
        fresh.summary = dict(summary)
        if _scene_still_matches(fresh, expect_scene_rev, roleplay):
            fresh.roleplay = dict(roleplay)
        if not store.save(fresh):
            return ""
        return str(getattr(fresh, "updated_at", "") or "")
    from .session_store import _io_lock_for  # 同进程读-改-写唯一串行口（不新增写盘通道）

    with _io_lock_for(root):
        fresh = store.load(session_id, character_id)
        if fresh is None:
            return ""
        fresh.summary = dict(summary)
        if _scene_still_matches(fresh, expect_scene_rev, roleplay):
            fresh.roleplay = dict(roleplay)
        if not store.save(fresh):
            return ""
        return str(getattr(fresh, "updated_at", "") or "")


def _scene_still_matches(fresh, expect_scene_rev: str, roleplay=None) -> bool:
    """这份抽取结果能不能写进 ``fresh``：只有"发起时那一场戏还在盘上"才行。

    ``roleplay`` 为 None（这次没有可信产出）→ 不写；``expect_scene_rev`` 为空
    （发起时根本没有状态）→ 不写（v2 不替 v1 起头）。
    """
    if roleplay is None or not expect_scene_rev:
        return False
    current = clean_state(getattr(fresh, "roleplay", None))
    return str(current.get("scene_rev") or "") == expect_scene_rev


def _complete(provider, messages: list[dict[str, Any]], config, *, max_tokens: int = 600) -> str:
    """轻量非流式调用，复用既有网络层（与记忆提炼同款，不新建网络通道）。"""
    complete_json = getattr(provider, "_complete_json", None)
    if callable(complete_json):
        payload: dict[str, Any] = {
            "model": config.model,
            "messages": messages,
            "stream": False,
            "max_tokens": max_tokens,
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
