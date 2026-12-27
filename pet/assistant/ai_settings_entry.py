# -*- coding: utf-8 -*-
"""「AI 与助手」五页的**装配**（W16-ENTRY → 2026-11-17 W63 起住在页面里）。

## 先说这一版的事实：**已不再打开独立窗口**

用户口径（原话）：「**不许再额外弹窗处理任何东西，一切都在「肥鱼助手」这个页面里显示与
完成**」。所以 W16-ENTRY 那一版"抽屉里一枚「打开」按钮 → 一扇 `QDialog`"已经拆掉：

- 五页住进面板 `PAGE_SETTINGS` 的**页内宿主** `pet/assistant/settings_host.py`
  （左列竖排分类、右列当前分类正文），`assemble()` 是两边共用的那一份装配；
- `open_window()` 保留但**产品内没有任何调用点**（只剩工具、截图脚本与那几组"窗口装配面"
  的自测）。它的文档字符串里写着这件事，`tests/test_assistant_ai_window_entry.py` 钉着
  "点设置之后 `open_window` 一次都没被调用"。
- 抽屉那一行只发一个信号（`AssistantSettingsDrawer.ai_pages_requested`），面板把它接到
  宿主的「模型与连接」那一类上——**同一个页面内换分类**，不是开新面。

## 为什么当初要这个模块

W14/W15 两批都登记着同一处缺口：窗口本体（`pet/assistant/ai_settings.py`）、技能页与 MCP
页（`agent_pages.py`）都已经可装配、可渲染、各自有单测，但**产品里没有任何代码构造那扇
窗**——`AiSettingsClient` 全树零构造，用户在当时的构建里点不到它们
（`evidence/45/H0-W14-CONFIG-WIRE-2026-11-16.md` X2、`H0-W15-D4-SKILLS-MCP` U1）。
那一版把入口接在助手设置抽屉里；今天入口还在同一处，只是"打开的东西"从一扇窗变成了
同一页里的一个分类。

## 连接从哪来（唯一一份实现）

不新起 serve：一条连接一个 store lease，多起一个只会互相撞锁。这里沿面板**已经建出来的
那条接线**（`ModeChipMixin._config_link()`，`:341`），拿不到就给五页一条"读不到设置"的
连接——五页照常装配、每一页写明原因，而不是拒绝装配或者画一份空白当默认。

## 五页从哪来

窗口自带前两页（模型与连接 / 工作区与执行）；本模块按 §15.1 的顺序补上记忆、技能、
MCP：技能与 MCP 两页由 `agent_pages.extra_pages` 装配（那一份实现只有一处），记忆页在
`pet/assistant/memory_page.py`。**顺序与设计一致**，加页不需要动窗口的判据。

第六页「后台目标」2026-11-30 撤掉了（用户否掉那张表单，要的是"任务过程中自动触发"）：
判据层 `pet/assistant/goal_page.py` 的 `GoalCard` / `GoalPage` 由对话里的目标条复用，
设置页不再装配它。

## 样式从哪来（W61）

`AiSettingsWindow` 是 `QDialog`，页内嵌进来时本可以靠继承，但 `open_window` 那条路
（工具/自测）没有 parent ⇒ 那就是两套视觉语言。所以 `assemble()` 里显式挂**同一份**
样式表（`theme.stylesheet` 是面板 `load_stylesheet` 的唯一实现），两条路径逐字同一套
令牌/圆角/选中态；页内嵌进来时宿主再把它的页签栏藏掉（分类改由左列驱动）。
"""

from __future__ import annotations

import logging
import threading
from typing import Any

log = logging.getLogger(__name__)

#: 入口按钮的对象名（测试与无障碍用它找控件，不靠私有属性）。
ENTRY_OBJECT_NAME = "assistantAiSettingsBtn"

#: 装载那扇窗的宿主属性：在**打开它的那个控件**上（抽屉），这样面板回收时它跟着走。
WINDOW_ATTR = "_ai_settings_window"

WINDOW_TITLE = "AI 与助手"

#: 第三页（记忆）。技能 / MCP 的页名由 `agent_pages` 给，这里不复制那份常量。
MEMORY_TITLE = "记忆"

