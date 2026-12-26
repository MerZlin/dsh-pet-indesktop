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

import logging
import sys
from dataclasses import dataclass
from typing import Any

from ..chat import steering as steering_mod
from ..chat.compaction import (
    GUARD_FAILURE_STREAK,
    compaction_state,
    guard_for,
    guard_status,
    render_summary_block,
    uncovered_messages,
)
from ..chat.models import ChatMessage, ChatSession, resolve_provider_key_soft
from . import session as session_view
from . import context_spill, plan, plan_mode, turn_journal, usage as usage_mod, work_record
from .prompt import build_assistant_messages
from .persona import resolve_persona

log = logging.getLogger(__name__)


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
    #: K1 跨回合工具工作记录器（provider 在生成线程的 finally 收口终态；GUI 终态
    #: 回调不碰磁盘。None = 工具关闭/非助手会话）
    work_record: Any = None
    #: K3 任务账本落点（`sessions[-inst]/assistant/plan/<session_id>.json`）。
    #: None = 工具关闭/非助手会话：既有行为逐调用不变。
    plan_path: Any = None
    #: K6A 忙时插话队列（纯机制，`pet/chat/steering.py`）。它同时挂在
    #: `provider_config.steering` 上给生成线程读；工具关闭时**照样**存在——插话能力
    #: 不能只挂在可为 None 的 runtime 上。None 只出现在"不是助手回合"的构造点。
    steering: Any = None
    #: K6B1 本回合的事件流水（`pet/assistant/turn_journal.py`）。同时挂在
    #: `provider_config.turn_journal` 上给生成线程写；面板用它记 offer/停止/恢复动作。
    #: None = 不是助手回合（角色/普通 AI 一个字节都不变）。
    journal: Any = None
    #: K7 本回合的用量计量器（`pet/assistant/usage.py`）。同时挂在
    #: `provider_config.usage_sink` 上给 provider 上报；None = 不是助手回合。
    usage: Any = None
    #: 9A2a 本回合的大结果溢出器（`pet/assistant/context_spill.py`）。同时挂在
    #: `provider_config.spill` 上给 provider；None = 不是助手回合 / 工具关闭。
    spill: Any = None
    #: P1-1 本回合的计划模式快照（`pet/assistant/plan_mode.PlanSnapshot`）。界面用它
    #: 显示徽标/计划卡，闸门用同一份事实判"能不能动手"。无计划模式时是 off 快照。
    plan_mode: Any = None
    #: B1 本回合的 runId（= 既有的回合身份 `user_message.message_id`）与它**开跑那一刻**
    #: 绑定的分支。写入侧按 runId 盖章（`session_view.stamp_for_write`）：迟到落盘的回答
    #: 盖的仍是这一条，新分支的读取器看不到它。非助手回合两者都是空串。
    run_id: str = ""
    branch_id: str = ""


# ---------------------------------------------------------------- 配置读数
#: 三个能力开关的**出厂缺省**，与 `pet/config.py` 的默认表逐位一致
#: （`chat_agent_tools` / `chat_agent_write_enabled` / `chat_agent_exec` 出厂都是 True，
#: 且 `Config` 载入时会把缺键归一成这三个值）。这里单独写一份只对"不是 `Config` 的
#: 配置面"（测试替身、headless 的轻量配置）起作用，但它必须给出同一个答案——否则
#: 同一次判断在两条路径上会得出不同结论，F01 的成因正是这个形状。
_SWITCH_DEFAULTS = {
    "chat_agent_tools": True,
    "chat_agent_write_enabled": True,
    "chat_agent_exec": True,
}


def _switch(value) -> bool:
    """一个开关值 → 布尔（字符串形态也算）。"""
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return bool(value)


def _tools_enabled(config) -> bool:
    return _switch(config.get("chat_agent_tools", _SWITCH_DEFAULTS["chat_agent_tools"]))


def _write_enabled(config) -> bool:
    return _switch(config.get("chat_agent_write_enabled",
                              _SWITCH_DEFAULTS["chat_agent_write_enabled"]))


def _exec_enabled(config) -> bool:
    return _switch(config.get("chat_agent_exec", _SWITCH_DEFAULTS["chat_agent_exec"]))


@dataclass(frozen=True)
class CapabilityFacts:
    """这一份配置**真正开着**的三个开关（B3：空态按真实能力说话）。

    三个位与装配侧读的是同一批键、同一套归一（见上面三个 `_*_enabled`），所以
    "建议里承诺的能力"与"回合里真能用的能力"不会各说一套。``exec`` 只有在工具开着
    时才可能生效（总开关关掉 = 没有运行环境），但这里**照实**报配置值，不做隐含推断：
    需要"工具+执行"的建议自己把两位都列上。

    **F01 起它同时是唯一的能力快照**：展示（`permission_summary` / 空态建议）、
    声明（设置页那三行）与执行（默认 Harness 引擎的实际策略，见
    `harness_session.capability_policy_env`）都从这一份读，不再各读一遍配置。
    """

    tools: bool = False
    write: bool = False
    exec: bool = False

    def allows(self, requires) -> bool:
        """这条要求集合现在是不是都满足（空集合 = 不需要任何能力）。"""
        flags = {"tools": self.tools, "write": self.write, "exec": self.exec}
        return all(flags.get(str(name), False) for name in tuple(requires or ()))

    def disabled(self) -> tuple:
        """用户**明确关掉**的能力（空元组 = 三个都开着）。"""
        flags = (("tools", self.tools), ("write", self.write), ("exec", self.exec))
        return tuple(name for name, enabled in flags if not enabled)


def capability_facts(config) -> CapabilityFacts:
    """读三个开关（**只读配置**：不联网、不探测 provider、不碰磁盘）。"""
    return CapabilityFacts(
        tools=_tools_enabled(config),
        write=_write_enabled(config),
        exec=_exec_enabled(config),
    )


