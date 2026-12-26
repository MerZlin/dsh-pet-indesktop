# -*- coding: utf-8 -*-
"""输入区模型菜单：读取连接目录并切换默认模型，沿用 CAS 与旧 Chat 投影。"""

from __future__ import annotations

from collections import Counter
from typing import Any, Mapping

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QMenu

from . import human_error
from .model_switch_service import ModelSwitchService, connection_label

REASONING_EFFORT_LABELS = {"none": "关", "low": "低", "medium": "中", "high": "高"}
#: 那一段的小标题。
REASONING_EFFORT_SECTION = "思考档位"
#: 没保存过档位（或残留的档位不属于当前模型）时的如实显示：自动，不冒充某一档。
REASONING_EFFORT_AUTO_LABEL = "自动"
#: 本版 Rust 明确不发送思考档位的协议（线协议与启动配置短名）。
REASONING_EFFORT_UNSUPPORTED_PROTOCOLS = (
    "anthropic", "anthropic_messages", "gemini", "gemini_generate_content",
)
#: 不发送档位的协议在菜单里的禁用说明。
REASONING_EFFORT_PROTOCOL_UNAVAILABLE_NOTE = "当前协议暂不发送思考档位"
#: 未知协议不冒充「已知不发送」也不冒充「支持」。
REASONING_EFFORT_PROTOCOL_UNKNOWN_NOTE = "当前协议未确认支持思考档位，暂不可选"
#: 点完之后那一句。**必须说"下一轮生效"**：档位是 `pet-harness serve` 的启动参数、
#: 进程级的，说"已生效"就是在骗人——已经在跑的那个子进程不会因为这一键改变。
REASONING_EFFORT_WRITTEN = "已设为「{label}」，下一轮生效"

#: 输入区模型药丸的宽度上限：短模型按文案收窄，长模型封顶后保留型号后缀。
MODEL_PILL_MAX_WIDTH = 200
_MODEL_ACCESSIBLE_PREFIX = "模型："
_MODEL_ACCESSIBLE_SUFFIX = "（点击切换）"


def build(panel, parent) -> QMenu:
    menu = QMenu(parent)
    menu.setObjectName("assistant-model-menu")
    menu.setAccessibleName("选择模型与思考档位")
    menu.setToolTipsVisible(True)
    menu.aboutToShow.connect(lambda: populate(panel, menu))
    # Task D：上下文占用圆环挂在模型药丸紧左（它属于"模型"这一组，不是第四枚药丸）。
    # 面板因此零增长，挂载点仍只有这一个（见规范 §3.3）。
    from . import context_ring as context_ring_mod

    context_ring_mod.mount(panel, parent)
    return menu


def row_text(connection: Mapping[str, Any], model_id: str) -> str:
    """菜单一行的字：``连接 · 模型``。

    为什么必须带连接：F2 之后多连接是常态，两条连接各有一个同名模型时，只写模型 id 的
    两行字一模一样——选错的那一个不只是换模型，是换密钥与换计费（2026-11-23）。
    """
    label = connection_label(connection)
    return f"{label} · {model_id}" if label else str(model_id)