#: 没有活连接时状态行读到的那句话。它是"为什么读不到"，前面那句"读不到设置："
#: 由窗口自己加（`AiSettingsWindow.reload`），所以这里不重复。
NO_CONNECTION_REASON = (
    "执行引擎未连接。本机已有配置会尽量只读显示；保存时会尝试恢复同一配置服务，"
    "失败会保留你的草稿，可以稍后重试。"
)


class UnavailableLink:
    """没有活连接时交给窗口的那条"连接"：每次调用都如实说读不到。

    形状与 `HarnessConfigLink` 相同（`call(method, params)`），所以窗口与客户端不用为
    "连不上"写第二套分支——它们照常调用，然后把异常的那句话显示在状态行上。
    """

    def __init__(self, reason: str = NO_CONNECTION_REASON):
        self.reason = str(reason)

    def available(self) -> bool:
        return False

    def call(self, method: str, params: Any = None) -> Any:
        raise RuntimeError(self.reason)

    def close(self) -> None:
        return None


# ---------------------------------------------------------------------------
# 宿主与连接
# ---------------------------------------------------------------------------

#: 认宿主的两种既有钩子：模式位那套 `_config_link()`，或面板的 `_harness_lane` 字段。
_HOST_HOOKS = ("_config_link", "_harness_lane")


def host_of(widget: Any):
    """沿控件树找到"能给出配置连接"的那个宿主（找不到返回 ``None``）。

    为什么走控件树而不是要求调用方传进来：面板构造抽屉时只给 `(config, parent)`，加一个
    参数就是动 `panel.py`（余量 0）。而 `ModeChipMixin._config_link()` 已经是从面板取连接的
    既有缝，本模块复用它——不复制第二份"怎么拿到那条连接"的判断。
    """
    node = widget
    seen = 0
    while node is not None and seen < 64:
        for hook in _HOST_HOOKS:
            try:
                if getattr(node, hook, None) is not None:
                    return node
            except Exception:  # noqa: BLE001 - 属性读不出来就当它不是宿主
                continue
        node = node.parentWidget() if hasattr(node, "parentWidget") else None
        seen += 1
    return None


def link_for(widget: Any):
    """这一屏到配置服务的那条连接；拿不到返回 ``None``（不编一个假的）。"""
    host = host_of(widget)
    maker = getattr(host, "_config_link", None) if host is not None else None
    if not callable(maker):
        return None
    try:
        return maker()
    except Exception as error:  # noqa: BLE001 - 拿不到接线就是没有这一半
        log.info("「AI 与助手」窗口拿不到配置连接：%s", error)
        return None


def current_session_id(widget: Any, override: str | None = None) -> str:
    """这个控件所在的那条会话（显式给的 → 宿主 → 空串 = 没有这一维）。"""
    given = str(override or "").strip()
    if given:
        return given
    host = host_of(widget)
    for name in ("current_session_id", "_current_session_id"):
        getter = getattr(host, name, None) if host is not None else None
        if not callable(getter):
            continue
        try:
            value = str(getter() or "").strip()
        except Exception:  # noqa: BLE001 - 问不出来就是没有这一维
            continue
        if value:
            return value
    return ""


_MISSING = object()


def _existing_client(assistant: Any, connection: Any):
    """只用已经握上的连接；不在这里调 `assistant.client()` 懒建进程或连接。"""
    client = getattr(assistant, "_client", _MISSING)
    if client is _MISSING:
        finder = getattr(connection, "client", None)
        if not callable(finder):
            return None
        try:
            client = finder()
        except Exception:  # noqa: BLE001 - 拿不到连接就是没有这一半
            return None
    if client is None or getattr(client, "failure", None) is not None:
        return None
    usable = getattr(client, "connection_usable", True)
    if callable(usable):
        usable = usable()
    return client if usable else None


def _identity_matches(identity: Any, session_id: str, wire: dict) -> bool:
    """本地身份必须完整、属于当前线上会话，并且与连接报告的 profile/backend 一致。"""
    from ..harness_client.identity import is_namespaced_id

    if identity is None:
        return False
    fields = {
        "profile": str(getattr(identity, "profile_id", "") or ""),
        "backend": str(getattr(identity, "backend_id", "") or ""),
        "session": str(getattr(identity, "session_id", "") or ""),
        "branch": str(getattr(identity, "branch_id", "") or ""),
    }
    if not all(fields.values()) or fields["session"] != session_id:
        return False
    if not is_namespaced_id(fields["branch"]):
        return False
    for wire_key, local_key in (("profileId", "profile"), ("backendId", "backend")):
        expected = str(wire.get(wire_key) or "")
        if expected and expected != fields[local_key]:
            return False
    return True


