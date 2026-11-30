# -*- coding: utf-8 -*-
"""助手面板的装配入口（S3–S4）：`PetInstance.open_assistant()` 的实现体。

**为什么装配逻辑不在 `pet/app.py` 里**：那是 4.5.0 C 线的结构行预算骨架
（`tests/test_architecture.py::test_c_line_structural_line_budgets`，预算 4988 行，
2026-10-31 核准实测 4965，余量 23 行）。按 `AGENTS.md` 的纪律「新职责先拆进对应职责
模块」，`PetInstance` 那边只留一行转发，装配、闸门与收口全在这里。

**依赖的面**（都是 `PetInstance` 的既有窗口装配约定，本模块不新造协议）：

- `enable_chat`：构建变体能力 ∧ chat 模块激活（助手复用 chat 的 provider / 工具内核）；
- `config`：配置视图（助手读 `chat_agent_*` / `assistant_persona`）；
- `_chat_host()`：窗口宿主（legacy 拓扑是 `PetWindow`，overlay 拓扑是 sprite 壳适配）；
- `_chat_window_usable()` / `_present_dialog()` / `_defer_while_popup_active()`：缓存槽判定、
  延迟呈现（菜单跟踪期不能 show）、弹窗互斥；
- `shell.system_notify`（B4）：面板的后台交付通知出口——**就是聊天窗用的那一个方法**
  （`app.py` 的 `open_modern_chat` / `open_legacy_chat` 传的是同一个），本模块只负责
  取出来注入，不新造第二套通知实现；取不到（独立进程 / 替身 / 没有 shell）就注入
  `None`，面板退化成"不发、不报错"；
- `assistant_panel` 槽位：**本模块是它的唯一建立点**（首次打开或任何一次被拒的调用都会
  把它设成 `None`，这样 `PetInstance` 不必为一个可选窗口占一行骨架预算）。

槽位语义：busy 关窗只隐藏，槽位继续指向同一面板以便重开；idle 关窗才销毁
（`pet/chat/lifecycle.release_window_when_idle`），`finished` 一到就把槽位清空——
否则下次打开会去 `show()` 一个已排队删除的对象。

B4 的回跳（`reveal_session`）也走这里的槽位：点通知时面板可能已经被延迟释放，
所以它先 `open_panel(instance)`（按需新建），再 `select_session`，最后**核对**
`current_session_id()`——`select_session` 在忙时/会话不在时会静默早退。
"""

from __future__ import annotations

import logging
from functools import partial

from . import pet_voice

log = logging.getLogger(__name__)


def notifier_for(instance):
    """这个实例的通知出口：`AppShell.system_notify`（B4）+ 桌宠那一句（4.5 收口）。

    **不新造第二套通知实现**：聊天窗（`app.py` 的 `open_modern_chat` /
    `open_legacy_chat`）拿的就是同一个方法，自绘右下角气泡、栈式排布、点击回跳
    都在那一个实现里。取不到（独立设置进程、测试替身、没有 shell）就返回
    `None`——面板把它当"没有出口"，不发、不报错、不假装发了。

    有桌宠可说话时（`pet_voice.voice_for` 找得到这一轮发起的那只宠）外面再包一层
    `DeliveryNotifier`：它只做两件事——原样转发那条系统通知、顺手让桌宠冒一句短话。
    泡的发生点就是面板判 `notify.should_notify` 为真、调这个出口的那一刻，所以这里
    **不重新判一次**"该不该打扰"。没有桌宠时返回的就是原来那个方法本身（逐位不变）。
    """
    shell = getattr(instance, "shell", None)
    notify = getattr(shell, "system_notify", None)
    if not callable(notify):
        return None
    voice = pet_voice.voice_for(instance)
    if voice is None:
        return notify
    return pet_voice.DeliveryNotifier(notify, voice)


def reveal_session(instance, session_id: str) -> bool:
    """点通知之后：打开/聚焦这个实例的助手面板，并切到那一轮所在的会话。

    返回**是否真的切过去了**。`select_session` 在面板忙（这一轮还在跑）时直接
    早退、会话读不到时也早退，两种都不抛——所以这里必须自己核对
    `current_session_id()`，不许把"没有切换"当成切过去了（也就不许静默地假装
    用户已经看到那一轮的结果）。

    打开走的是 :func:`open_panel`：面板可能已经被延迟释放（隐藏 → 终态 → 释放），
    那一步会按需新建一个，槽位是唯一真源。绑定的是**这个** instance，所以 A 实例
    的通知永远点不到 B 实例的面板上去。
    """
    target = str(session_id or "")
    if not target:
        return False
    open_panel(instance)
    try:
        panel = getattr(instance, "assistant_panel", None)
        current = getattr(panel, "current_session_id", None)
        lookup = getattr(panel, "select_session", None)
        if panel is None or not callable(current) or not callable(lookup):
            return False
        lookup(target)
        switched = str(current() or "") == target
    except Exception:  # noqa: BLE001 - 点通知不许把界面炸掉（面板可能已被释放）
        log.exception("点通知切回会话失败（已忽略）")
        return False
    if not switched:
        log.info("点通知后会话没有切换（面板正忙或这条会话已不在）：%s", target)
    return switched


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
    if window is not None and getattr(window, "_release_committed", False):
        # deleteLater 已不可逆；C++ 对象还没消失也绝不能复活 detached 窗口。
        instance.assistant_panel = None
        window = None
    if usable is not None and not usable(window):
        from .panel import AssistantPanel

        host = None
        chat_host = getattr(instance, "_chat_host", None)
        if callable(chat_host):
            host = chat_host()
        window = AssistantPanel(
            instance.config, pet_window=host,
            # B4：后台交付通知的两个注入口（缺哪个就少那一半能力，都不报错）。
            notifier=notifier_for(instance),
            reveal_session=partial(reveal_session, instance),
        )
        window.finished.connect(
            lambda _result=0, window=window: _forget(instance, window))
        instance.assistant_panel = window

    # 4.5 收口：待批那句。装在**面板对象**上（不是新建面板的分支里），复用已有窗口时
    # 也要有；`watch_approvals` 自己幂等，重复调用不会再装第二只。
    pet_voice.watch_approvals(
        window, pet_voice.voice_for(instance),
        on_click=partial(_reveal_current, instance, window))

    present = getattr(instance, "_present_dialog", None)
    if callable(present):
        present(window)
    elif window is not None:
        window.show()


def _forget(instance, window) -> None:
    """idle 关闭发出 finished 后清空槽位；busy 隐藏不发 finished，槽位继续复用。"""
    if getattr(instance, "assistant_panel", None) is window:
        instance.assistant_panel = None


def _reveal_current(instance, window) -> None:
    """点桌宠那句「有一步要你点头」：回到**这一轮所在的**会话（忙时它自己会核对）。"""
    session_id = ""
    reader = getattr(window, "current_session_id", None)
    if callable(reader):
        try:
            session_id = str(reader() or "")
        except Exception:  # noqa: BLE001 - 面板已被释放：回跳按"没切过去"处理
            log.debug("读当前会话失败（点待批气泡）", exc_info=True)
    reveal_session(instance, session_id)
