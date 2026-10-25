# -*- coding: utf-8 -*-
"""助手一次请求的装配（S3）：会话 + provider + 助手 system + 记忆/摘要 + agent 运行环境。

一个回合由三件事拼起来，本模块只负责**拼**（发请求在面板/后续切片）：

1. `pet/assistant/prompt.build_assistant_messages` —— 人设 → 任务安全规则 → 记忆 →
   摘要 → 按需命中 → 时间块（最后），**不读**角色人设 / 场景卡 / 扮演状态；
2. `pet.chat.agent_tools.build_agent_runtime` —— 工具面（fs / 写 / 记忆 / 抓屏 / 执行 /
   定时），`character_id` 固定为助手命名空间，记忆指向 `sessions[-inst]/assistant/`；
3. provider 配置 —— 与 AI 对话**共用同一份**服务商列表与凭据（不新增第二套 Key 存储）。

审计（S3 的决定）：**继续共用** `<config.dir>/chat-agent-audit.jsonl`，靠审计行的
`character` 字段区分归属（读侧 `agent_timeline.load_day` 已按 character 过滤）。
不新开文件——执行事件行无论如何都落在那份文件里（执行器是进程级单例），
拆成两个文件会让**一个回合的审计**分处两地。

本模块不做 I/O 决策：不落盘、不发请求、不建窗口。`prepare_turn` 是纯装配，
失败就抛（调用方决定怎么显示）。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from ..chat.agent_tools import build_agent_runtime
from ..chat.compaction import render_summary_block, uncovered_messages
from ..chat.memory import memory_payload
from ..chat.models import ChatMessage, ChatSession
from . import session as session_view
from .prompt import build_assistant_messages
from .persona import resolve_persona


@dataclass(frozen=True)
class TurnPlan:
    """一次请求要用的全部东西（面板负责落盘与发送）。"""

    session: ChatSession
    user_message: ChatMessage
    messages: list[dict]
    provider_config: Any
    runtime: Any
    #: 本轮注入用的滚动摘要（空串 = 没注入）与它覆盖的消息 id 集合
    summary_text: str = ""
    covered: frozenset = frozenset()


# ---------------------------------------------------------------- 配置读数
def _tools_enabled(config) -> bool:
    return bool(config.get("chat_agent_tools", True))


def _write_enabled(config) -> bool:
    value = config.get("chat_agent_write_enabled", False)
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return bool(value)


def _exec_enabled(config) -> bool:
    value = config.get("chat_agent_exec", False)
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return bool(value)


def permission_summary(config) -> str:
    """顶部权限摘要的人话（**只报事实**，不承诺能力）。

    与 `build_agent_runtime` 读同一批键（`chat_agent_*`，历史命名债，见设计稿 §7.4），
    所以摘要和真实闸门不会各说一套。写与执行是**两个独立开关**：只开执行时必须报
    "可执行"——把"能跑命令"说成"只读"是反方向的错报，用户会以为自己点错了开关。
    """
    if not _tools_enabled(config):
        return "工具已关闭"
    write = _write_enabled(config)
    exec_ = _exec_enabled(config)
    if write and exec_:
        return "可写 · 可执行"
    if write:
        return "可写"
    if exec_:
        return "可执行"
    return "只读"


def workspace_summary(config) -> str:
    """工作区摘要：写能力关着就明说"只读（不可写）"，别让人以为能落盘。"""
    if not _write_enabled(config):
        return "只读（不可写）"
    raw = str(config.get("chat_agent_write_root", "") or "").strip()
    if not raw:
        return "未设置"
    try:
        from ..chat.agent_write import resolve_workspace_root
        from ..config import default_agent_write_root

        return str(resolve_workspace_root(raw, default=default_agent_write_root()))
    except Exception:  # noqa: BLE001 - 摘要不许因为路径解析失败而炸
        return raw


def workspace_label(config) -> str:
    """顶部一行用的工作区**短名**：桌面根 → 「桌面」，其它目录 → 目录名。

    不用完整路径：顶部是"一眼看清现在在哪儿干活"的事实条，不是路径栏（完整路径在
    设置抽屉的「写入工作区目录」那一行里，可改可复制）。
    """
    workspace = workspace_summary(config)
    if workspace == "只读（不可写）":
        return "只读"
    try:
        from pathlib import Path

        if workspace == "未设置":
            return workspace
        name = Path(workspace).name
        if name.lower() == "desktop":
            return "桌面"
        return name or workspace
    except Exception:  # noqa: BLE001 - 短名取不到就退回原文
        return workspace


def needs_confirmation(config) -> bool:
    """执行开关开着 = 每次执行都要过一次确认框（顶部用一个小 chip 说明这件事）。"""
    return _tools_enabled(config) and _exec_enabled(config)


def auto_exec_confirmed(config) -> bool:
    """**免确认执行此刻真的生效**：完全授权 + 执行能力开着（缺一个都不算）。

    只回答「界面要不要收回声」——真正的判据在 `pet.chat.exec_trust.trust_active`，
    它每次 `ask()` 现读配置；这里只是同一份读数的界面用法，不另存一份真值。
    """
    if not needs_confirmation(config):
        return False
    from ..chat.exec_trust import trust_active

    return trust_active(config)


def status_summary(config) -> str:
    """顶部那一行**轻量事实**：模型 · 工作区（必要时追加一项能力事实）。

    4.5.0 UX 返工（用户："顶部别再是警句式的『权限 只读』"）：默认配置下这一行只有
    模型与工作区；只有用户真的关掉了什么，才追加「工具已关闭 / 只读」这类事实。
    执行开着时不再写「可执行」——那件事由顶部的「命令需确认」小 chip 说，和
    `permission_summary`（设置抽屉里那份完整摘要）各管一处，不重复喊。
    """
    # 复审 P2：顶栏只留对普通用户有意义的那一项（模型名进 tooltip，见 panel.refresh_status）
    parts = [f"工作区 {workspace_label(config)}"]
    if not _tools_enabled(config):
        parts.append("工具已关闭")
    return " · ".join(parts)


def provider_config_for(config):
    """本轮 provider 配置：AI 对话的 active provider + 解析出的凭据。

    凭据走 `Config.resolve_api_key`（系统钥匙串优先），与聊天窗同一条链。
    """
    provider = config.chat_settings().active_config
    provider.api_key = config.resolve_api_key(provider)
    return provider


def _persona_raw(config) -> str:
    value = config.get("assistant_persona", "")
    return value if isinstance(value, str) else ""


def _latest_or_new(config, provider_id: str) -> ChatSession:
    store = session_view.store(config)
    latest = store.latest(session_view.character_id())
    if latest is not None:
        return latest
    return session_view.new_session(config, provider_id=provider_id, system_prompt="")


# ---------------------------------------------------------------- 装配
def prepare_turn(
    config,
    *,
    user_text,
    session=None,
    memory=None,
    now=None,
    display_text=None,
    image_payloads=None,
) -> TurnPlan:
    """把一次用户输入装成可发送的回合。

    - `session` 省略时取命名空间里最近的会话，没有就新建（**不落盘**）；
    - `memory` 省略时用助手自己的 `ChatMemory`；
    - `display_text` 省略时与 `user_text` 相同：**喂给模型的那段**可以带附件内容
      （读文件、贴图），落盘/上屏那句只写用户看得懂的话（附件名 + 原话）；
    - `image_payloads`（既有 `image_url` 段，见 `pet/chat/attachments.py`）挂到
      本轮 user 消息上，与 AI 对话**同一段形状**（`{"type": "text"}` + 若干
      `{"type": "image_url"}`），走同一条 vision 通道；
    - 落盘与发送都不在这里（面板在 send 前后各做一次，失败可观测）。
    """
    text = str(user_text or "").strip()
    settings = config.chat_settings()
    provider_config = provider_config_for(config)

    current = session or _latest_or_new(config, provider_config.provider_id)
    persona = resolve_persona(_persona_raw(config))
    # 会话里存"本轮实际生效的那份人设"，重开会话时能看出当时是谁在说话。
    current.system_prompt = persona

    shown = text if display_text is None else str(display_text or "")
    user_message = ChatMessage("user", shown or text)
    history = list(current.messages)

    enabled = bool(config.get("chat_memory_enabled", True))
    mem = memory if memory is not None else session_view.memory(config)
    payload = memory_payload(mem, enabled)

    # 滚动摘要：只影响发送侧（原文照旧留在会话里）；关掉就完全按"没有摘要"走。
    summary_data = current.summary if isinstance(current.summary, dict) else {}
    summary_block = ""
    covered: set = set()
    if bool(config.get("chat_auto_compact", True)):
        summary_block = render_summary_block(summary_data.get("text"))
        if summary_block:
            covered = set(summary_data.get("covered") or ())

    pending_history = uncovered_messages(history, covered) if covered else history
    messages = build_assistant_messages(
        user_text=text,
        history=pending_history,
        persona_raw=persona,
        memory_payload=payload,
        summary_text=summary_block,
        now=now,
        settings=settings,
    )
    if image_payloads:
        # 与 AI 对话同一条形状（`pet/chat/widgets.py::_begin_generation`）：文本段 +
        # 若干 image_url 段。最后一条一定是本轮 user 消息，正文换成多段。
        messages[-1]["content"] = [{"type": "text", "text": text}, *image_payloads]

    runtime = build_agent_runtime(
        config,
        session_view.character_id(),
        turn=user_message.message_id,
        session=current.session_id,
    )
    provider_config.agent = runtime
    return TurnPlan(
        session=current,
        user_message=user_message,
        messages=messages,
        provider_config=provider_config,
        runtime=runtime,
        summary_text=summary_block,
        covered=frozenset(covered),
    )


def schedule_compaction_for(config, plan, *, store, provider, on_summary=None) -> bool:
    """按 chat 的同一条纪律安排一次滚动摘要（`roleplay_active=False`）。

    助手没有扮演状态：不传 `scene_anchor` / `expect_identity`，`roleplay_active=False`
    让压缩不去抽取扮演字段。触发阈值、特性门、在途锁全在 `compaction` 里，这里只搬参数。

    注意：`compaction.schedule_compaction` 的第一道闸是 `is_active("chat")`——
    助手硬依赖 chat（`requires=["chat"]`），所以两者同进退，不另写一套判据。
    """
    from ..chat.compaction import previous_summary, schedule_compaction

    prev_text, prev_dropped = previous_summary(
        plan.session.summary if isinstance(plan.session.summary, dict) else {},
        getattr(plan.session, "roleplay", None),
    )
    return schedule_compaction(
        config=config,
        store=store,
        session_id=plan.session.session_id,
        character_id=session_view.character_id(),
        messages=list(plan.session.messages),
        covered_ids=plan.covered,
        prev_summary=prev_text,
        prev_summary_dropped=prev_dropped,
        roleplay_active=False,
        provider=provider,
        provider_config=plan.provider_config,
        on_summary=on_summary,
    )


def audit_path(config):
    """本轮审计落点（S3：与 AI 对话共用同一份文件，靠 character 字段区分）。"""
    from pathlib import Path

    from ..chat.agent_tools import AUDIT_FILE_NAME

    return Path(str(getattr(config, "dir", ""))) / AUDIT_FILE_NAME