def _known_lane_identity(lane: Any, client: Any, session_id: str, wire: dict):
    """同一连接上已知的当前回合 / 历史页身份（与后台刷新同一口径）。"""
    turn = getattr(lane, "turn", None)
    pager = getattr(lane, "_history_pager", None)
    for source in (turn, pager):
        if source is None or client is None:
            continue
        if getattr(source, "client", None) is not client:
            continue
        if getattr(source, "_refresh", None) is not None:
            continue
        identity = getattr(source, "identity", None)
        if not _identity_matches(identity, session_id, wire):
            continue
        if source is turn:
            try:
                if lane._selected_branch(session_id) != identity.branch_id:
                    continue
            except Exception:  # noqa: BLE001 - 分支核不准就不采信旧回合
                continue
        return identity
    return None


def _local_attest_identity(lane: Any, assistant: Any, connection: Any,
                           session_id: str, wire: dict):
    """只用同连接已知回合/历史身份或离线分支登记；绝不发在线 `history.memorySources`。"""
    client = _existing_client(assistant, connection)
    identity = _known_lane_identity(lane, client, session_id, wire)
    if identity is not None:
        return identity
    resolver = getattr(assistant, "_history_identity", None)
    if not callable(resolver):
        return None
    identity = resolver(session_id, client=None)
    if identity is None:
        return None
    if not _identity_matches(identity, session_id, wire):
        raise ValueError("离线分支身份不完整或不属于当前会话")
    return identity


def attest_identity_source(owner: Any, connection: Any, *, session_id: str | None = None):
    """目标判据层要的身份源（**惰性**：每次问才读一次）。

    `goal_page.GoalPage` 只认一个映射或一个取值函数，判断"缺哪一维"在
    `goal_attest.identity_gaps`。这里给的是函数而不是现成的映射：连接可能在这一页开着的
    时候才握上手，会话也可能被换掉，而"读一次就存起来"会把一次过期读数当作事实。
    读不到的那一维不出现（见 `goal_attest.connection_identity`），页面照实说缺哪一维。

    身份分支只从同一连接上已核实的回合/历史页身份或离线分支登记读；这里不调用在线
    `assistant.identity()`（它会同步等 `history.memorySources`，默认 125 秒）。无法确认
    时抛 `GoalIdentityUnavailable` 让卡片写出可见原因，不拿默认分支或别的会话顶替。

    对话里的目标条用它给 `GoalPage.attest()` 提供身份，签认时读当前会话；设置页不挂目标。
    """
    from . import goal_attest, goal_conversation

    def source() -> dict:
        selected = current_session_id(owner, session_id)
        host = host_of(owner)
        lane = getattr(host, "_harness_lane", None)
        harness_session_id = getattr(lane, "harness_session_id", None)
        if session_id is None and selected and callable(harness_session_id):
            selected = harness_session_id()
        wire = goal_attest.connection_identity(connection, session_id=selected)
        assistant = getattr(lane, "_assistant", None)
        if selected and assistant is not None:
            online_session = str(wire.get("sessionId") or "")
            try:
                identity = _local_attest_identity(
                    lane, assistant, connection, online_session, wire)
            except Exception as error:  # noqa: BLE001 - 身份不明必须可见，不猜分支
                log.info("目标条无法确认当前对话身份：%s", error)
                raise goal_conversation.GoalIdentityUnavailable(
                    goal_conversation.UNKNOWN_GOAL_IDENTITY) from error
            if identity is None:
                log.info("目标条无法确认当前对话身份：没有已知回合/历史身份或离线分支登记")
                raise goal_conversation.GoalIdentityUnavailable(
                    goal_conversation.UNKNOWN_GOAL_IDENTITY)
            wire["branchId"] = identity.branch_id
        return wire

    return source


