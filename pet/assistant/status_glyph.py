# -*- coding: utf-8 -*-
"""活动卡与消息流共用的**状态图形原语**（QPainter 自绘，不用字体字符）。

为什么单独一个模块：这张图形现在既给运行活动卡（待办 / 子任务 / 后台服务）用，也给
消息流的步骤行、运行态行与队列移除用。放在 `activity_dock` 里会让 `cards` 反向依赖
一个"坞"的模块（坞又依赖卡片语言），所以原语单独住一层，谁都能用、谁也不依赖谁。

**五种形态**（`state()` 的取值）：`pending` 细圆环 / `running` 圆环 + 中心点 /
`done` 实心 + 对勾 / `failed` 实心 + 叉 / `stopped` 实心 + 短横。颜色只取 `theme`：
待办与停止共用次级灰，**完成是成功绿、进行中是主色**（两支色相，
2026-11-25 状态色批起二者不再同色），失败才是失败色——"没做完"不是"出错了"。

**为什么自绘**：`✓ ✕ ● ○ ■ ▸ ▾` 这些字符在 offscreen 字体里会画成豆腐块（
`QFontMetrics.inFont` 还会骗你说有），而且不同字号下基线不一致，夹在中文行里忽高忽低。
自绘还顺手解决了"圆形要真的圆"。

:func:`cross_icon` 是同一份画法的**图标版**：队列移除那类"一个动作"按钮用它，
免得为了一个 ✕ 再引入一个字面字符。
"""

from __future__ import annotations

from PySide6.QtCore import QPointF, QRectF, QSize, Qt
from PySide6.QtGui import QColor, QIcon, QPainter, QPalette, QPen, QPixmap, QPolygonF
from PySide6.QtWidgets import QWidget

from . import theme
from .status_words import status_word

#: 状态图形的五个形态。语义只有这些，颜色与形状一一对应（见 `_GLYPH_COLORS`）。
STATE_PENDING = "pending"
STATE_RUNNING = "running"
STATE_DONE = "done"
STATE_FAILED = "failed"
STATE_STOPPED = "stopped"

#: 减少动画时由 StepBar 停在半径 4.8 的静态相位，保留完整的环。
STATIC_PULSE = 0.5

#: 结果名 → 图形形态的别名表（各页自己的词表映射到这里：任务记录用 done/stopped/failed，
#: 后台服务用 running/exited，待办用待办/进行中/完成——形状只认这五个）。
STATUS_GLYPH_STATES = {
    "done": STATE_DONE,
    "stopped": STATE_STOPPED,
    "failed": STATE_FAILED,
    "running": STATE_RUNNING,
    "pending": STATE_PENDING,
}

#: 状态 → 一个词（可访问名与 tooltip 用**词**，不用图形：读屏软件读不出三角形）。
STATE_WORDS = {
    STATE_PENDING: status_word("pending"),
    STATE_RUNNING: status_word("running"),
    STATE_DONE: status_word("done"),
    STATE_FAILED: status_word("failed"),
    STATE_STOPPED: status_word("stopped"),
}

#: 状态 → 图形色。完成与进行中是**两支不同的色相**：完成取成功绿（`theme.SUCCESS`）、
#: 进行中取主色（`theme.INLINE_ACTIVE`）。2026-11-25 之前二者同为 `WATER`，于是"做完了"
#: 与"正在做"在屏上只差形状；形状是给色弱用户留的冗余，不该是唯一的区分手段。
#:
#: 「停下」用 `INK_3`（与次级正文一档）而不是最浅的 `INK_4`：它是**发生过的事**（跑到一半
#: 被停下），不是"还没轮到"；红色只留给真正的失败。
_GLYPH_COLORS = {
    STATE_PENDING: theme.INK_3,
    STATE_RUNNING: theme.INLINE_ACTIVE,
    STATE_DONE: theme.SUCCESS,
    STATE_FAILED: theme.INLINE_FAILURE,
    STATE_STOPPED: theme.INK_3,
}

def state_word(state) -> str:
    """状态 → 一个词（未知状态给"状态未知"，不猜它是哪一种）。"""
    return STATE_WORDS.get(str(state or ""), "状态未知")


