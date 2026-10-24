# -*- coding: utf-8 -*-
"""助手面板的装配入口（S3–S4）：`PetInstance.open_assistant()` 的实现体。

**为什么装配逻辑不在 `pet/app.py` 里**：那是 4.5.0 C 线的结构行预算骨架
（`tests/test_architecture.py::test_c_line_structural_line_budgets`，预算 4988 行，
本次改动前实测 4984，只剩 4 行余量）。按 `AGENTS.md` 的纪律「新职责先拆进对应职责
模块」，`PetInstance` 那边只留一行转发，装配、闸门与收口全在这里。

**依赖的面**（都是 `PetInstance` 的既有窗口装配约定，本模块不新造协议）：

- `enable_chat`：构建变体能力 ∧ chat 模块激活（助手复用 chat 的 provider / 工具内核）；
- `config`：配置视图（助手读 `chat_agent_*` / `assistant_persona`）；
- `_chat_host()`：窗口宿主（legacy 拓扑是 `PetWindow`，overlay 拓扑是 sprite 壳适配）；
- `_chat_window_usable()` / `_present_dialog()` / `_defer_while_popup_active()`：缓存槽判定、
  延迟呈现（菜单跟踪期不能 show）、弹窗互斥；
- `assistant_panel` 槽位：**本模块是它的唯一建立点**（首次打开或任何一次被拒的调用都会
  把它设成 `None`，这样 `PetInstance` 不必为一个可选窗口占一行骨架预算）。

槽位语义与聊天窗一致：关闭即销毁（`pet/chat/lifecycle.release_window_when_idle`），
`finished` 一到就把槽位清空——否则下次打开会去 `show()` 一个已排队删除的对象。
"""

from __future__ import annotations

import logging

log = logging.getLogger(__name__)


def open_panel(instance) -> None:
    """在 `PetInstance` 上打开助手面板（非模态；已开着就复用）。"""
    if getattr(instance, "assistant_panel", None) is None:
        # 槽位的建立点（见模块 docstring）：被拒的调用也会建立它，便于调用方与测试读取。
        instance.assistant_panel = None

    if not getattr(instance, "enable_chat", True):
        # 助手复用 chat 的 provider / 工具内核 / 确认卡；chat 不可用时没有引擎。
        return

    # 功能模块闸（执行接缝落点，不只是菜单投影）：模块停用后即使旧布局残留、
    # 用户自定义菜单里还挂着节点、或外部直接调这个方法，这里一律早退。
    from ..feature_activation import is_active

    if not is_active("assistant"):
        return

    from .. import module_manifest

    # no-chat 变体里两个包都不在：`find_spec` 会把 `--add-data` 留下的空目录当成
    # PEP 420 命名空间包，所以 `module_present` 是唯一可靠判据。
    if not module_manifest.module_present("pet.chat"):
        return
    if not module_manifest.module_present("pet.assistant"):
        return

    defer = getattr(instance, "_defer_while_popup_active", None)
    if callable(defer) and defer("assistant-panel", lambda: open_panel(instance)):
        return

    usable = getattr(instance, "_chat_window_usable", None)
    window = instance.assistant_panel
    if usable is not None and not usable(window):
        from .panel import AssistantPanel

        host = None
        chat_host = getattr(instance, "_chat_host", None)
        if callable(chat_host):
            host = chat_host()
        window = AssistantPanel(instance.config, pet_window=host)
        window.finished.connect(
            lambda _result=0, window=window: _forget(instance, window))
        instance.assistant_panel = window

    present = getattr(instance, "_present_dialog", None)
    if callable(present):
        present(window)
    elif window is not None:
        window.show()


def _forget(instance, window) -> None:
    """窗口收起（关闭即销毁）后清空槽位，避免下一次打开用到死对象。"""
    if getattr(instance, "assistant_panel", None) is window:
        instance.assistant_panel = None