def unavailable_reason(widget: Any) -> str:
    """为什么这条连接没有：优先用宿主自己那句话（模式位那边已经有同一条口径）。"""
    host = host_of(widget)
    lane = getattr(host, "_harness_lane", None) if host is not None else None
    if lane is not None:
        try:
            reason = str(lane.unavailable_reason() or "")
        except Exception:  # noqa: BLE001 - 说不出来就用默认那句
            reason = ""
        if reason:
            return reason
    return NO_CONNECTION_REASON


def connection_for(widget: Any, link: Any = None):
    """窗口要用的那条连接：显式给的 → 宿主那条 → 一条"如实说读不到"的。"""
    if link is not None:
        return link
    found = link_for(widget)
    if found is not None:
        return found
    return UnavailableLink(unavailable_reason(widget))


# ---------------------------------------------------------------------------
# 五页
# ---------------------------------------------------------------------------


def extra_pages(config: Any, *, connection: Any = None, probe: Any = None,
                turn_source: Any = None, include_goal: bool = True) -> list:
    """窗口的前两页之外那三页：记忆 / 技能 / MCP（顺序即 §15.1 的顺序）。

    技能与 MCP 的装配实现只有 `agent_pages.extra_pages` 那一份；这里只负责插进记忆页
    并把顺序摆对，不复制它们的扫描/清单逻辑。

    `include_goal` 现在只决定技能/MCP 是**两个独立页**（工具面）还是折进「能力与工具」
    一页（页内宿主）。名字是历史：2026-11-30 撤掉的「后台目标」页原先挂在同一个开关上，
    而那个开关从来没有"只加一页"的意思（它会同时拆开技能/MCP 的折叠）。

    `turn_source` 只给记忆页用：**同一面板**的回合来源（`turn_source_for(owner)` 给的惰性
    取数器）。它把"这一轮是哪一轮"按归属交给页面，所以同一 store 的另一个窗口、另一个
    store 的另一个面板都碰不到这一页；不给就等于这一页没有归属（页面照实说"还没有可核对
    的位置"，不拿最近一条审计顶替）。
    """
    from . import agent_pages, memory_page

    # 记忆页的"这一轮"只认**同一面板**的 lane（`turn_source` 惰性取）：同一 store 的
    # 另一个窗口、另一个 store 的另一个面板都碰不到它。
    memory = memory_page.MemoryWidget(
        memory_page.MemoryPage(connection, turn_source=turn_source), config=config)
    pages = [(MEMORY_TITLE, memory)]
    tools = agent_pages.extra_pages(config, probe=probe, compact=not include_goal)
    if include_goal:
        pages.extend(tools)
    else:
        pages.append((agent_pages.CAPABILITIES_TITLE, agent_pages.CapabilitiesWidget(config, tools)))
    return pages


# ---------------------------------------------------------------------------
# 打开 / 复用 / 关掉
# ---------------------------------------------------------------------------


def window_of(owner: Any):
    return getattr(owner, WINDOW_ATTR, None)


def link_of_window(owner: Any, fallback: Any = None):
    """打开这扇窗时用的那条连接（诊断与测试读它；没有窗就返回 ``fallback``）。"""
    window = window_of(owner)
    if window is None:
        return fallback
    return getattr(window, "entry_connection", fallback)


