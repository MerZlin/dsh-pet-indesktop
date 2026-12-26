# -*- coding: utf-8 -*-
"""状态行与细头工作区那一格的**事实**（零 Qt 纯函数 + 两个轻量 dataclass）。

面板的 `refresh_status()` 现在只做两件事：把这里的取值挂到控件上、按顺序触发别的
刷新（模式位 / 计划态标 / 空态建议）。"这一行到底该说什么"不再就地写在面板方法里。

它读的是 `pet/assistant/turn.py` 那批**既有事实**（`status_summary` /
`workspace_detail` / `workspace_parts` / `auto_exec_confirmed` /
`needs_confirmation`），本模块**不新造第二套能力判定**，只把"取哪几条、怎么拼、
哪一句进悬停、什么时候藏、路径行多宽"收在一处。

为什么是纯函数：这层要在没有 QApplication 的进程里被直接验（三个开关的八种组合、
模型空着、长文案不被截断）。`apply_to` 只调鸭子类型的 setter，本模块不 import Qt，
也不 import `theme`——排版归控件，事实归这里。
"""

from __future__ import annotations

from dataclasses import dataclass

#: 浮层里那行**可复制路径**的宽度下限（px）。去掉重复事实行之后浮层只剩 `QLineEdit`
#: 的默认 sizeHint（十几字），"可复制的路径"反而看不全，所以下限按真实路径的排版
#: 宽度给；封顶 :data:`PATH_MAX_PX`（再长就选中/复制，不靠撑宽窗口解决）。
PATH_MIN_PX = 180
PATH_MAX_PX = 420
#: 除了排版宽度之外留给光标与行内留白的余量（px）。
PATH_PADDING_PX = 32

# 「执行每次都要确认」这件事留在**设置说明 + 真实确认卡**里；细头只在悬停时说一句，
# 不常驻一枚警句 chip（用户反馈：一屏安全提示太丑）。两句都只陈述此刻的事实。
FULL_TRUST_HINT = "执行已开启：助手跑内置配方不再弹确认框（完全授权），每次执行都有记录。"
ASK_EACH_TIME_HINT = "执行已开启：每条命令都会先弹一次确认框。"


@dataclass(frozen=True)
class StatusLine:
    """细头那一行：屏上原文 + 悬停时的完整依据 + 免确认徽标要不要出现。

    ``exec_badge`` 与悬停里那句执行提示读的是**同一次** `auto_exec_confirmed`——
    同一帧里两处说两件事正是"能导入模型却选不了图片"那类体验的来源。
    """

    text: str = ""
    tooltip: str = ""
    exec_badge: bool = False


def status_line(config, *, settings=None, facts=None) -> StatusLine:
    """这一帧的能力事实：模型 · 能力回顾（工作区**不重复**，它在细头那颗按钮里）。

    ``settings`` 是面板已经取好的 `config.chat_settings()`（一次刷新只读一次配置）；
    不传就自己取。``facts`` 是调用方已经算好的 `turn.workspace_facts`——三个根一次
    刷新只解析一次，顶栏重画不该为同一份事实付两遍（`resolve_workspace_root` 实测
    约 6.6 ms）。
    """
    from . import turn as turn_mod  # 面板启动时不要为这层拉起 turn（启动第二刀）

    settings = config.chat_settings() if settings is None else settings
    facts = turn_mod.workspace_facts(config) if facts is None else facts
    model = str(settings.active_config.model or "")
    # 工作区**不重复**——它在细头那颗按钮的浮层里（可复制的那一行），这一行只留
    # "工具被关掉了" 这类能力事实。
    summary = turn_mod.status_summary(config, facts=facts, include_workspace=False)
    text = " · ".join(filter(None, (model, summary)))
    # 模型选择器只解释模型，不把工作区三个根与授权说明倒成一整块悬停文本。
    # 工作区详情归工作区选择器，权限后果归权限选择器；三类事实各有自己的家。
    exec_badge = turn_mod.auto_exec_confirmed(config)
    return StatusLine(text=text, tooltip=(f"当前模型：{model}" if model else "尚未配置模型"),
                      exec_badge=exec_badge)