def permission_summary(config) -> str:
    """顶部权限摘要的人话（**只报事实**，不承诺能力）。

    从 `capability_facts` 这一份快照派生（不是另读一次配置），所以摘要、空态建议与
    执行策略三者永远说同一件事。写与执行是**两个独立开关**：只开执行时必须报
    "可执行"——把"能跑命令"说成"只读"是反方向的错报，用户会以为自己点错了开关。
    """
    facts = capability_facts(config)
    if not facts.tools:
        return "工具已关闭"
    if facts.write and facts.exec:
        return "可写 · 可执行"
    if facts.write:
        return "可写"
    if facts.exec:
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


# ---------------------------------------------------------------- 三个根（B2）
@dataclass(frozen=True)
class WorkspaceFacts:
    """这一轮真正生效的**三个根**（写 / 执行 / 可读）与"改了还没重启"这件事。

    `work_record.workspace_id` 同时吃这三个根来算身份，而旧显示只看写根短名：
    执行器固定根与只读根一个字都不入显示，用户看到「工作区 桌面」就以为助手
    只碰桌面。本结构把**同一次解析**的三个根取出来给界面用，身份仍由
    `workspace_id_now` 算（不新造第二套工作区计算）。
    """

    #: 写根（写能力关闭时为空串）
    write_root: str = ""
    #: 执行器在本进程内固定的根（没装配执行器时为空串）
    exec_root: str = ""
    #: 可读根（有序；含写根，顺序本身是相对路径解析的权限语义）
    fs_roots: tuple = ()
    #: 配置里**追加**的可读根（出厂默认三目录不算：它们不该占顶栏）
    extra_roots: tuple = ()
    #: 写能力开着
    writable: bool = False
    #: 执行器根与当前写根不一致 → 改过工作区但没重启
    restart_pending: bool = False


def _resolve_write_root(config):
    """当前**权限**下的写根（写能力关闭 → None）。

    读数走 `_write_enabled`（唯一读取点，缺省与 `pet/config.py` 的出厂默认一致），
    而不是在这里再 `_flag(...)` 一遍：同一个开关两处读、两套缺省，正是"显示说只读、
    执行照写"的成因（F01）。

    **A1**：当 Harness 非 off 时，读已提交的 `startup_workspace/committed_workspace`
   （通过 `harness_session.startup_workspace`），而不仅仅看 `chat_agent_write_root`。
    执行器按启动时的写根装配，装配后不再随配置漂移：两个根不一致 = 配置改过、
    还没重启（写能力被关掉同样算不一致：执行器仍固定在旧根上工作）。
    """
    if not _write_enabled(config):
        return None
    try:
        from ..chat.agent_write import resolve_workspace_root
        from ..config import default_agent_write_root
        from .harness_session import engine_mode, startup_workspace

        # Harness 非 off 时，读已提交的 startup_workspace（优先 committed_workspace）
        if engine_mode(config) != "off":
            # startup_workspace 返回的是已规范的绝对路径字符串，直接返回
            return startup_workspace(config)

        # 旧引擎行为：只读 chat_agent_write_root
        return str(resolve_workspace_root(
            config.get("chat_agent_write_root", ""),
            default=default_agent_write_root()))
    except Exception:  # noqa: BLE001 - 解析失败按"没有写根"处理（与身份口径一致）
        return None


def _resolve_fs_roots(config):
    """(全部可读根, 配置里追加的可读根)。取不到就是空元组。

    只解析一次：出厂默认三目录每次重算 realpath 是白花钱（0.31 ms/次实测），
    "追加的根"用同一份解析结果与默认集合作差即可。
    """
    raw = config.get("chat_agent_fs_roots", "")
    try:
        from ..chat.agent_tools import fs_roots_from_config

        roots = tuple(fs_roots_from_config(raw))
    except Exception:  # noqa: BLE001 - 解析失败按"没有白名单"处理（不做误报）
        return (), ()
    if not str(raw or "").strip():
        return roots, ()
    try:
        from ..chat.agent_tools import default_fs_roots

        defaults = {_norm_path(item) for item in default_fs_roots()}
        return roots, tuple(root for root in roots if _norm_path(root) not in defaults)
    except Exception:  # noqa: BLE001
        return roots, ()


def _resolve_exec_root(config):
    """执行器**本进程内固定**的根（只读 peek，不装配、不探针、不恢复扫描）。

    启动第二刀：`peek_exec_runtime()` 只返回一个模块级全局，但 import
    `pet.chat.exec_runtime` 会连着把 `pet.agent_exec.*`（coordinator / executor /
    exe / port / recipes）拖进来，实测 78 ms——全部只为了顶栏一个字符串。所以先问
    `sys.modules`：这一层没被 import 过，就说明本进程**从来没有装配过**执行器
    （唯一的建立点是 `exec_runtime_for`，它在这个模块里），答案必然是"没有执行根"，
    与调用 `peek_exec_runtime()` 返回 `None` 逐位等价。
    """
    if "pet.chat.exec_runtime" not in sys.modules:
        return ""
    try:
        from ..chat.exec_runtime import peek_exec_runtime

        runtime = peek_exec_runtime()
        return str(getattr(getattr(runtime, "coordinator", None),
                           "workspace_root", "") or "")
    except Exception:  # noqa: BLE001 - 没有执行器 = 没有执行根（与未装配时一致）
        return ""


def _norm_path(value) -> str:
    """比较用的规范化形式（大小写/分隔符/相对段不参与判定）。

    **不**做 realpath：三个根都来自 `resolve_workspace_root` / `fs_roots_from_config`
    （本身已经 realpath 过），这里再解析一遍实测要 ~0.3 ms/路径——而顶栏每次重画
    都要比一次，不值得。
    """
    try:
        import os

        text = str(value or "").strip()
        return os.path.normcase(os.path.abspath(text)) if text else ""
    except (OSError, ValueError):
        return str(value or "").strip().lower()