def assemble(owner: Any, *, config: Any = None, link: Any = None,
             probe: Any = None, session_id: str | None = None,
             parent: Any = None, include_goal: bool = True):
    """装配「AI 与助手」（不显示、不挂宿主属性）。

    两条路径共用这一份：面板设置页的**页内宿主**（`settings_host.SettingsHost`，产品唯一
    入口）与 `open_window`（工具 / 自测面）。共用页对象、样式表、「保存模型之后刷新
    状态行」的接线都只在这里写一次——两条路径各写一份，就是两套会分叉的页。
    """
    from . import agent_pages
    from .ai_settings import AiSettingsWindow
    from .ai_settings_client import AiSettingsClient

    if config is None:
        config = getattr(owner, "config", None)
    connection = connection_for(owner, link)
    client = AiSettingsClient(connection, config=config)
    pages = extra_pages(
        config, connection=connection, probe=probe,
        turn_source=turn_source_for(owner), include_goal=include_goal,
    )
    window = AiSettingsWindow(client, session_id=session_id, config=config,
                              probe=probe or connection_probe, extra_pages=pages,
                              parent=parent)
    # P1-B: For dynamic connection refresh when engine restarts, store owner reference
    window._settings_owner = owner
    drawer = getattr(owner, "_drawer", None)
    if drawer is not None:
        window.attach_preferences(drawer)
    # 视觉（W61）：这一份样式表是面板 `load_stylesheet` 的唯一实现（`theme.stylesheet`），
    # 所以页内嵌进来时它与宿主逐字同一套令牌；独立窗那条路（工具/自测）也不再是裸控件。
    from . import theme

    window.setStyleSheet(theme.stylesheet(config))
    refresh = _refresh_of(owner)
    if callable(refresh):
        window.models_saved.connect(refresh)
    by_title = dict(pages)
    # 三个"页对象"按名字挂出来：以后加重读按钮、或测试要读某一页的判据层，
    # 都不必按下标翻 `tabs`（下标是窗口的事，不是页面的事）。
    window.memory_widget = by_title.get(MEMORY_TITLE)
    window.capabilities_widget = by_title.get(agent_pages.CAPABILITIES_TITLE)
    tool_pages = dict(window.capabilities_widget.pages) if window.capabilities_widget else by_title
    window.skills_widget = tool_pages.get(agent_pages.SKILLS_TAB_TITLE)
    window.mcp_widget = tool_pages.get(agent_pages.MCP_TAB_TITLE)
    window.entry_connection = connection
    return window


def _refresh_of(owner: Any):
    """「保存模型之后刷新状态行」的那个回调（宿主没有就 `None`，不编一个空动作）。"""
    refresh = getattr(host_of(owner), "refresh_status", None)
    return refresh if callable(refresh) else None


def open_window(owner: Any, *, config: Any = None, link: Any = None,
                probe: Any = None, session_id: str | None = None):
    """把五页装成一扇**独立窗**并显示（已经开着就抬起来，不建第二扇）。

    **产品里已经没有这条路径**（2026-11-17 W63）：五页住进面板 `PAGE_SETTINGS` 的页内
    宿主（`settings_host.SettingsHost`），用户点设置看到的是页面里的左列分类，不再是
    一扇窗。这个函数留给工具、截图脚本与那几组"窗口装配面"的自测用——它与页内宿主
    共用 `assemble()`，所以两边复用其余页面。
    """
    existing = window_of(owner)
    if existing is not None:
        # 记忆页要重读（2026-11-17）：窗口开着不动的时候，对话里刚记下的一条事实在页面上
        # 根本看不到——"再点一次入口"是用户唯一想得到的那一步，它必须真的重新查一次。
        # 只 show/raise 等于让用户等重启才看见自己刚说过的话。
        memory = getattr(existing, "memory_widget", None)
        reload_memory = getattr(memory, "reload", None)
        if callable(reload_memory):
            reload_memory()
        existing.show()
        existing.raise_()
        existing.activateWindow()
        return existing

    window = assemble(owner, config=config, link=link, probe=probe, session_id=session_id)
    setattr(owner, WINDOW_ATTR, window)
    window.show()
    return window


def turn_source_for(owner: Any):
    """「记忆页」的回合来源：**同一面板的 lane**，惰性取（没有就返回 None）。

    为什么是函数而不是现成对象：`panel._harness_lane` 是懒建的槽，装配五页时它可能还
    没建（用户先打开设置、后发消息）。读一次存起来就等于把"还没接线"记成事实——这与
    `attest_identity_source` 同一个理由，所以走同一条路。

    宿主怎么找到：`_HOST_HOOKS` 的第一项是面板必有的 `_config_link()`，所以
    `host_of()` **即使 `_harness_lane` 还是 None** 也照样命中面板；这里再懒取那个槽。
    自测面（`open_window` 的 owner 不在控件树里）拿不到宿主 ⇒ 返回 None ⇒ 页面照实说
    "还没有可核对的位置"，不编一个来源。
    """
    host = host_of(owner)
    if host is None:
        return None
    return lambda: getattr(host, "_harness_lane", None)


def connection_probe(target):
    from ..chat.models import SecretStore
    from .ai_settings_client import probe_connection

    key = target.get("apiKey") or SecretStore().get(target.get("credentialRef", ""))
    return probe_connection(
        target, api_key=key, inference_probe=target.get("inferenceProbe", True),
        opener=target.get("_probe_opener"), cancelled=target.get("_probe_cancelled"),
    )


