# -*- coding: utf-8 -*-
"""只读事实行：一句话必须读得全，而且不许靠横向滚动读完。

**为什么不是 `QPushButton`**：设置页上「能做到哪一步（只读）」「要不要先问我（只读）」是
只读的事实回显——点一下只给"去哪儿改"的提示，不改任何值。它们原来是无边框
`QPushButton`，而按钮里的文字**既不换行也不省略**：`sizeHint().width()` 就是整句话的
像素宽。150% 字体下这一句约 864px，把整个页面的最小宽度顶到 1154px，于是在窄窗
（compact 720 / standard 900）上出现横向滚动条（实测 range 462 / 282），用户要横着拖才能
读完一句只读事实。

**为什么选换行，而不是省略号 + tooltip**：这两行是**成句的事实**（"这一档能做什么"、
"会不会先问你"），不是路径或 ID 这类标识符。省略号会把"哪一档、后果是什么"截掉一半，
而这一行点下去是"去输入区改"，**没有展开看全文这条退路**；tooltip 还要 hover 才出现，触
屏与键盘用户拿不到。所以整句按可用宽度换行，始终完整可见。

**语义一位不变**：`text()` 仍是那一整句（测试读它），`clicked` 仍然只表示"点了一下"
（消费方拿它更新状态行），值一个都不写；键盘可达（Tab 聚焦、空格/回车触发）并画焦点框。

## 三种放不放得下的形状（W69）

同一页上"读不全"有三种原因，处理方式不能混：

| 形状 | 控件 | 画法 |
|---|---|---|
| 成句的只读事实 | `WrappingFact`（`ReadOnlyFact` 的基类） | 整句按可用宽度换行；**单个超长 token**（一句话里引用的路径/URL）不许把整列顶宽——最小宽封顶 `MAX_MIN_WIDTH_EM` 个字符宽，超了就让那一段折行 |
| 路径 / ID / URL | `ElidedFact` | 单行、中间省略，全文进 tooltip 与无障碍名；**不换行**（一条路径折成三行是乱码） |
| 能点的只读事实 | `ReadOnlyFact` | 上面第一条 + 可聚焦、可触发 |

为什么 `minimumSizeHint()` 要封顶而不是只设 `setWordWrap(True)`：`QLabel` 开了换行之后
`minimumSizeHint().width()` 仍是**最长那个不可断的 token**（实测一句带 110 字符 Windows
路径的说明 = 624px），布局按它给列要最小宽，于是整页被顶宽、右列只能横滚。封顶之后
Qt 会在那个 token 内部折行（`heightForWidth` 实测 400px→54px 高、200px→96px 高，说明是
折行而不是裁字），所以信息一个都不丢。
"""
from __future__ import annotations

from PySide6.QtCore import QSize, Qt, Signal
from PySide6.QtGui import QPainter, QPalette
from PySide6.QtWidgets import QLabel, QSizePolicy, QStyle, QStyleOptionFocusRect, QWidget

#: 一句话最小的宽度上限（单位 = 这一个字体下的平均字宽）。
#: 20 个字宽：够放下"这一档能做什么"这种半句话，又不至于让一条路径把列顶到屏外
#: （26 字宽那一档实测把 860 窗下的正文列挤到只剩 16px 余量，太薄）。
MAX_MIN_WIDTH_EM = 20


class WrappingFact(QLabel):
    """一条只读事实：整句按可用宽度换行，单个超长 token 不许把整列顶宽。"""

    def __init__(self, text: str = "", parent: QWidget | None = None):
        super().__init__(parent)
        self.setWordWrap(True)
        # 文案里有「」（）这类全角标点：按纯文本画，`setText` 里的 `<`/`&` 不会被当标记。
        self.setTextFormat(Qt.TextFormat.PlainText)
        # 宽度可以缩（换行兜住），高度按换行结果要够——否则就是"没滚动条但字被裁"。
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Minimum)
        self.setText(text)

    def minimumSizeHint(self) -> QSize:  # noqa: N802 - Qt API
        """最小宽封顶：一句话里引用的那条长路径不该决定整列多宽。"""
        hint = super().minimumSizeHint()
        cap = self.fontMetrics().averageCharWidth() * MAX_MIN_WIDTH_EM
        return QSize(min(hint.width(), cap), hint.height())