def workspace_facts(config, harness_workspace=None) -> WorkspaceFacts:
    """算这一轮生效的三个根（**只读**：不装配执行器、不探针、不落盘）。

    ``harness_workspace`` 是**既有 Harness 实例此刻真正在用的执行根**（调用方只读
    `lane._assistant.workspace`，不新建服务、不 spawn、不探测）：

    * 非空 → 它就是本回合生效的执行根，**忽略** `_resolve_exec_root(config)`
      ——那个 peek 读的是旧 Chat 执行器（`pet.chat.exec_runtime`），默认引擎下永远
      空着或停在历史根上，拿它判"执行在哪儿"会把顶栏说成另一个目录；
    * 空（没有 lane / 还没建实例 / 字段读不到）→ 逐位保持旧行为，旧 Chat 那条路径
      不变（`_resolve_exec_root`）。

    ``restart_pending`` 用**同一个生效根**与配置里的写根比较（继续走 `_norm_path`），
    所以"实例在旧根、配置已改新根"就是「重启后生效」，「实例已经在新根」就不误报。
    """
    write_root = _resolve_write_root(config)
    fs_roots, extra_roots = _resolve_fs_roots(config)
    live_root = str(harness_workspace or "").strip()
    exec_root = live_root or _resolve_exec_root(config)
    # 执行器按启动时的写根装配，装配后不再随配置漂移：两个根不一致 = 配置改过、
    # 还没重启（写能力被关掉同样算不一致：执行器仍固定在旧根上工作）。
    restart_pending = bool(exec_root) and (
        _norm_path(exec_root) != _norm_path(write_root))
    return WorkspaceFacts(
        write_root=str(write_root or ""),
        exec_root=exec_root,
        fs_roots=fs_roots,
        extra_roots=extra_roots,
        writable=bool(write_root),
        restart_pending=restart_pending,
    )


def _short_label(path) -> str:
    """一个根 → 顶栏能用的短名（桌面根 → 「桌面」，其它 → 目录名）。"""
    try:
        from pathlib import Path

        text = str(path or "").strip()
        if not text:
            return ""
        name = Path(text).name
        if name.lower() == "desktop":
            return "桌面"
        return name or text
    except Exception:  # noqa: BLE001 - 短名取不到就退回原文
        return str(path or "").strip()


def workspace_label(config) -> str:
    """顶部一行用的工作区**短名**：桌面根 → 「桌面」，其它目录 → 目录名。

    不用完整路径：顶部是"一眼看清现在在哪儿干活"的事实条，不是路径栏（完整路径在
    设置抽屉的「写入工作区目录」那一行里，可改可复制）。
    """
    workspace = workspace_summary(config)
    if workspace == "只读（不可写）":
        return "只读"
    if workspace == "未设置":
        return workspace
    return _short_label(workspace) or workspace


def workspace_parts(config, *, facts=None) -> tuple:
    """顶栏那一行的**工作区片段**（短名；只在真的不同时才多说一句）。

    顺序即重要度：写根 → 执行根（与写根不同才说）→ 可读根（用户改过默认才说）
    → 待重启差异。三个根相同时这一行仍然只有一句「工作区 X」。
    """
    facts = workspace_facts(config) if facts is None else facts
    parts = [f"工作区 {_short_label(facts.write_root) if facts.writable else '只读'}"]
    if facts.exec_root and not facts.writable:
        parts.append(f"执行 {_short_label(facts.exec_root)}")
    elif facts.exec_root and _norm_path(facts.exec_root) != _norm_path(facts.write_root):
        parts.append(f"执行 {_short_label(facts.exec_root)}")
    if facts.extra_roots:
        labels = [label for label in (
            _short_label(root) for root in facts.extra_roots) if label]
        if labels:
            head = "/".join(labels[:2])
            more = len(labels) - 2
            parts.append(f"可读 {head}" + (f" 等 {len(labels)} 处" if more > 0 else ""))
    if facts.restart_pending:
        parts.append("重启后生效")
    return tuple(parts)


def workspace_line(config, *, facts=None) -> str:
    """顶栏那一行的工作区片段（`status_summary` 的第一段）。"""
    return " · ".join(workspace_parts(config, facts=facts))


def workspace_detail(config, *, facts=None) -> str:
    """工作区的完整依据（顶栏 tooltip）：三个根的绝对路径 + 待重启说明。

    顶栏只放短名，绝对路径与"为什么要重启"放这里——用户想核对就悬停。
    """
    facts = workspace_facts(config) if facts is None else facts
    lines = []
    if facts.writable:
        lines.append(f"写入根：{facts.write_root or '未设置'}")
    else:
        lines.append("写入根：无（写能力已关闭，助手不能落盘）")
    if facts.exec_root:
        note = ""
        if facts.restart_pending:
            note = ("　← 执行器工作区在本进程内固定（启动时装配），改了要重启应用才生效")
        lines.append(f"执行根：{facts.exec_root}{note}")
    else:
        lines.append("执行根：未装配（本进程还没有执行器）")
    if facts.fs_roots:
        lines.append("可读根：")
        lines.extend(f"　· {root}" for root in facts.fs_roots)
    else:
        lines.append("可读根：无（读工具没有白名单根）")
    return "\n".join(lines)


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