@dataclass(frozen=True)
class WorkspaceRow:
    """细头那颗工作区按钮 + 它浮层里两行，此刻各该显示什么。

    细头那一格与浮层里的事实行**共用同一份分段真值**（`turn.workspace_parts`）：第一
    段是"工作区 桌面"（短名归一化在 `turn._short_label`，桌面根写中文），剩下的段
    （执行根 / 可读根 / 待重启）只有真的不同才存在。改前面板用
    `Path(write_root).name` 自己取目录名 ⇒ 桌面根写成英文「Desktop」，于是浮层那行
    "事实"与按钮不相等，把「工作区 桌面」原样又打了一遍（2026-11-01 ops5.5 复审尾巴
    P2：同一个事实的第二份实现 + 浮层重复行）。
    """

    #: 三处共用的悬停依据（三个根的绝对路径 + 待重启说明）
    detail: str = ""
    #: 浮层第一行那**可复制**的路径（没有写权限时是空串：不编一个路径出来）
    path_text: str = ""
    path_visible: bool = False
    #: 路径行的最小宽度（0 = 这次不动它）
    path_min_width: int = 0
    #: 细头那一格："工作区 桌面"（写根不可用时为空串）
    label: str = ""
    label_visible: bool = False
    accessible_name: str = ""
    #: 浮层第二行：按钮已经说过的那段不再重复，只剩执行根 / 可读根 / 待重启
    fact_text: str = ""
    fact_visible: bool = False

    def apply_to(self, *, edit=None, button=None, fact=None) -> None:
        """把这份事实写到三个控件上（鸭子类型的 setter，任一为 ``None`` 就跳过）。

        为什么要一个写入器：这三格**怎么配**（谁拿哪段字、什么时候藏、路径行要不要
        撑宽）是同一件事的三面，散在面板里就又会各写一遍。这里不 import Qt，所以
        没有 QApplication 也能测。
        """
        if edit is not None:
            edit.setText(self.path_text)
            edit.setVisible(self.path_visible)
            edit.setToolTip(self.detail)
            edit.setCursorPosition(0)
            if self.path_min_width:
                edit.setMinimumWidth(self.path_min_width)
        if button is not None:
            button.setText(self.label)
            button.setVisible(self.label_visible)
            button.setToolTip(self.detail)
            button.setAccessibleName(self.accessible_name)
            menu = button.menu() if hasattr(button, "menu") else None
            if hasattr(menu, "header_fit"):
                menu.header_fit.refresh(self.label)
        if fact is not None:
            fact.setText(self.fact_text)
            fact.setVisible(self.fact_visible)
            fact.setToolTip(self.detail)


def apply_exec_badge(badge, visible: bool) -> None:
    """免确认徽标：只在「完全授权 + 执行能力开着」时出现（缺一个就是在说一件做不到的事）。

    判定在 :func:`status_line` 的 ``exec_badge``（与悬停那句执行提示同一次读数）。
    ``badge`` 为 ``None``（构造早期那枚控件还没建）就跳过——与 `WorkspaceRow.apply_to`
    同一条鸭子类型口径，本模块不 import Qt。
    """
    if badge is not None:
        badge.setVisible(bool(visible))


def workspace_row(config, *, facts=None, advance=None) -> WorkspaceRow:
    """细头那一格与浮层两行该显示什么（``advance`` = 路径那串字排版后的宽度）。

    ``advance`` 由面板用**那个控件的**字体度量算（本模块不碰字体）；不传就不动
    最小宽度。文字一律不截断：这里给的是完整路径与完整短名，省略是布局层的事。
    """
    from . import turn as turn_mod  # 同上：这一层不在面板 import 期拉起 turn

    facts = turn_mod.workspace_facts(config) if facts is None else facts
    detail = turn_mod.workspace_detail(config, facts=facts)
    write_root = str(getattr(facts, "write_root", "") or "")
    writable = bool(getattr(facts, "writable", False))
    # 路径行只放真路径：没有写权限时不编一个路径出来
    path_text = write_root if (writable and write_root) else ""
    path_min_width = 0
    if write_root and advance is not None:
        # 浮层宽度按路径本身给：改前那行重复事实（"工作区 桌面 · 执行…"）顺手把浮层
        # 撑宽了；去掉之后只剩默认 sizeHint。下限按真实路径的排版宽度给，封顶
        # `PATH_MAX_PX`（再长就选中/复制）。
        path_min_width = max(PATH_MIN_PX, min(PATH_MAX_PX, int(advance) + PATH_PADDING_PX))
    parts = turn_mod.workspace_parts(config, facts=facts)
    # 细头那一格："工作区 桌面"；写根不可用时不编一个名字出来（与路径行同一条规矩）
    label = parts[0] if (writable and write_root and parts) else ""
    # 事实行：按钮已经说过的那一段不再重复；剩下的话（执行根 / 可读根 / 待重启）
    # 才值得占一行，没有就整行收掉。
    fact_text = " · ".join(parts[1:]) if label else " · ".join(parts)
    return WorkspaceRow(
        detail=detail,
        path_text=path_text,
        path_visible=bool(writable and write_root),
        path_min_width=path_min_width,
        label=label,
        label_visible=bool(label),
        accessible_name=(f"工作区 {write_root}（点击查看可复制的路径）" if label
                         else "查看工作区"),
        fact_text=fact_text,
        fact_visible=fact_text != "",
    )