def _model_facts(connection, model_id):
    """这条连接里 ``model_id`` 那一格的 ``facts``；找不到就是 ``None``（= 未声明）。"""
    for row in (connection or {}).get("models") or ():
        if isinstance(row, dict) and str(row.get("id") or "") == str(model_id or ""):
            return row.get("facts")
    return None


#: 连接文档里的线格式 → 启动配置里的 `--provider` 短名（`HARNESS_PROTOCOLS`）。
WIRE_PROVIDER_PROTOCOL = {
    "openai_chat": "openai",
    "anthropic_messages": "anthropic",
    "gemini_generate_content": "gemini",
    "openai_responses": "responses",
}


def mirror_provider(config, document):
    if config is None:
        return
    reference = document.get("assistantModelRef") or {}
    selected = next((row for row in document.get("connections", [])
                     if row.get("connectionId") == reference.get("connectionId")), None)
    if selected is None:
        return
    settings = config.chat_settings()
    provider = settings.active_config
    # 窗口与输出上限是**模型事实**，必须跟着切换走：只换 model 名，`--context-window`
    # 就还是上一只模型的数；切到没声明的新模型更要清掉（None），不许继承。
    from . import harness_session as session_mod
    from . import model_caps

    model_id = str(reference.get("modelId") or "")
    target_model = model_id or str(provider.model or "")
    base_url = str(selected.get("baseUrl") or provider.base_url or "")
    same_model = bool(target_model) and (
        target_model == str(provider.model or "").strip())
    provider.model = target_model
    provider.base_url = base_url
    credential_ref = selected.get("credentialRef")
    if credential_ref is not None:
        provider.api_key_ref = str(credential_ref)
    else:
        provider.api_key_ref = ""
    provider.api_key = ""
    wire_protocol = str(selected.get("protocol") or provider.protocol or "openai")
    provider.protocol = WIRE_PROVIDER_PROTOCOL.get(wire_protocol, wire_protocol)
    facts = _model_facts(selected, model_id)
    # 与启动共用同一份解析：用户/连接事实优先，精确 (provider, model) 目录兜底；
    # 同一模型才保留旧 provider 窗口/输出，切换模型时不继承上一只模型的数。
    resolved = session_mod.resolve_launch_facts(
        facts, model=target_model, base_url=base_url, provider=provider,
        legacy_limits=same_model)
    provider.context_window = model_caps.limit_value(resolved, model_caps.CONTEXT_WINDOW_KEY)
    provider.max_output_tokens = model_caps.limit_value(resolved, model_caps.MAX_OUTPUT_TOKENS_KEY)
    config.set_chat_settings(settings)
    if config.save() is False:
        raise RuntimeError("连接已保存，但本机启动设置保存失败")


def _bare_model_error(exc: BaseException) -> BaseException:
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        try:
            current.__traceback__ = None
        except Exception:  # noqa: BLE001 - 清不掉也不影响失败原因回传
            pass
        nxt = getattr(current, "__cause__", None) or getattr(current, "__context__", None)
        current = nxt if isinstance(nxt, BaseException) else None
    return exc


def _run_model_command_job(work, ticket, port, what: str) -> None:
    from . import offthread

    try:
        result = work()
    except Exception as exc:  # noqa: BLE001 - 失败原因必须回显，不许静默
        offthread.deliver(port, (ticket, None, _bare_model_error(exc)), what=what)
    else:
        offthread.deliver(port, (ticket, result, None), what=what)


def _model_command_bridge(panel):
    """`/model` 的后台落点（挂在面板上的 `ResultPort`；不持有面板之外的 Qt 对象）。"""
    port = getattr(panel, "_model_command_port", None)
    state = getattr(panel, "_model_command_bridge_state", None)
    if port is not None and isinstance(state, dict):
        return port, state
    from PySide6.QtCore import Qt

    from . import offthread

    port = offthread.ResultPort(panel)
    state = {"job_seq": 0, "generation": 0, "busy": False}
    setattr(panel, "_model_command_port", port)
    setattr(panel, "_model_command_bridge_state", state)

    def handle(payload, owner=panel):
        _finish_model_command(owner, payload)

    port.posted.connect(handle, Qt.ConnectionType.QueuedConnection)
    return port, state