def status_summary(config, *, facts=None, include_workspace: bool = True) -> str:
    """顶部那一行**轻量事实**：模型 · 工作区（必要时追加一项能力事实）。

    4.5.0 UX 返工（用户："顶部别再是警句式的『权限 只读』"）：默认配置下这一行只有
    模型与工作区；只有用户真的关掉了什么，才追加「工具已关闭 / 只读」这类事实。
    执行开着时不再写「可执行」——那件事由顶部的「命令需确认」小 chip 说，和
    `permission_summary`（设置抽屉里那份完整摘要）各管一处，不重复喊。

    B2：工作区这一段由 :func:`workspace_parts` 给——写根 / 执行根 / 可读根 /
    待重启差异按"真的不同才说"进场，绝对路径与原因进 tooltip
    （:func:`workspace_detail`，面板在 `refresh_status` 里挂上）。
    `refresh_status` 只算一次 `workspace_facts` 再往下传：`resolve_workspace_root`
    一次约 6.6 ms（实测，见本批报告 §性能），顶栏重画不该为同一份事实付两遍。

    ``include_workspace=False``（细头那颗工作区按钮 + 它的浮层）：这一行不再重复工作区——
    它已经在细头那一格与浮层里说过了（那里还能复制绝对路径）。此时这里只剩"用户真的
    关掉了什么"这类能力事实。默认 True 保持旧的显示合同不变。
    """
    # 复审 P2：顶栏只留对普通用户有意义的那一项（模型名进 tooltip，见 panel.refresh_status）
    parts = [workspace_line(config, facts=facts)] if include_workspace else []
    if not _tools_enabled(config):
        parts.append("工具已关闭")
    return " · ".join(parts)


def provider_config_for(config):
    """本轮 provider 配置：AI 对话的 active provider + 解析出的凭据。

    凭据走 `Config.resolve_api_key`（系统钥匙串优先），与聊天窗同一条链。
    """
    provider = config.chat_settings().active_config
    resolve_provider_key_soft(config, provider)
    # D6：备选 provider 的凭据**只在真的要降级时**才解析（`providers.fallback_configs`
    # 调这个回调）。这里注入的是同一个既有入口，不新造第二条凭据链；稳态一次都不读钥匙串。
    provider.fallback_key = config.resolve_api_key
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


def _screen_access_for_turn(is_assistant_session: bool):
    """本回合的抓屏适配器；**非助手回合恒 None**（普通 AI/角色扮演/调度器逐调用不变）。

    工厂在 `pet.assistant.screen`：它只在 GUI 线程、且进程里真有 QGuiApplication
    时才造（否则返回 None 并写一行原因），抓屏本体仍由 `pet/chat/screen_access.py::
    QtScreenAccess` 提供——这里不复制一份抓屏逻辑。
    """
    if not is_assistant_session:
        return None
    try:
        from . import screen as assistant_screen

        return assistant_screen.build_screen_access()
    except Exception:  # noqa: BLE001 - 屏幕感知是旁路，装配失败不得阻断回合
        log.warning("屏幕感知装配失败（本回合没有屏幕工具）", exc_info=True)
        return None


def _release_screen_access(access) -> None:
    """这一回合不保留抓屏适配器时显式释放（工具关闭 / 装配回退）。"""
    if access is None:
        return
    try:
        from . import screen as assistant_screen

        assistant_screen.release(access)
    except Exception:  # noqa: BLE001 - 释放是旁路，任何畸形都不得阻断回合
        log.warning("屏幕感知释放失败（不影响回合）", exc_info=True)


