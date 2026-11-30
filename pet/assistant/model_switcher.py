# -*- coding: utf-8 -*-
"""顶栏模型菜单：读取连接目录并切换默认模型，沿用 CAS 与旧 Chat 投影。"""

from __future__ import annotations

from typing import Any, Mapping

from PySide6.QtWidgets import QMenu

from . import human_error
from .ai_settings_client import AiSettingsClient, Draft, PAGE_MODELS

#: 顶栏菜单里「思考档位」那一段的五个选项：``(写进配置的值, 菜单上的字)``。
#: 空串 = 自动（命令行不带 `--reasoning-effort`，请求体与接线之前逐字节相同）。
REASONING_EFFORT_CHOICES = (
    ("", "自动（不传）"),
    ("none", "关"),
    ("low", "低"),
    ("medium", "中"),
    ("high", "高"),
)
#: 那一段的小标题。
REASONING_EFFORT_SECTION = "思考档位"
#: 点完之后那一句。**必须说"下一轮生效"**：档位是 `pet-harness serve` 的启动参数、
#: 进程级的，说"已生效"就是在骗人——已经在跑的那个子进程不会因为这一键改变。
REASONING_EFFORT_WRITTEN = "已设为「{label}」，下一轮生效"


def build(panel, parent) -> QMenu:
    menu = QMenu(parent)
    menu.setObjectName("assistant-model-menu")
    menu.aboutToShow.connect(lambda: populate(panel, menu))
    # Task D：上下文占用圆环挂在模型药丸紧左（它属于"模型"这一组，不是第四枚药丸）。
    # 面板因此零增长，挂载点仍只有这一个（见规范 §3.3）。
    from . import context_ring as context_ring_mod

    context_ring_mod.mount(panel, parent)
    return menu


def _connection_label(connection: Mapping[str, Any]) -> str:
    """一条连接在菜单里的名字（文档里的 `label`；没有就退回 id，不编名字）。"""
    return str(connection.get("label") or connection.get("name")
               or connection.get("connectionId") or "")


def row_text(connection: Mapping[str, Any], model_id: str) -> str:
    """菜单一行的字：``连接 · 模型``。

    为什么必须带连接：F2 之后多连接是常态，两条连接各有一个同名模型时，只写模型 id 的
    两行字一模一样——选错的那一个不只是换模型，是换密钥与换计费（2026-11-23）。
    """
    label = _connection_label(connection)
    return f"{label} · {model_id}" if label else str(model_id)


def populate(panel, menu: QMenu) -> None:
    from .ai_settings_entry import connection_for

    menu.clear()
    try:
        client = AiSettingsClient(connection_for(panel), config=panel.config)
        draft = client.load(PAGE_MODELS)
    except Exception:
        draft = None
    if draft is not None:
        reference = draft.document.get("assistantModelRef") or {}
        current = (reference.get("connectionId"), reference.get("modelId"))
        for connection in draft.document.get("connections") or []:
            connection_id = str(connection.get("connectionId") or "")
            models = [str(model.get("id") or "") for model in connection.get("models") or []]
            models = [model_id for model_id in models if model_id]
            if not connection_id or not models:
                continue
            # 一条连接一段（`addSection`）：分组本身就是"这两个同名模型不是一回事"的证据。
            menu.addSection(_connection_label(connection) or connection_id)
            for model_id in models:
                action = menu.addAction(row_text(connection, model_id))
                action.setCheckable(True)
                action.setChecked((connection_id, model_id) == current)
                action.triggered.connect(
                    lambda _checked=False, cid=connection_id, mid=model_id:
                    switch_model(panel, cid, mid))
    if menu.isEmpty():
        unavailable = menu.addAction("还没有已保存的模型")
        unavailable.setEnabled(False)
    _add_effort_section(panel, menu)
    menu.addSeparator()
    manage = menu.addAction("管理模型…")
    manage.triggered.connect(lambda: open_model_settings(panel))


def _effort_label(level: str) -> str:
    """一档的内部取值 → 菜单上那个字（认不出来按自动档说，不编一个档位）。"""
    for value, label in REASONING_EFFORT_CHOICES:
        if value == level:
            return label
    return REASONING_EFFORT_CHOICES[0][1]


