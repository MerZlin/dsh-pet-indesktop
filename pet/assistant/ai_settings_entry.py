# -*- coding: utf-8 -*-
"""「AI 与助手」六页的**装配**（W16-ENTRY → 2026-11-17 W63 起住在页面里）。

## 先说这一版的事实：**已不再打开独立窗口**

用户口径（原话）：「**不许再额外弹窗处理任何东西，一切都在「肥鱼助手」这个页面里显示与
完成**」。所以 W16-ENTRY 那一版"抽屉里一枚「打开」按钮 → 一扇 `QDialog`"已经拆掉：

- 六页住进面板 `PAGE_SETTINGS` 的**页内宿主** `pet/assistant/settings_host.py`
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
那条接线**（`ModeChipMixin._config_link()`，`:341`），拿不到就给六页一条"读不到设置"的
连接——六页照常装配、每一页写明原因，而不是拒绝装配或者画一份空白当默认。

## 六页从哪来

窗口自带前两页（模型与连接 / 工作区与执行）；本模块按 §15.1 的顺序补上记忆、技能、
MCP，再按 §16.4 补第六页「后台目标」：技能与 MCP 两页由 `agent_pages.extra_pages`
装配（那一份实现只有一处），记忆页在 `pet/assistant/memory_page.py`，目标页在
`pet/assistant/goal_page.py`。**顺序与设计一致**，加页不需要动窗口的判据。

## 样式从哪来（W61）

`AiSettingsWindow` 是 `QDialog`，页内嵌进来时本可以靠继承，但 `open_window` 那条路
（工具/自测）没有 parent ⇒ 那就是两套视觉语言。所以 `assemble()` 里显式挂**同一份**
样式表（`theme.stylesheet` 是面板 `load_stylesheet` 的唯一实现），两条路径逐字同一套
令牌/圆角/选中态；页内嵌进来时宿主再把它的页签栏藏掉（分类改由左列驱动）。
"""

from __future__ import annotations

import logging
from typing import Any

log = logging.getLogger(__name__)

#: 入口按钮的对象名（测试与无障碍用它找控件，不靠私有属性）。
ENTRY_OBJECT_NAME = "assistantAiSettingsBtn"

#: 装载那扇窗的宿主属性：在**打开它的那个控件**上（抽屉），这样面板回收时它跟着走。
WINDOW_ATTR = "_ai_settings_window"

WINDOW_TITLE = "AI 与助手"

#: 第三页（记忆）。技能 / MCP 的页名由 `agent_pages` 给，这里不复制那份常量。
MEMORY_TITLE = "记忆"

#: 第六页（后台目标）。§16.4 的产品面；页名与 `goal_page` 无关，是窗口的事。
GOAL_TITLE = "后台目标"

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


def attest_identity_source(owner: Any, connection: Any, *, session_id: str | None = None):
    """「后台目标」页要的身份源（**惰性**：每次问才读一次）。

    `goal_page.GoalPage` 只认一个映射或一个取值函数，判断"缺哪一维"在
    `goal_attest.identity_gaps`。这里给的是函数而不是现成的映射：连接可能在这一页开着的
    时候才握上手，会话也可能被换掉，而"读一次就存起来"会把一次过期读数当作事实。
    读不到的那一维不出现（见 `goal_attest.connection_identity`），页面照实说缺哪一维。
    """
    from . import goal_attest

    def source() -> dict:
        return goal_attest.connection_identity(
            connection, session_id=current_session_id(owner, session_id)
        )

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
# 六页
# ---------------------------------------------------------------------------


def extra_pages(config: Any, *, connection: Any = None, probe: Any = None,
                attest_identity: Any = None, turn_source: Any = None,
                include_goal: bool = True) -> list:
    """窗口的前两页之外那四页：记忆 / 技能 / MCP / 后台目标（顺序即 §15.1 的顺序，加 §16.4 那页）。

    技能与 MCP 的装配实现只有 `agent_pages.extra_pages` 那一份；这里只负责插进记忆页与
    目标页并把顺序摆对，不复制它们的扫描/清单逻辑。

    `attest_identity` 只给第六页用：人工核对（`goal.attestManual`）要的那几维身份只能由
    **这条连接**读出来（见 `goal_attest.connection_identity`），页面自己不会编。不给它就
    等于"这一屏拿不到身份"——那一行照实说缺哪一维，而不是画一个能按的按钮。

    `turn_source` 只给记忆页用：**同一面板**的回合来源（`turn_source_for(owner)` 给的惰性
    取数器）。它把"这一轮是哪一轮"按归属交给页面，所以同一 store 的另一个窗口、另一个
    store 的另一个面板都碰不到这一页；不给就等于这一页没有归属（页面照实说"还没有可核对
    的位置"，不拿最近一条审计顶替）。
    """
    from . import agent_pages, memory_page

    # 记忆页的"这一轮"只认**同一面板**的 lane（`turn_source` 惰性取）：同一 store 的
    # 另一个窗口、另一个 store 的另一个面板都碰不到它。
    memory = memory_page.MemoryWidget(
        memory_page.MemoryPage(connection, turn_source=turn_source))
    pages = [(MEMORY_TITLE, memory)]
    tools = agent_pages.extra_pages(config, probe=probe, compact=not include_goal)
    if include_goal:
        pages.extend(tools)
    else:
        pages.append((agent_pages.CAPABILITIES_TITLE, agent_pages.CapabilitiesWidget(config, tools)))
    if include_goal:
        pages.append((GOAL_TITLE, goal_widget(connection, attest_identity)))
    return pages