# ---------------------------------------------------------------- 装配
def prepare_turn(
    config,
    *,
    user_text,
    session=None,
    memory=None,
    now=None,
    display_text=None,
    memory_extract_text=None,
    image_payloads=None,
    user_message=None,
    recovery_text=None,
    ask_user=None,
    write_confirmer=None,
) -> TurnPlan:
    """把一次用户输入装成可发送的回合。

    - `session` 省略时取命名空间里最近的会话，没有就新建（**不落盘**）；
    - `memory` 省略时用助手自己的 `ChatMemory`；
    - `display_text` 省略时与 `user_text` 相同：**喂给模型的那段**可以带附件内容
      （读文件、贴图），落盘/上屏那句只写用户看得懂的话（附件名 + 原话）；
    - `memory_extract_text`（4.5.0 P0-1 记忆隐私）：**用户看得见的那句原话**，只用于回复后的
      档 B 记忆提炼（`ProviderConfig.memory_extract_text`，运行时字段、不落盘）。它必须
      与"喂给模型的那段"分开：`user_text` 里带着附件正文（文件内容 / PDF / Word 正文），
      那些字**不是用户说的话**，提炼进记忆就等于把附件内容写进长期档案。省略时退回
      上屏那句（`display_text`）——仍然不含附件正文，只可能带上附件名；
    - `image_payloads`（既有 `image_url` 段，见 `pet/chat/attachments.py`）挂到
      本轮 user 消息上，与 AI 对话**同一段形状**（`{"type": "text"}` + 若干
      `{"type": "image_url"}`），走同一条 vision 通道；
    - `user_message`（K6A）：**既有的**用户消息对象。迟到补充自动转成的后续回合用它，
      这样"后续回合"沿用原来的消息身份（`turn_uid`、工作记录归属、`U0,A0,S1` 顺序），
      既不伪造一条新用户输入，也不重复 append；
    - `recovery_text`（K6B1）：**调用方已渲染并包好不可信信封**的"上一回合未完成"
      恢复段。只有用户点了「继续」才会传；None/空 = 输出与没有恢复时逐字节相同；
    - `ask_user`（本批）：`ask_user` 工具的**呈现器**——`presenter(question, ticket)`，
      由界面注入（助手面板传 `_AskUserBridge`）。**默认 None = 这条路上没人能回答**，
      工具因此会立刻拒绝并说明理由（`ask_no_surface`）：聊天窗、角色扮演、调度器与
      全部既有调用点都是这个默认值，所以它们的行为与接界面之前逐调用一致。
      装配与判定都不在这里（内核在 `pet.chat.agent_ask`），本参数只负责把它一路带到
      运行环境；
    - `write_confirmer`（2026-10-31 写授权）：写文件的**确认面**——`confirmer(tool, kind, path)
      -> bool`，由界面注入（助手面板传 `pet.assistant.write_confirm.WriteConfirmBridge`）。
      **默认 None = 这条路上没有确认面**：写授权要确认的那一次工具立刻拒绝并说明理由
      （`no_surface`，一个字节都不写）。装配与判定都不在这里（内核在
      `pet.chat.exec_trust` + `pet.chat.agent_write`），本参数只负责一路带到运行环境。
    - 落盘与发送都不在这里（面板在 send 前后各做一次，失败可观测）。
    """
    text = str(user_text or "").strip()
    settings = config.chat_settings()
    provider_config = provider_config_for(config)

    current = session or _latest_or_new(config, provider_config.provider_id)
    persona = resolve_persona(_persona_raw(config))
    # 会话里存"本轮实际生效的那份人设"，重开会话时能看出当时是谁在说话。
    current.system_prompt = persona
    is_assistant_session = str(current.character_id or "") == session_view.character_id()

    shown = text if display_text is None else str(display_text or "")
    user_message = user_message or ChatMessage("user", shown or text)
    # B2：历史只取**活动分支**看得到的那些（`visible_messages` 是唯一读取器）。旧会话没有
    # 分支记录时它就是原样全部消息，所以请求与改造前逐字节相同；非助手会话不看这份记录。
    # 本地命令消息（origin="command"）不进模型上下文。
    history = (session_view.model_history(config, current) if is_assistant_session
               else list(current.messages))
    # B1：本回合的 runId（沿用既有的回合身份 `user_message.message_id`，与 journal /
    # steering / 工作记录同一个值）在**开跑这一刻**绑定活动分支。写入侧据此盖章，所以
    # "撤回之后旧回合的迟到回答"仍落在原分支上。
    session_view.flush_branch_records()      # 上一轮没写进盘的分支记录，这一轮补上
    run_id = str(user_message.message_id or "")
    branch_id = (session_view.open_run(config, current, run_id) if is_assistant_session else "")

    # 4.5.0 P0-1（记忆隐私）：把**用户看得见的那句原话**显式交给 `ChatService` 的档 B
    # 提炼。不注入的话它会从"最后一条纯文本 user 消息"反推，而助手那条消息是
    # `request_text`（用户原话 + 附件正文），附件的文件内容就会被当成对话记进记忆。
    # 缺省退回 `shown`（上屏那句）：仍然不含附件正文/图片 base64/工具输出，只可能带附件名。
    # 这是运行期注记（`ProviderConfig.to_dict` 明确 pop 掉），磁盘上的 provider 形状不变。
    provider_config.memory_extract_text = shown if memory_extract_text is None else str(memory_extract_text)

    # K6A 忙时插话队列。挂两条路：`TurnPlan.steering` 给面板（offer），
    # `provider_config.steering` 给生成线程（在 planner / 最终回答前的安全边界 drain）。
    # 工具关闭、runtime 为 None 时**照样存在**——插话能力不能只挂在可选的运行环境上。
    # 模式与 K1 的 `work_recorder` 一致：运行期注记，不落盘、不改变请求形状。
    steering = steering_mod.SteeringQueue(
        user_message.message_id,
        session_id=str(getattr(current, "session_id", "") or ""),
    )
    provider_config.steering = steering

    enabled = bool(config.get("chat_memory_enabled", True))
    mem = memory if memory is not None else session_view.memory(config)
    # 启动第二刀：`pet.chat.memory` 跟着 `pet.proactive` / `session_store` 一起进来，
    # 但它只服务这一行——函数级 import，让打开助手时不必为它付钱（后台预热会替
    # 首次发送备好；预热没跑完就地 import，行为与改动前一致）。
    from ..chat.memory import memory_payload

    payload = memory_payload(mem, enabled)

    # 滚动摘要：只影响发送侧（原文照旧留在会话里）；关掉就完全按"没有摘要"走。
    auto_compact = bool(config.get("chat_auto_compact", True))
    summary_data = current.summary if isinstance(current.summary, dict) else {}
    summary_block = ""
    covered: set = set()
    if auto_compact:
        summary_block = render_summary_block(summary_data.get("text"))
        if summary_block:
            covered = set(summary_data.get("covered") or ())
    # K2：后台摘要还在途/刚失败时，装配口不许同步等待，也不许把被裁历史静默丢掉。
    # 只读进程内状态（微秒级），把“未完成/失败”事实交给确定性降级段标注。
    #
    # 状态**不能**挂在「还没有摘要」上：已经有旧摘要、而本批（第 41 条起）历史还没被
    # 它覆盖时，降级段照样会出现，这时候不标状态就等于把"本次摘要为什么没上来"藏了
    # 起来。这里一律读状态，`build_assistant_messages` 只在真的渲染降级段时才用它，
    # 所以「没有降级覆盖」的回合不会凭空多出压缩字样；`chat_auto_compact=False`
    # 连读都不读，行为与旧版逐字节相同。
    coverage_state = ""
    coverage_failure = ""
    if auto_compact:
        state = compaction_state(current.session_id)
        # 9A2b：熔断事实（连续失败到上限 / 压了等于没压）也要在降级段里说清楚，
        # 否则"这次为什么没有摘要"只剩一句泛泛的"没有被模型摘要覆盖"。
        guard = guard_for(state)
        if state.state == "inflight":
            coverage_state = "inflight"
        elif guard.reason == GUARD_FAILURE_STREAK:
            # 连续失败到上限：比"上一次失败"更强的结论是"已经不再重试了"。
            coverage_state = guard_status(guard)
        elif state.state == "failed":
            coverage_state = state.state
            coverage_failure = state.failure
        elif guard.reason:
            coverage_state = guard_status(guard)

    # K3（任务账本）：只在会话属于助手命名空间时装配"账本落点 + 账本工具"。两者的
    # 默认值（None / ()）让聊天窗、角色扮演与所有既有调用点的运行环境逐调用不变。
    # K7（计量）：本回合的用量 sink 只挂在助手回合上——归属由 (namespace, 实例, 会话,
    # 回合) 四元组定，角色扮演/普通 AI 的 provider_config 上没有它，一个 token 都进不来。
    usage_meter = None
    if is_assistant_session:
        try:
            usage_meter = usage_mod.UsageMeter(
                config,
                session_id=current.session_id,
                turn_id=user_message.message_id,
                instance_id=getattr(config, "instance_id", "") or "",
            )
            provider_config.usage_sink = usage_meter
        except Exception:  # noqa: BLE001 - 计量是旁路，畸形配置不得阻断回合
            log.warning("用量计量装配失败（本回合没有计量）", exc_info=True)
            usage_meter = None
    plan_path = None
    plan_tools: tuple = ()
    spiller = None
    #: P1-1 计划模式：状态只在磁盘那一个 JSON 里（进程内不留影子副本）。快照每回合
    #: 读一次；`off` 时下面三样全为空 —— 注入段/闸门/工具都不出现，请求与旧版逐字节
    #: 相同（`plan_tools` 也不多一项）。
    plan_mode_snapshot = None
    plan_mode_gate = None
    if is_assistant_session:
        try:
            plan_path, plan_tools = plan.plan_face(
                config, current.session_id, character_id=current.character_id)
        except Exception:  # noqa: BLE001 - 账本装配是旁路，畸形/IO 都不得阻断回合
            plan_path, plan_tools = None, ()
        try:
            plan_mode_snapshot = plan_mode.snapshot(
                config, current.session_id, character_id=current.character_id)
        except Exception:  # noqa: BLE001 - 计划模式是旁路，畸形/IO 都不得阻断回合
            plan_mode_snapshot = None
        if plan_mode_snapshot is not None and plan_mode_snapshot.state != plan_mode.STATE_OFF:
            try:
                plan_mode_gate = plan_mode.readonly_gate(
                    config, current.session_id, character_id=current.character_id)
                submit_tool = plan_mode.make_submit_tool(
                    config, current.session_id, character_id=current.character_id)
            except Exception:  # noqa: BLE001 - 闸门/工具装配失败 = 退回没有计划模式
                log.warning("计划模式装配失败（本回合按没有计划模式处理）", exc_info=True)
                plan_mode_gate = None
                submit_tool = None
            # 工具面只在**规划/等批准**两态挂：off 与 executing 都不会多出一个工具，
            # 模型的工具清单因此不会无谓地漂（也省下 schema 的 token）。
            if submit_tool is not None and plan_mode.submit_tool_available(plan_mode_snapshot):
                plan_tools = (*plan_tools, submit_tool)
        # 9A2a：大工具结果的溢出器与回查工具（**只在助手回合**装配；普通 AI/角色扮演
        # 连目录都不存在）。工具与溢出器共用同一个实例：预览里给出的 id 就是它发出的。
        try:
            spiller = context_spill.make_spiller(
                config,
                session_id=current.session_id,
                turn_id=user_message.message_id,
                character_id=current.character_id,
            )
        except Exception:  # noqa: BLE001 - 溢出是旁路，任何畸形都不得阻断装配
            log.warning("工具结果溢出装配失败（本回合没有回查）", exc_info=True)
            spiller = None
        if spiller is not None:
            plan_tools = (*plan_tools, *context_spill.lookup_tools(spiller))

    # 启动第二刀：工具面（`pet.chat.agent_tools` → docx / exec / urllib 一整串）是打开
    # 路径上最贵的一段，也是**每个回合都要**的一段。挪到函数级 import，让打开助手
    # 不必为它付钱；首帧之后的后台预热会把同一批模块先备好，所以首次发送通常不再
    # 付这份钱（预热没跑完就地 import，行为与改动前一致，不假装已经就绪）。
    from ..chat.agent_tools import build_agent_runtime, wrap_untrusted

    # 回合级回退快照的边界（写工具落盘前后各问它一次，见 `pet.chat.rewind_scope`）。
    # 只有助手命名空间的会话才有：`rewind_dir` 对别的命名空间返回 None，那条链上
    # 一个目录都不会建，聊天窗/角色扮演的工具面因此逐调用不变。
    # 函数级 import：`turn_rewind` 是纯 stdlib 的旁路模块，但打开助手的冷路径上不该
    # 为一个"这一轮可能根本不写文件"的能力付 import 钱（与本文件其余几处同一口径）。
    rewind_sink = None
    if is_assistant_session:
        from . import turn_rewind

        try:
            rewind_sink = turn_rewind.TurnRewind(
                config,
                session_id=current.session_id,
                turn_id=user_message.message_id,
                character_id=current.character_id,
            )
        except Exception:  # noqa: BLE001 - 快照装配是旁路，任何畸形都不得阻断回合
            log.warning("回合快照装配失败（本回合不可回退）", exc_info=True)
            rewind_sink = None
        if rewind_sink is not None and not rewind_sink.enabled:
            rewind_sink = None

    # 屏幕感知（4.5.0 助手看屏）：**助手回合唯一的注入点**。适配器在 GUI 线程现造，
    # 生命期跟着本回合的运行环境（`TurnPlan.runtime` 是它唯一的持有者，回合收口时
    # 面板丢下运行环境 ⇒ 一起释放）；造不出来（没有 QApplication / 不在 GUI 线程）
    # 就一个屏幕工具都不挂，`agent_screen` 那边的门控本身也是 fail-closed。
    # 非助手会话（普通 AI / 角色扮演）一个字节都不变：这里直接给 None。
    screen_access = _screen_access_for_turn(is_assistant_session)
    runtime = build_agent_runtime(
        config,
        session_view.character_id(),
        turn=user_message.message_id,
        session=current.session_id,
        plan_path=plan_path,
        plan_tools=plan_tools,
        rewind=rewind_sink,
        plan_mode_gate=plan_mode_gate,
        ask_user=ask_user,
        write_confirmer=write_confirmer,
        screen_access=screen_access,
    )
    if runtime is None:
        # 工具总开关关掉时运行环境为 None：账本面（路径 + 工具）一起不挂，
        # TurnPlan 与没有本批时逐字段一致，注入侧也就没有这一段。抓屏适配器此时
        # 没有任何消费者，显式收口（不靠"反正会被回收"）。
        plan_path, plan_tools = None, ()
        spiller = None
        _release_screen_access(screen_access)
        screen_access = None
    elif spiller is not None and getattr(runtime, "plan_path", None) is None:
        # 注册表只按「有没有账本落点」决定挂不挂 plan_tools（`agent_tools.agent_registry`
        # 的既有判据，核心侧本批不许改）。落点缺失而溢出器还在，就会发出"给了 id 却没有
        # 回查工具"的预览——那比不溢出更糟。宁可整条机制不启用，回到旧的有界截断。
        spiller = None
    elif spiller is not None:
        # 9A2a：工作区身份决定"这条记录还能不能按当前权限解释"，与工作记录同一口径；
        # 清洗用的根也来自同一个 runtime（写根 + 只读根）。
        try:
            spiller.bind_workspace(
                work_record.workspace_id_for_runtime(runtime),
                write_root=getattr(runtime, "write_root", None),
                fs_roots=getattr(runtime, "fs_roots", ()) or (),
            )
            provider_config.spill = spiller
        except Exception:  # noqa: BLE001 - 绑定失败=本回合不溢出（旧行为）
            log.warning("工具结果溢出绑定失败（本回合不溢出）", exc_info=True)
            spiller = None

    # K1：上一回合的真实工具工作记录。只在工具真的开着、且会话属于助手命名空间时
    # 读取/注入；工具关闭时下面的 record_text 永远是空串，请求逐字节回到旧行为。
    exec_coordinator = getattr(runtime, "exec_coordinator", None) if runtime is not None else None
    # 执行器的固定根：装配后改配置不换实例，执行结果必须按这个根归因/计算身份，
    # 不能借当前配置里的 write_root。
    exec_root = (
        getattr(exec_coordinator, "workspace_root", None)
        if exec_coordinator is not None else None
    )
    if not str(exec_root or "").strip():
        exec_root = None
    # P1：按**已落盘**的执行/写授权档位渲染安全事实，并读工作区根的
    # AGENTS.md / CLAUDE.md（有界、拒绝链接逃逸、套不可信信封）。工具关掉或非助手
    # 会话时两段都为空：请求与旧行为逐字节相同。任何装配异常只丢注入，不阻断回合。
    security_text = ""
    workspace_text = ""
    if runtime is not None and is_assistant_session:
        try:
            from ..chat.exec_trust import trust_mode_persisted, write_trust_persisted
            from .prompt import (
                WORKSPACE_CONTEXT_HEAD,
                read_workspace_instructions,
                security_context,
            )

            facts = capability_facts(config)
            workspace_root = getattr(runtime, "write_root", None) or exec_root or ""
            security_text = security_context(
                trust_mode_persisted(config),
                write_trust_persisted(config),
                workspace=str(workspace_root or ""),
                write_enabled=facts.write,
                exec_enabled=facts.exec,
            )
            instructions = read_workspace_instructions(workspace_root)
            if instructions:
                # 段头由本模块加（本地系统文案），文件正文才进不可信信封：顺序是
                # 【工作区说明】 → 信封头 → AGENTS/CLAUDE 正文 → 信封尾。
                workspace_text = (
                    WORKSPACE_CONTEXT_HEAD + "\n" + wrap_untrusted(instructions))
        except Exception:  # noqa: BLE001 - 注入是旁路，任何畸形都不得阻断装配
            log.warning("授权/工作区说明装配失败（本回合不注入）", exc_info=True)
            security_text = ""
            workspace_text = ""
    record_text = ""
    if runtime is not None and is_assistant_session:
        try:
            records = work_record.load_records(
                config,
                current.session_id,
                character_id=current.character_id,
                workspace_hash=work_record.workspace_id_for_runtime(runtime),
            )
            block = work_record.render_for_prompt(
                records, current_turn_id=user_message.message_id
            )
        except Exception:  # noqa: BLE001 - 工作记录是旁路，任何畸形都不得阻断装配
            record_text = ""
        else:
            if block:
                # 工具资料继续是不可信内容：与 provider 的 notes 用同一个信封。
                record_text = wrap_untrusted(block)

    # K3 + 9A3：本会话**未完成**的任务账本（完成项留盘给活动/界面看，不再反复注入）。
    # 9A3 起不再"每个助手回合都塞一遍"：只在有理由时重锚（`plan.anchor_decision`）。
    # 判定是纯函数；这里只负责把三个输入拿出来（上一回合插话的**真实 drain 结果**、
    # 本回合有没有恢复段、以及账本当前指纹），并在不注入时保持 `plan_text = ""`
    # （= 与"没有账本"逐字节相同）。
    recovers = bool(str(recovery_text or "").strip())
    plan_text = ""
    anchor_reason = ""
    if runtime is not None and plan_path is not None:
        # 只认 `SteeringQueue.injected()`（commit 成功的那批）；offer/claim 都不算，
        # 读不到就退化成"不认这条理由"（宁可多注入一次，不许假报）。
        steered = plan.note_turn_steering(current.session_id, steering)
        ledger: list = []
        decision = None
        try:
            ledger = plan.load_items(
                config, current.session_id, character_id=current.character_id)
            decision = plan.anchor_for_turn(
                current.session_id, ledger, steered=steered, recovered=recovers)
        except Exception:  # noqa: BLE001 - 判定是旁路：异常时退回"照旧注入"
            log.warning("任务账本重锚判定失败（本回合退回旧行为）", exc_info=True)
            decision = None
        if decision is None or decision.inject:
            try:
                plan_block = plan.render_for_prompt(ledger)
            except Exception:  # noqa: BLE001 - 账本是旁路，任何畸形都不得阻断装配
                plan_block = ""
            if plan_block:
                plan_text = wrap_untrusted(plan_block)
                anchor_reason = decision.reason if decision is not None else ""
        # 审计事实：本回合是否注入、理由码、两个输入信号。只记会话 id 与闭集状态，
        # 不记账本正文。
        log.info(
            "任务账本重锚 session=%s inject=%s reason=%s steered=%s recovered=%s",
            current.session_id, bool(plan_text), anchor_reason or "-",
            bool(steered), recovers)

    # K6B1：恢复段只在用户点了「继续」时才有；空 = 输出与没有恢复时逐字节相同。
    recovery_block = ""
    if str(recovery_text or "").strip():
        # 恢复段里的工具名/调用 id 来自本机流水，仍按"工具资料"同一条纪律套信封。
        recovery_block = wrap_untrusted(str(recovery_text).strip())
    pending_history = uncovered_messages(history, covered) if covered else history
    messages = build_assistant_messages(
        user_text=text,
        history=pending_history,
        persona_raw=persona,
        include_custom_persona=True,
        memory_payload=payload,
        summary_text=summary_block,
        work_record_text=record_text or None,
        plan_text=plan_text or None,
        recovery_text=recovery_block or None,
        now=now,
        settings=settings,
        cover_trimmed=auto_compact,
        degrade_state=coverage_state,
        degrade_failure=coverage_failure,
        security_text=security_text or None,
        workspace_text=workspace_text or None,
        model_name=getattr(provider_config, "model", ""),
        model_base_url=getattr(provider_config, "base_url", ""),
        model_protocol=getattr(provider_config, "protocol", ""),
    )
    if image_payloads:
        # 与 AI 对话同一条形状（`pet/chat/window_base.py::ChatWindowView._begin_generation`）：文本段 +
        # 若干 image_url 段。最后一条一定是本轮 user 消息，正文换成多段。
        messages[-1]["content"] = [{"type": "text", "text": text}, *image_payloads]

    # P1-1：计划模式说明插在**时间块之前**（段序：任务安全规则 → … → 时间块）。
    # 说明来自本地定长模板、正文在不可信信封里；`state == off` 时 `render_for_prompt`
    # 返回空串，这里一次都不改 messages —— 没有计划模式的请求逐字节不变。
    if runtime is not None and plan_mode_snapshot is not None:
        try:
            plan_mode_block = plan_mode.render_for_prompt(plan_mode_snapshot)
            if plan_mode_block:
                messages = plan_mode.apply_to_messages(messages, plan_mode_block)
        except Exception:  # noqa: BLE001 - 注入是旁路：失败就等于这一回合没有计划模式
            log.warning("计划模式注入失败（本回合不注入）", exc_info=True)

    provider_config.agent = runtime
    if runtime is not None and is_assistant_session:
        provider_config.planner_context = messages[0]["content"].removeprefix(persona).strip()
    # K6B1：planner 也必须看到"上一轮没做完、先核对、不要重放"——它才是决定
    # "要不要再调一次同一个写工具"的那一步。与 K1 的 `work_record_text` 同一条路
    # （运行期注记，不落盘）；没有恢复段时逐字节不变。
    if recovery_block:
        provider_config.recovery_text = recovery_block
    recorder = None
    if runtime is not None and is_assistant_session:
        recorder = work_record.WorkRecorder(
            config,
            session_id=current.session_id,
            turn_id=user_message.message_id,
            character_id=current.character_id,
            write_root=runtime.write_root,
            fs_roots=runtime.fs_roots,
            exec_root=exec_root,
        )
        # provider 从同一个 config 对象取这两个可选钩子：没有它们时逐调用不变
        # （聊天窗/角色扮演/工具关闭都不会挂）。
        provider_config.work_record_text = record_text
        provider_config.work_recorder = recorder
    # K6B1：本回合的事件流水。工具关掉也照样有——"没有工具动作"也是要能恢复的事实；    # 只有**不是助手会话**时才没有（角色/普通 AI 逐字节不变）。
    journal = None
    if is_assistant_session:
        try:
            journal = turn_journal.TurnJournal(
                config,
                session_id=current.session_id,
                turn_id=user_message.message_id,
                character_id=current.character_id,
                workspace_id=work_record.workspace_id_for_runtime(runtime),
            )
        except Exception:  # noqa: BLE001 - 流水装配是旁路，任何畸形都不得阻断回合
            log.warning("回合流水装配失败（本回合没有journal）", exc_info=True)
            journal = None
        if journal is not None and journal.enabled:
            provider_config.turn_journal = journal
        else:
            journal = None
    return TurnPlan(
        session=current,
        user_message=user_message,
        messages=messages,
        provider_config=provider_config,
        runtime=runtime,
        summary_text=summary_block,
        covered=frozenset(covered),
        work_record=recorder,
        plan_path=plan_path,
        steering=steering,
        journal=journal,
        usage=usage_meter,
        spill=spiller,
        plan_mode=plan_mode_snapshot,
        run_id=run_id,
        branch_id=branch_id,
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
        # 摘要是**提示词可见**的写入者（它的正文会作为 `summary_text` 再进请求），所以它读的
        # 也必须是同一条 canonical 历史：否则被撤回那句会顺着摘要回到下一次请求里。
        messages=session_view.model_history(config, plan.session),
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


def workspace_id_now(config) -> str:
    """**当前权限**下的工作区身份（只读：不装配执行器、不探针、不恢复扫描）。

    恢复卡要回答"那一轮的工作区和现在是不是同一个"。`prepare_turn` 那边用的是
    `work_record.workspace_id_for_runtime(runtime)`；这里必须算出**同一个**值，否则
    "工作区变过"这条事实会误报或漏报。为了不提前装配执行器（那会真的起自检），
    这里用 `peek_exec_runtime()` 读已有实例的执行根，并按 `build_agent_runtime`
    同一条口径解析写根与只读根。两者相等由
    `tests/test_assistant_recovery_panel.py::test_workspace_identity_matches_the_turn_side
    side` 钉住。

    B2：三个根由 :func:`workspace_facts` 统一解析（显示与身份**同一份**解析结果，
    不新造第二套工作区计算）。
    """
    facts = workspace_facts(config)
    return work_record.workspace_id(
        facts.write_root or None,
        fs_roots=facts.fs_roots,
        exec_root=facts.exec_root or None,
    )
