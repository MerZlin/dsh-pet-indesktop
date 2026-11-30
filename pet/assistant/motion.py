# -*- coding: utf-8 -*-
"""一次性入场动效（P1）：**只动 opacity，不动 geometry**。

## 为什么只有这一个函数，而且只有一处调用

这一层是 ops5.5 动效规范里唯一获准新增的运动：用户**刚发出**的那条气泡做一次
120ms 的 opacity 0→1（`QEasingCurve.OutCubic`），结束即摘掉 `QGraphicsEffect`。
其余表面一律不动，理由都不是审美取舍：

* 助手正文按 `chat.activity_view.STREAM_TEXT_INTERVAL_MS` 一拍重排一次（`_on_delta` /
  `on_view` → `append_text`），任何入场动画都会被每一拍重启，出现重影；
* 助手气泡创建时是空壳，淡入一个空盒子没有信息量，还把首 token 的可见时间往后推；
* 决策面（审批 / 提问）是"要你在最短路径里看清"的表面，前几帧低对比等于把"要不要批"
  的可见时间往后推；
* 坞 / 待办 / 子任务 / 后台日志的展开都靠 `setFixedHeight` + 逐行 `heightForWidth` 重算，
  高度动画必然挤压内容；
* **geometry / size 动画会被 `_sync_bubble_widths` 覆盖**（它每次都会改 min/max 宽度），
  终态会错位——所以这里只有 opacity。

## 三条硬规则

1. **减少动画时根本不创建 effect**（不是"时长 0 的动画"：那会在第一帧留一个
   opacity≈0 的空白气泡）。平台判据只有一个：`theme.system_animations_enabled()`。
2. **时长只许写成 `theme.motion_ms(theme.MOTION_ENTER_MS)`**：不写字面量、不在这里
   再存一份常量，也不新增"退场/打断"档位（退场一律即时）。
3. **结束即摘**：`finished` 里 `setGraphicsEffect(None)` 并丢引用，稳态零开销
   （`QGraphicsOpacityEffect` 会让子树每帧走离屏合成，本仓量过外壳挂阴影的代价：
   0.26ms → 7.2ms，所以这种效果只许短时、小表面、用完即摘）。

中断规则：同一控件上第二次调用 —— 停掉旧的、立刻置 1.0、**不做新的**（重启会闪，
比不做更糟）。
"""

from __future__ import annotations

import shiboken6
from PySide6.QtCore import QEasingCurve, QPropertyAnimation
from PySide6.QtWidgets import QGraphicsOpacityEffect, QWidget

from . import theme


def _still_alive(widget) -> bool:
    """控件还在不在（`deleteLater` 生效之后，迟到的那一帧什么都不许碰）。"""
    try:
        return shiboken6.isValid(widget)
    except RuntimeError:          # C++ 那一半已经销毁
        return False


def fade_in(widget: QWidget, *, default_ms: int | None = None):
    """给一个控件做一次 opacity 0→1 的入场；返回动画对象（没做则 ``None``）。

    没做的情况有三种，都返回 ``None``：控件被显式隐藏、系统要求减少动画（时长 0）、
    或者同一控件上已有一次淡入在进行（那一次会被立刻置 1.0 收尾，不再叠加新的）。
    """
    # 判据用 `isHidden()`（**显式**隐藏）而不是 `isVisible()`：刚插进布局的气泡在第一次
    # 布局结算之前 `isVisible()` 还是 False，用它当闸就等于"刚发出的那条永远不淡入"。
    if widget is None or widget.isHidden():
        return None
    ms = theme.motion_ms(theme.MOTION_ENTER_MS if default_ms is None else default_ms)
    if ms <= 0:
        # 减少动画：连 effect 都不创建（否则第一帧会是一个几乎空白的气泡）。
        return None
    running = getattr(widget, "_motion_fade", None)
    if running is not None:
        try:
            running.stop()
        except RuntimeError:
            pass
        effect = widget.graphicsEffect()
        if isinstance(effect, QGraphicsOpacityEffect):
            effect.setOpacity(1.0)
        widget.setGraphicsEffect(None)
        widget._motion_fade = None
        return None
    effect = QGraphicsOpacityEffect(widget)
    effect.setOpacity(0.0)
    widget.setGraphicsEffect(effect)
    animation = QPropertyAnimation(effect, b"opacity", widget)
    animation.setDuration(int(ms))
    animation.setStartValue(0.0)
    animation.setEndValue(1.0)
    animation.setEasingCurve(QEasingCurve.Type.OutCubic)

    def _settle(*_args) -> None:
        # 先判活：动画中被隐藏 / 销毁时，控件可能已经没有 C++ 那一半了。
        holder = widget
        if not _still_alive(holder):
            return
        try:
            holder.setGraphicsEffect(None)
        except RuntimeError:
            return
        holder._motion_fade = None

    animation.finished.connect(_settle)
    widget._motion_fade = animation
    animation.start(QPropertyAnimation.DeletionPolicy.DeleteWhenStopped)
    return animation


def fade_ms(default_ms: int | None = None) -> int:
    """这一次入场实际会用的毫秒数（0 = 不做；探针与用例读它）。"""
    return theme.motion_ms(theme.MOTION_ENTER_MS if default_ms is None else default_ms)


__all__ = ["fade_in", "fade_ms"]