def goal_widget(connection: Any, attest_identity: Any = None):
    """「后台目标」页那一个控件：**唯一**构造点。

    两条路都用它——`extra_pages(include_goal=True)`（工具/自测面的整窗）与
    `settings_host._attach_goal_page`（产品面板里那扇设置页）。构造只有四行，但它带着
    `attest_identity` 这一条容易漂的接线（人工核对要的那几维身份只能从**这条连接**读出来），
    两处各写一份就是两处会分叉的地方。
    """
    from . import goal_page

    return goal_page.GoalWidget(
        goal_page.GoalPage(connection, attest_identity=attest_identity))


def build_goal_page(owner: Any, *, link: Any = None, session_id: str | None = None):
    """给产品面板的设置页造一页「后台目标」：连接与身份源都在这里定。

    2026-11-25 用户裁定「后台目标接线」——此前 `settings_host` 用 `include_goal=False`
    装配，那一页只有工具/自测面能到，产品里**没有任何入口**（第二轮 UI 评审 P0-2）。
    这里不改成 `include_goal=True`：那个开关同时把技能/MCP 从「能力与工具」折叠页拆成
    两个独立页签，是另一处 IA 决定，不该被"加一页"顺手带出来。
    """
    connection = connection_for(owner, link)
    return goal_widget(
        connection,
        attest_identity_source(owner, connection, session_id=session_id))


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
    入口）与 `open_window`（工具 / 自测面）。后台目标仅保留在工具面。共用页对象、样式表、「保存模型之后刷新
    状态行」的接线都只在这里写一次——两条路径各写一份，就是两套会分叉的六页。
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
        attest_identity=attest_identity_source(owner, connection, session_id=session_id),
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
    window.goal_widget = by_title.get(GOAL_TITLE)
    window.entry_connection = connection
    return window


def _refresh_of(owner: Any):
    """「保存模型之后刷新状态行」的那个回调（宿主没有就 `None`，不编一个空动作）。"""
    refresh = getattr(host_of(owner), "refresh_status", None)
    return refresh if callable(refresh) else None


def open_window(owner: Any, *, config: Any = None, link: Any = None,
                probe: Any = None, session_id: str | None = None):
    """把六页装成一扇**独立窗**并显示（已经开着就抬起来，不建第二扇）。

    **产品里已经没有这条路径**（2026-11-17 W63）：六页住进面板 `PAGE_SETTINGS` 的页内
    宿主（`settings_host.SettingsHost`），用户点设置看到的是页面里的左列分类，不再是
    一扇窗。这个函数留给工具、截图脚本与那几组"窗口装配面"的自测用——它与页内宿主
    共用 `assemble()`，所以两边复用其余页面。
    """
    existing = window_of(owner)
    if existing is not None:
        goal = getattr(existing, "goal_widget", None)
        if goal is not None:
            goal.reload()
        # 记忆页也要重读（2026-11-17）：窗口开着不动的时候，对话里刚记下的一条事实在页面上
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

    为什么是函数而不是现成对象：`panel._harness_lane` 是懒建的槽，装配六页时它可能还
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
    provider.model = str(reference.get("modelId") or provider.model)
    provider.base_url = str(selected.get("baseUrl") or provider.base_url)
    credential_ref = selected.get("credentialRef")
    if credential_ref is not None:
        provider.api_key_ref = str(credential_ref)
    else:
        provider.api_key_ref = ""
    provider.api_key = ""
    provider.protocol = str(selected.get("protocol") or provider.protocol)
    # 窗口与输出上限是**模型事实**，必须跟着切换走：只换 model 名，`--context-window`
    # 就还是上一只模型的数；切到没声明的新模型更要清掉（None），不许继承。
    from . import model_caps

    facts = _model_facts(selected, str(reference.get("modelId") or ""))
    provider.context_window = model_caps.limit_value(facts, model_caps.CONTEXT_WINDOW_KEY)
    provider.max_output_tokens = model_caps.limit_value(facts, model_caps.MAX_OUTPUT_TOKENS_KEY)
    config.set_chat_settings(settings)
    if config.save() is False:
        raise RuntimeError("连接已保存，但本机启动设置保存失败")


def command_model(panel, argument):
    from .ai_settings_client import AiSettingsClient, Draft, PAGE_MODELS

    if getattr(panel, "_busy", False):
        return "这一轮还在跑，结束后再切模型"
    client = AiSettingsClient(connection_for(panel))
    try:
        draft = client.load(PAGE_MODELS)
        reference = draft.document.get("assistantModelRef") or {}
        model = str(argument or "").strip()
        connections = draft.document.get("connections") or []
        selected = next((row for row in connections
                         if row.get("connectionId") == reference.get("connectionId")), {})
        available = [str(row.get("id")) for row in selected.get("models", [])]
        if not model:
            return f"当前模型：{reference.get('modelId', '未配置')}；可选：{'、'.join(available)}。用 /model 模型ID 切换"
        if model not in available:
            return "这个连接没有登记该模型；请先在连接表单添加模型"
        patch = {"assistantModelRef": dict(reference, modelId=model, protocol=selected["protocol"])}
        result = client.save_with_receipt_retry(Draft(PAGE_MODELS, patch, draft.revision))
        if not result.committed:
            return result.difference_text()
        mirror_provider(panel.config, dict(draft.document, **patch))
        panel.refresh_status()
        return f"已切换为 {model} · 下一回合生效"
    except Exception as exc:  # noqa: BLE001 - 切换失败可见
        current = str(panel.settings.active_config.model or "默认模型")
        return f"现在用的是 {current}；这里还不能切换：设置服务不可用（{exc}）"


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