def populate(panel, menu: QMenu) -> None:
    from .ai_settings_entry import connection_for

    menu.clear()
    try:
        catalog = ModelSwitchService(
            connection_for(panel), config=panel.config).load()
    except Exception:
        catalog = None
    selected_facts = None
    selected_provider = ""
    selected_protocol = ""
    current = (None, None)
    if catalog is not None:
        from . import model_catalog

        document = catalog.document
        reference = document.get("assistantModelRef") or {}
        current = (reference.get("connectionId"), reference.get("modelId"))
        connections = document.get("connections") or []
        for connection in connections:
            if connection.get("connectionId") == current[0]:
                selected = next((model for model in connection.get("models") or []
                                 if str(model.get("id") or "") == str(current[1] or "")), None)
                selected_facts = selected.get("facts") if selected else None
                selected_provider = model_catalog.provider_for_base_url(
                    str(connection.get("baseUrl") or ""))
                selected_protocol = str(connection.get("protocol") or "").strip().lower()
                break
        counts = Counter(connection_label(row) for row in connections)
        metrics = menu.fontMetrics()
        model_actions = {}

        def choose(key):
            nonlocal current
            if switch_model(panel, *key):
                current = key
            for ref, item in model_actions.items():
                item.setChecked(ref == current)

        for connection in connections:
            connection_id = str(connection.get("connectionId") or "")
            models = [str(model.get("id") or "") for model in connection.get("models") or []]
            models = [model_id for model_id in models if model_id]
            if not connection_id or not models:
                continue
            label = connection_label(connection)
            if counts[label] > 1:
                label = f"{label}（{connection_id}）"
            short = metrics.elidedText(label, Qt.TextElideMode.ElideMiddle, 180)
            menu.addSection(short.replace('&', '&&'))
            for model_id in dict.fromkeys(models):
                key = (connection_id, model_id)
                shown = metrics.elidedText(model_id, Qt.TextElideMode.ElideMiddle, 220)
                action = menu.addAction(f"{short} · {shown}".replace('&', '&&'))
                if short != label or shown != model_id:
                    action.setToolTip(row_text(connection, model_id))
                model_actions[key] = action
                action.setCheckable(True)
                action.setChecked(key == current)
                action.triggered.connect(lambda _checked=False, ref=key: choose(ref))
    if menu.isEmpty():
        unavailable = menu.addAction("暂时无法读取模型目录" if catalog is None else "还没有已保存的模型")
        unavailable.setEnabled(False)
    _add_effort_section(panel, menu, selected_facts, str(current[1] or ""),
                        provider=selected_provider, protocol=selected_protocol)


def _effort_label(level: str) -> str:
    from .model_caps import effort_label

    return effort_label(level)


#: 「只有思考开关、没有深浅档位」那一组的段头（与 Kimi Code 的 switch 模式同口径）。
REASONING_SWITCH_SECTION = "思考"


def reasoning_effort_protocol_state(protocol) -> str:
    """协议对思考档位的状态：``supported`` / ``unsupported`` / ``unknown``。

    空串是旧调用/未提供协议，沿用 ``harness_session`` 的兼容放行；非空协议只认
    Rust 当前真会发送 effort 的 OpenAI 两种（线协议与短名），Anthropic / Gemini 明确
    不发送，其它非空协议保持保守（不展示可选档位、也不谎称已知不发送）。
    """
    from .harness_session import reasoning_effort_protocol_supported

    text = str(protocol or "").strip().lower()
    if not text:
        return "supported"
    if reasoning_effort_protocol_supported(text):
        return "supported"
    if text in REASONING_EFFORT_UNSUPPORTED_PROTOCOLS:
        return "unsupported"
    return "unknown"


def current_effort_level(facts, configured, model_id: str = "", *, provider: str = "",
                         efforts=(), mode: str = "effort",
                         protocol: str = "") -> str | None:
    """当前生效的**显式**档位；``None`` 表示自动/默认（包括跨模型残留与未声明）。

    自动档不带 ``--reasoning-effort``；不能拿模型声明的首个/首选档冒充用户选过的那一档。
    显式 ``default``（模型端点声明的默认档）按它真正带进命令行的档位显示，保持勾选与
    下一轮 argv 一致；模型没有声明默认档、``thinking=false`` 或当前协议不发送 effort
    时同样落回 ``None``。
    """
    from . import model_caps

    if reasoning_effort_protocol_state(protocol) != "supported":
        return None
    if isinstance(facts, Mapping) and model_caps.state_of(facts, model_caps.THINKING_KEY) is False:
        return None
    token = str(configured or "").strip().lower()
    if mode == "switch":
        return "none" if token == "none" else None
    legal = {"none", *(str(value).strip().lower() for value in efforts or ())}
    model_default = str(getattr(model_caps, "EFFORT_MODEL_DEFAULT", "default")).strip().lower()
    if not token or (token not in legal and token != model_default):
        return None
    resolved = model_caps.reasoning_effort_for(facts, token, model_id, provider=provider)
    if resolved is None:
        return None
    normalized = str(resolved).strip().lower()
    return normalized if normalized in legal else None