def _add_effort_section(panel, menu: QMenu) -> None:
    """模型行之后追加「思考档位」（顶栏就是选模型/选权限的地方）。

    这一段与"菜单里有没有模型"无关：用户可以先选档位再换模型。模型没声明任何档位时
    这里照样显示，但**不额外说明**——选中的那一档到时候发不发，由启动那一刻模型声明过
    什么决定（`model_caps.efforts_of`），不是菜单该许诺的事。
    """
    from .harness_session import reasoning_effort_level

    menu.addSection(REASONING_EFFORT_SECTION)
    current = reasoning_effort_level(getattr(panel, "config", None))
    actions: list[Any] = []
    for value, label in REASONING_EFFORT_CHOICES:
        action = menu.addAction(label)
        action.setCheckable(True)
        action.setChecked(value == current)
        action.setData(value)
        action.triggered.connect(
            lambda _checked=False, level=value, group=actions:
            switch_reasoning_effort(panel, level, actions=group))
        actions.append(action)


def _sync_effort_checks(actions, level: str) -> None:
    """把这一组勾选对齐到刚写下的那一档（五个选项是互斥的，不是五个独立开关）。"""
    for action in actions or ():
        action.setChecked(str(action.data() or "") == level)


def switch_reasoning_effort(panel, level: str, *, actions=()) -> bool:
    """把思考档位写进 `chat_reasoning_effort` 并保存配置。

    写盘走**既有的那一条**通道（`Config.set` + `Config.save`，设置页每一行都是这么写的），
    不新造第二个写盘入口。档位是**进程级**的启动参数，所以提示只说"下一轮生效"，不说
    "已生效"；保存失败时状态行如实说没保存（按自动档说，绝不改成"已设为…"）。
    """
    from .harness_session import REASONING_EFFORT_CONFIG_KEY

    config = getattr(panel, "config", None)
    if config is None:
        panel._set_state("这个窗口读不到配置，思考档位没有保存")
        return False
    try:
        config.set(REASONING_EFFORT_CONFIG_KEY, level)
        saved = bool(config.save())
    except Exception as exc:  # noqa: BLE001 - 保存失败要可见，不静默假装写成功
        panel._set_state(human_error.text(exc, hint="再选一次这一档"))
        return False
    if not saved:
        panel._set_state("思考档位没有保存：配置没能写到磁盘（磁盘空间或权限）；再选一次这一档")
        return False
    _sync_effort_checks(actions, level)
    panel._set_state(REASONING_EFFORT_WRITTEN.format(label=_effort_label(level)))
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
        client = AiSettingsClient(connection_for(panel), config=panel.config)
        for attempt in range(2):
            draft = client.load(PAGE_MODELS)
            selected = next((row for row in draft.document.get("connections") or []
                             if row.get("connectionId") == connection_id), None)
            if selected is None or not any(str(row.get("id")) == model_id
                                           for row in selected.get("models") or []):
                panel._set_state("这个模型已不在连接目录里；模型菜单里已经没有了")
                return False
            patch = {"assistantModelRef": {
                "connectionId": connection_id,
                "modelId": model_id,
                "protocol": selected["protocol"],
            }}
            candidate = Draft(PAGE_MODELS, patch, draft.revision)
            result = client.save_with_receipt_retry(candidate, attempts=2)
            if result.committed:
                break
            if attempt == 1:
                panel._set_state("模型没有切换：另一个窗口连着改了几次，稍后再选一次")
                return False
            # 第一次冲突：重读一次、拿赢家的 revision 再来（用户零操作）
        else:  # pragma: no cover - 上面的循环一定会 break 或 return
            return False
        mirror_provider(panel.config, result.document)
    except Exception as exc:  # noqa: BLE001 - 切换失败要可见，不改顶栏假状态
        panel._set_state(human_error.text(exc, hint="再选一次这个模型"))
        return False
    panel.refresh_status()
    panel._set_state(f"已切换为 {model_id} · 下一轮提问生效")
    if menu is not None and menu.isVisible():
        # 菜单还开着：勾选对到新的那一行（不让用户看到一份过期的勾）
        populate(panel, menu)
    return True