class ElidedFact(QLabel):
    """一条放不下的标识符（路径 / ID / URL）：单行中间省略，全文进 tooltip 与无障碍名。

    为什么不换行：一条 Windows 路径折成两三行之后，用户既读不出层级也不能照着敲；
    省略号至少保住了"这是一条路径、它有多长、两头的名字是什么"。
    """

    def __init__(self, text: str = "", parent: QWidget | None = None,
                 mode: Qt.TextElideMode = Qt.TextElideMode.ElideMiddle):
        super().__init__(parent)
        self.setTextFormat(Qt.TextFormat.PlainText)
        self._mode = mode
        self._full = ""
        # 宽度由列给，**绝不按内容撑**：否则一条长路径就把整列顶宽（这正是要修的病）。
        # 横向 `Ignored` = 布局不看它的 sizeHint；`setMinimumWidth(0)` 保证没有下限。
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.setMinimumWidth(0)
        self.setText(text)

    def full_text(self) -> str:
        """没被省略的那一份原文（tooltip 与无障碍名里也是它）。"""
        return self._full

    def setText(self, text: str) -> None:  # noqa: N802 - Qt API
        self._full = str(text or "")
        # 全文两个出口：鼠标悬停（看到）与读屏/测试（读到）。
        self.setToolTip(self._full)
        self.setAccessibleName(self._full)
        self._apply_elide()

    def resizeEvent(self, event) -> None:  # noqa: N802 - Qt API
        super().resizeEvent(event)
        # 用事件里的尺寸而不是 `self.width()`：Qt 派发 resize 事件时几何不一定已经落定
        # （实测按 `self.width()` 取到的是**上一档**宽度，省略量算错）。
        self._apply_elide(event.size().width())

    def minimumSizeHint(self) -> QSize:  # noqa: N802 - Qt API
        return QSize(0, super().minimumSizeHint().height())

    def _apply_elide(self, width: int | None = None) -> None:
        if width is None:
            width = self.width()
        usable = max(0, width - 2)
        shown = self._full
        if usable > 0:
            shown = self.fontMetrics().elidedText(self._full, self._mode, usable)
        if super().text() != shown:
            super().setText(shown)


class ReadOnlyFact(WrappingFact):
    """一条只读事实：整句按可用宽度换行，可点（只发信号）、可聚焦。"""

    clicked = Signal()

    def __init__(self, text: str = "", parent: QWidget | None = None):
        super().__init__(text, parent)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    # ---------------------------------------------------------------- 激活
    def click(self) -> None:
        """与 `QAbstractButton.click()` 同名同义：程序化触发一次"点了一下"。"""
        self.clicked.emit()

    def mouseReleaseEvent(self, event):
        # 只有"按下和松开都在自己身上"才算点击（与按钮一致：拖出去松开不触发）。
        if event.button() == Qt.MouseButton.LeftButton and self.rect().contains(
            event.position().toPoint()
        ):
            self.clicked.emit()
        super().mouseReleaseEvent(event)

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key.Key_Space, Qt.Key.Key_Return, Qt.Key.Key_Enter):
            self.clicked.emit()
            event.accept()
            return
        super().keyPressEvent(event)

    # ---------------------------------------------------------------- 焦点
    def paintEvent(self, event):
        super().paintEvent(event)
        if not self.hasFocus():
            return
        option = QStyleOptionFocusRect()
        option.initFrom(self)
        option.rect = self.rect().adjusted(0, 0, -1, -1)
        option.backgroundColor = self.palette().color(QPalette.ColorRole.Window)
        painter = QPainter(self)
        self.style().drawPrimitive(
            QStyle.PrimitiveElement.PE_FrameFocusRect, option, painter, self
        )