def _add_effort_section(panel, menu: QMenu, facts=None, model_id: str = "", *,
                        provider: str = "", protocol: str = "") -> None:
    from . import model_caps
    from .harness_session import REASONING_EFFORT_CONFIG_KEY

    config = getattr(panel, "config", None)
    configured = config.get(REASONING_EFFORT_CONFIG_KEY, "") if config is not None else ""
    protocol_state = reasoning_effort_protocol_state(protocol)
    if protocol_state != "supported":
        panel._reasoning_effort_label = ""
        menu.addSection(REASONING_EFFORT_SECTION)
        note = (REASONING_EFFORT_PROTOCOL_UNAVAILABLE_NOTE
                if protocol_state == "unsupported"
                else REASONING_EFFORT_PROTOCOL_UNKNOWN_NOTE)
        action = menu.addAction(note)
        action.setEnabled(False)
        _refresh_model_pill(panel)
        return
    mode = model_caps.thinking_mode(facts, model_id, provider=provider)
    if mode != "none" and model_caps.state_of(facts, model_caps.THINKING_KEY) is False:
        mode = "none"
    if mode == "none":
        panel._reasoning_effort_label = ""
        _refresh_model_pill(panel)
        return
    if mode == "switch":
        panel._reasoning_effort_label = ""
        menu.addSection(REASONING_SWITCH_SECTION)
        on = str(configured or "").strip().lower() != "none"
        action = menu.addAction("开启思考")
        action.setCheckable(True)
        action.setChecked(on)
        action.triggered.connect(
            lambda checked=False, item=action: switch_reasoning_effort(
                panel, "" if checked else "none", actions=(item,)))
        _refresh_model_pill(panel)
        return
    efforts = list(model_caps.effective_efforts(facts, model_id, provider=provider))
    current = current_effort_level(
        facts, configured, model_id, provider=provider, efforts=efforts,
        protocol=protocol)
    options = ["", "none"] + [value for value in efforts if value not in ("", "none")]
    panel._reasoning_effort_label = model_caps.effort_label(current) if current else ""
    menu.addSection(REASONING_EFFORT_SECTION)
    actions = []
    for value in options:
        label = REASONING_EFFORT_AUTO_LABEL if value == "" else model_caps.effort_label(value)
        action = menu.addAction(label)
        action.setCheckable(True)
        action.setChecked(value == (current or ""))
        action.setData(value)
        action.triggered.connect(
            lambda _checked=False, level=value, group=actions:
            switch_reasoning_effort(panel, level, actions=group))
        actions.append(action)
    _refresh_model_pill(panel)


def _refresh_model_pill(panel) -> None:
    header_fit = getattr(getattr(panel, "workspace_menu", None), "header_fit", None)
    if header_fit is not None:
        header_fit.refresh(header_fit.names[0] if header_fit.names else "")



def _sync_effort_checks(actions, level: str) -> None:
    """把这一组勾选对齐到刚写下的那一档（选项互斥，不是多个独立开关）。"""
    for action in actions or ():
        action.setChecked(str(action.data() or "") == level)


def _is_switch_actions(actions) -> bool:
    """单枚思考开关的 action 没有档位 data；档位菜单的每一行都带 data（含自动的空串）。"""
    items = list(actions or ())
    return bool(items) and all(action.data() is None for action in items)


def _restore_effort_checks(actions, previous, *, switch_mode: bool = False) -> None:
    """保存失败时把 Qt 已经翻过去的勾选还原到操作前的那一档。"""
    if not actions:
        return
    token = str(previous or "").strip().lower()
    if switch_mode or _is_switch_actions(actions):
        for action in actions:
            action.setChecked(token != "none")
        return
    values = {str(action.data()) for action in actions if action.data() is not None}
    if token and token in values:
        _sync_effort_checks(actions, token)
    elif "" in values:
        _sync_effort_checks(actions, "")


def _capture_write_intent(config, key):
    capture = getattr(config, "capture_write_intent", None)
    return capture(key) if callable(capture) else None


def _restore_without_intent(config, key, value, intent) -> None:
    restore = getattr(config, "restore_without_intent", None)
    if callable(restore):
        restore(key, value, intent)
        return
    config.set(key, value)