def _model_command_say(panel, message: str) -> None:
    setter = getattr(panel, "_set_state", None)
    if callable(setter):
        setter(message)


def _model_command_current(panel) -> str:
    try:
        return str(panel.settings.active_config.model or "默认模型")
    except Exception:  # noqa: BLE001 - 读不到就用本机配置的当前模型
        try:
            return str(panel.config.chat_settings().active_config.model or "默认模型")
        except Exception:  # noqa: BLE001 - 再读不到就如实说默认模型
            return "默认模型"


def _finish_model_command(panel, payload) -> None:
    try:
        ticket, result, error = payload
        _job_id, generation = ticket
    except Exception:  # noqa: BLE001 - 不认识的回执丢掉
        log.warning("模型切换收到不认识的后台结局：%r", payload)
        return
    state = getattr(panel, "_model_command_bridge_state", None)
    if not isinstance(state, dict) or generation != state.get("generation"):
        return
    state["busy"] = False
    if error is not None:
        message = (f"现在用的是 {_model_command_current(panel)}；"
                   f"这里还不能切换：设置服务不可用（{error}）")
        _model_command_say(panel, message)
        return
    if not isinstance(result, tuple) or not result:
        _model_command_say(panel, "现在还不能切换：后台没有返回模型切换结果")
        return
    kind = result[0]
    if kind == "show":
        _model_command_say(panel, str(result[1]))
        return
    if kind == "commit":
        model = str(result[1])
        document = result[2]
        try:
            mirror_provider(panel.config, document)
            refresh = getattr(panel, "refresh_status", None)
            if callable(refresh):
                refresh()
        except Exception as exc:  # noqa: BLE001 - 切换失败可见
            message = (f"现在用的是 {_model_command_current(panel)}；"
                       f"这里还不能切换：设置服务不可用（{exc}）")
            _model_command_say(panel, message)
            return
        _model_command_say(panel, f"已切换为 {model} · 下一回合生效")
        return
    _model_command_say(panel, "现在还不能切换：后台返回了未知结果")


def command_model(panel, argument):
    """`/model`：读/写 config 文档走后台线程，GUI 线程立刻返回 pending 并等回执。

    目录读取、跨连接解析、引号参数、CAS 冲突重读与真实回执都走与顶栏菜单同一个
    `model_switch_service.ModelSwitchService`；这里只保留后台线程与结果上屏。
    """
    from .model_switch_service import (
        ModelSwitchService,
        command_help_text,
        parse_model_argument,
    )

    if getattr(panel, "_busy", False):
        return "这一轮还在跑，结束后再切模型"
    port, state = _model_command_bridge(panel)
    if state.get("busy"):
        return "上一个模型切换还在进行，等它结束再试"
    model = parse_model_argument(argument)
    try:
        connection = connection_for(panel)
    except Exception as exc:  # noqa: BLE001 - 切换失败可见
        return (f"现在用的是 {_model_command_current(panel)}；"
                f"这里还不能切换：设置服务不可用（{exc}）")
    service = ModelSwitchService(connection, config=getattr(panel, "config", None))

    def work():
        if not model:
            return ("show", command_help_text(service.load()))
        outcome = service.switch(model)
        if outcome.committed:
            return ("commit", outcome.model_id, outcome.document)
        return ("show", outcome.message)

    state["generation"] += 1
    state["job_seq"] += 1
    state["busy"] = True
    ticket = (state["job_seq"], state["generation"])
    port_handle = port.port()
    threading.Thread(
        target=_run_model_command_job,
        args=(work, ticket, port_handle, "模型切换"),
        name="assistant-model-command",
        daemon=True,
    ).start()
    return "正在读取模型设置…" if not model else "正在切换模型…"


def close_window(owner: Any) -> None:
    """关掉并放开那扇窗（幂等；关掉之后能再打开一扇新的）。"""
    window = window_of(owner)
    if window is None:
        return
    try:
        if window._probe_thread is not None:
            window.finished.connect(window.deleteLater)
            window.close()
        else:
            window.close()
            window.deleteLater()
    finally:
        try:
            delattr(owner, WINDOW_ATTR)
        except AttributeError:
            pass