# ---------------------------------------------------------------- 公共零件
class StatusGlyph(QWidget):
    """活动卡里统一的状态图形（14×14，QPainter 自绘）。

    五种形态、四种颜色：

    * `pending` 细圆环（次级灰）；
    * `running` 圆环 + 实心中心点（主色 = 正在进行）；
    * `done` 实心圆 + 反色对勾（**成功绿**，与进行中不同色相）；
    * `failed` 实心圆 + 反色叉（失败色）；
    * `stopped` 实心圆 + 反色短横（次级灰）。

    为什么自绘：`▸ ✓ ●` 这些字符在 offscreen 字体里画成豆腐块，而且它们在不同字号下的
    基线不一致，夹在 14px 中文行里会忽高忽低。自绘还顺手解决了"圆形要真的圆"。
    """

    SIZE = 14

    def __init__(self, state: str = STATE_PENDING, parent=None) -> None:
        super().__init__(parent)
        self._state = str(state or STATE_PENDING)
        #: 进行中那枚环的相位（0..1，`StepBar` 的脉冲推它；静态姿势 = STATIC_PULSE）
        self._pulse = STATIC_PULSE
        self.setObjectName("assistant-activity-status")
        self.setProperty("glyphState", self._state)
        self.setFixedSize(self.SIZE, self.SIZE)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setAccessibleName(state_word(self._state))

    # ---- 读 / 写 --------------------------------------------------------
    def state(self) -> str:
        return self._state

    def set_state(self, state) -> None:
        state = str(state or STATE_PENDING)
        if state == self._state:
            return
        self._state = state
        self.setProperty("glyphState", state)
        if self.testAttribute(Qt.WidgetAttribute.WA_WState_Polished):
            self.style().unpolish(self)
            self.style().polish(self)
        self.setAccessibleName(state_word(state))
        self.update()

    def pulse(self) -> float:
        return self._pulse

    def set_pulse(self, value) -> None:
        value = max(0.0, min(1.0, float(value)))
        if abs(value - self._pulse) < 1e-3:
            return
        self._pulse = value
        if self._state == STATE_RUNNING:
            self.update()

    def _ink(self, role: QPalette.ColorRole, fallback: str) -> QColor:
        # 局部 QSS 已经由 Qt 解析（包括 rgba），独立使用时仍有出厂色。
        palette = self.palette()
        if palette.isBrushSet(palette.currentColorGroup(), role):
            return palette.color(role)
        return QColor(fallback)

    def _shape_color(self) -> QColor:
        return self._ink(QPalette.ColorRole.WindowText, _GLYPH_COLORS.get(self._state, theme.INK_3))

    def color(self) -> str:
        return self._shape_color().name().upper()

    def sizeHint(self) -> QSize:  # noqa: N802 - Qt API
        return QSize(self.SIZE, self.SIZE)

    # ---- 画 -------------------------------------------------------------
    def paintEvent(self, event) -> None:  # noqa: N802 - Qt API
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        size = float(min(self.width(), self.height()))
        # 图形在**自己的格子**里居中：行里把它的高度给成行高，圆点就正好落在第一行文字
        # 的中间（14px 的圆点贴 18px 的文字顶部会显得偏高）。
        left = (self.width() - size) / 2.0 + 1.0
        top = (self.height() - size) / 2.0 + 1.0
        box = QRectF(left, top, size - 2.0, size - 2.0)
        color = self._shape_color()
        state = self._state
        if state in (STATE_PENDING, STATE_RUNNING):
            if state == STATE_RUNNING:
                # 相位只改半径，整个周期都保留环与中心点的对比度。
                painter.setPen(QPen(color, 1.6))
                painter.setBrush(Qt.BrushStyle.NoBrush)
                radius = size / 2.0 - 1.6 - 1.2 * (1.0 - self._pulse)
                painter.drawEllipse(box.center(), radius, radius)
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(color)
                painter.drawEllipse(box.center(), 2.4, 2.4)
                return
            pen = QPen(color)
            pen.setWidthF(1.6)
            painter.setPen(pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawEllipse(box.adjusted(0.8, 0.8, -0.8, -0.8))
            return
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(color)
        painter.drawEllipse(box)
        ink = QPen(self._ink(QPalette.ColorRole.HighlightedText, theme.FIELD))
        ink.setWidthF(1.5)
        ink.setCapStyle(Qt.PenCapStyle.RoundCap)
        painter.setPen(ink)
        center = box.center()
        if state == STATE_DONE:
            path = QPolygonF([
                QPointF(box.left() + box.width() * 0.28, center.y() + box.height() * 0.02),
                QPointF(center.x() - box.width() * 0.02, box.bottom() - box.height() * 0.30),
                QPointF(box.right() - box.width() * 0.26, box.top() + box.height() * 0.32),
            ])
            painter.drawPolyline(path)
        elif state == STATE_FAILED:
            span = box.width() * 0.22
            painter.drawLine(QPointF(center.x() - span, center.y() - span),
                             QPointF(center.x() + span, center.y() + span))
            painter.drawLine(QPointF(center.x() + span, center.y() - span),
                             QPointF(center.x() - span, center.y() + span))
        else:                                   # stopped：一条短横
            span = box.width() * 0.22
            painter.drawLine(QPointF(center.x() - span, center.y()),
                             QPointF(center.x() + span, center.y()))

def cross_icon(color: str, size: int = 12, *, width: float = 1.4) -> QIcon:
    """一枚自绘的叉（QIcon）：把"移除这一条"从字体字符变成形状。

    与状态图形同一支笔：笔画宽度 1.4、圆头端点，颜色由调用方给（只许 `theme` 的值）。
    只画一次、缓存成图标——不是动画，也不在每帧重画。
    """
    size = max(8, int(size))
    scale = 2                                   # 高分屏上不糊；图标按逻辑尺寸使用
    pixmap = QPixmap(size * scale, size * scale)
    pixmap.setDevicePixelRatio(scale)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    pen = QPen(QColor(color))
    pen.setWidthF(width)
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    painter.setPen(pen)
    inset = size * 0.28
    painter.drawLine(QPointF(inset, inset), QPointF(size - inset, size - inset))
    painter.drawLine(QPointF(size - inset, inset), QPointF(inset, size - inset))
    painter.end()
    return QIcon(pixmap)