def switch_reasoning_effort(panel, level: str, *, actions=()) -> bool:
    """把思考档位写进 `chat_reasoning_effort` 并保存配置。

    写盘走**既有的那一条**通道（`Config.set` + `Config.save`，设置页每一行都是这么写的），
    不新造第二个写盘入口；失败（返回 False 或抛异常）按操作前的值与写意图快照回滚，
    下一轮不会悄悄用上没保存的档位。档位是**进程级**的启动参数，所以提示只说"下一轮生效"，
    不说"已生效"；空串代表自动（不传 `--reasoning-effort`）。菜单勾选只在成功后改变。
    """
    from .harness_session import REASONING_EFFORT_CONFIG_KEY

    config = getattr(panel, "config", None)
    if config is None:
        panel._set_state("这个窗口读不到配置，思考档位没有保存")
        return False
    previous = config.get(REASONING_EFFORT_CONFIG_KEY, "")
    try:
        from .command_center import current_model_protocol

        protocol = current_model_protocol(panel)
    except Exception:  # noqa: BLE001 - 读不到协议按旧调用兼容，不猜
        protocol = ""
    protocol_state = reasoning_effort_protocol_state(protocol)
    if protocol_state != "supported":
        _restore_effort_checks(actions, previous)
        note = (REASONING_EFFORT_PROTOCOL_UNAVAILABLE_NOTE
                if protocol_state == "unsupported"
                else REASONING_EFFORT_PROTOCOL_UNKNOWN_NOTE)
        panel._set_state(f"{note}，配置未改动")
        return False
    intent = _capture_write_intent(config, REASONING_EFFORT_CONFIG_KEY)
    try:
        config.set(REASONING_EFFORT_CONFIG_KEY, level)
        saved = bool(config.save())
    except Exception as exc:  # noqa: BLE001 - 保存失败要可见，不静默假装写成功
        _restore_without_intent(config, REASONING_EFFORT_CONFIG_KEY, previous, intent)
        _restore_effort_checks(actions, previous)
        panel._set_state(human_error.text(exc, hint="再选一次这一档"))
        return False
    if not saved:
        _restore_without_intent(config, REASONING_EFFORT_CONFIG_KEY, previous, intent)
        _restore_effort_checks(actions, previous)
        panel._set_state("思考档位没有保存：配置没能写到磁盘（磁盘空间或权限）；再选一次这一档")
        return False
    _sync_effort_checks(actions, level)
    if level:
        written_label = _effort_label(level)
    elif _is_switch_actions(actions):
        written_label = "开启思考"
    else:
        written_label = REASONING_EFFORT_AUTO_LABEL
    panel._reasoning_effort_label = _effort_label(level) if level else ""
    _refresh_model_pill(panel)
    panel._set_state(REASONING_EFFORT_WRITTEN.format(label=written_label))
    return True


def open_model_settings(panel) -> None:
    panel.open_settings()
    panel.settings_host.open_category("models")


def switch_model(panel, connection_id: str, model_id: str, *, menu=None) -> bool:
    """把默认模型换成 `(连接, 模型)`。

    冲突自己收（2026-11-23）：另一个窗口刚改过时，**重读一次再提交**，不让用户"重新打开
    菜单再选"。用户点的是"用这个模型"，那件事在一次点击里就能办完；把一次 CAS 冲突变成
    用户作业是产品的收尾责任，不是用户的理解成本。
    """
    from .ai_settings_entry import connection_for, mirror_provider

    try:
        outcome = ModelSwitchService(
            connection_for(panel), config=panel.config).switch(
            model_id, connection_id=connection_id)
        if not outcome.committed:
            panel._set_state(outcome.message or "模型没有切换")
            return False
        mirror_provider(panel.config, outcome.document)
    except Exception as exc:  # noqa: BLE001 - 切换失败要可见，不改顶栏假状态
        panel._set_state(human_error.text(exc, hint="再选一次这个模型"))
        return False
    panel.refresh_status()
    if menu is not None:
        populate(panel, menu)
    panel._set_state(f"已切换为 {outcome.model_id} · 下一轮提问生效")
    if menu is not None and menu.isVisible():
        # 菜单还开着：勾选对到新的那一行（不让用户看到一份过期的勾）
        populate(panel, menu)
    return True
