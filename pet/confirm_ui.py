# -*- coding: utf-8 -*-
"""确认面的**通用 UI 依赖**（不依赖 `pet.chat`：no-chat 打包变体也要能用）。

**为什么单独一个模块**（2026-10-24，缺陷 B）：受控执行确认框（`pet.chat.exec_confirm`）
与定时任务确认卡（`pet.scheduler.create_confirm`）共用同一套"防伪造的可见面"零件——
父窗归一、真实鼠标按下判定、纯文本清洗。这些零件原先住在 `pet.chat.exec_confirm`
里，于是 `create_confirm` 在**模块顶层** `import pet.chat`：no-chat 变体
（PyInstaller `--exclude-module pet.chat`）里定时任务的创建/取消永远返回 `no_surface`
（`runtime.build_service()` 把 `ModuleNotFoundError` 吞成 `confirmer = None`），而测试
环境里 `pet.chat` 齐全，这条只在产物上发生。

依赖方向必须是"确认面 → 通用零件"，不是"定时任务 → chat"。本模块只依赖 Qt，落在
`pet/` 顶层（两个确认面各在自己的包里，谁也不该 import 另一个）。

**仍然只有一处实现**：`_GuardedButton` 的真实按下判定、"程序化 click 不算点击"这些
纪律在这里定义一次，`pet.chat.exec_confirm` 继续 re-export 旧名以保兼容——两扇门共用
同一份代码，才不会出现"这扇门拦了、那扇门忘了"。

**授权档位（2026-10-25）不影响本模块**：用户的「免确认执行」（完全授权）绕过的是
`pet.chat.exec_confirm` 那张整卡，而不是这里任何一道防伪造判定——真实按下、nonce、
纯文本消毒在卡片出现时照旧全部生效。本模块也因此不需要知道档位的存在。
"""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QPushButton, QWidget

__all__ = ["BIDI_CONTROLS", "sanitize_display", "widget_parent"]

#: 双向控制符（含九种显式嵌入/覆盖与三个孤立标记）：显示前一律剥掉。
BIDI_CONTROLS = frozenset(
    [chr(code) for code in range(0x202A, 0x202F)]
    + [chr(code) for code in range(0x2066, 0x206A)]
    + ["\u200e", "\u200f"]
)


def sanitize_display(text: object) -> str:
    """把任意文本变成可安全显示的纯文本：去控制字符、去双向控制符、统一换行。"""
    body = "" if text is None else str(text)
    out: list[str] = []
    for char in body:
        if char in BIDI_CONTROLS:
            continue
        code = ord(char)
        if code == 0x09:
            out.append("    ")
        elif char in ("\r", "\n"):
            out.append("\n")
        elif code < 0x20 or code == 0x7F or 0x80 <= code <= 0x9F:
            out.append(f"\\x{code:02x}")
        else:
            out.append(char)
    return "".join(out)


def widget_parent(parent: object) -> QWidget | None:
    """把候选父窗归一成 `QWidget`（两个确认框的 `_present` 共用这一处判定）。

    `QDialog(parent=...)` 只接受 `QWidget`。overlay 拓扑下 `app.win` 是 `OverlayShell`
    （QObject，不是 QWidget）：原样当 parent 会在对话框**构造期**抛 `TypeError`，而建窗发生
    在 queued 槽里——异常被 Qt 吞掉，调用线程只能等到 `_SHOW_TIMEOUT_S` 后按 `no_surface`
    收场（用户感受到的是"让它建个定时任务"永远失败）。非 QWidget 一律按"无父窗"处理：
    对话框照常独立弹出，只是不跟随某个窗口。
    """
    return parent if isinstance(parent, QWidget) else None


class _GuardedButton(QPushButton):
    """只接受**真实鼠标按下-释放**的按钮。

    Qt 的 `QAbstractButton.click()` 会合成 `pressed → released → clicked`，所以「有没有
    `pressed` 信号」区分不出程序化激活；能区分的是「有没有真的收到过鼠标按下事件」。
    这个子类只在 `mousePressEvent` 里置位，`clicked` 发出之后立刻清掉——`click()` /
    `animateClick()` / `QMetaObject.invokeMethod(..., "click")` 都不经过这条路径。

    诚实边界：同进程代码投递**真实鼠标事件**（`QTest.mouseClick`）仍然能通过——那等价于
    已经能执行任意代码（§0.4），本层拦的是「用按钮 API 假装用户点了」。
    """

    def __init__(self, text: str, parent=None) -> None:
        super().__init__(text, parent)
        self._real_press = False

    def mousePressEvent(self, event) -> None:  # noqa: N802 - Qt 接口
        if event.button() == Qt.MouseButton.LeftButton:
            self._real_press = True
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802 - Qt 接口
        try:
            super().mouseReleaseEvent(event)  # 内部同步发 clicked：此刻标记仍然有效
        finally:
            self._real_press = False

    @property
    def had_real_press(self) -> bool:
        return self._real_press
