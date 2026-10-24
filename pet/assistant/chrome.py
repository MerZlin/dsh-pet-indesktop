# -*- coding: utf-8 -*-
"""助手面板的自绘零件（Deep-Sea Workbench）。

这里只放**QSS 说不清**的那几件东西——品牌印记、意图行箭头、状态点、侧轨条目委托、
空态右侧的抽象装饰。它们共同的两条纪律：

1. **不引入位图品牌素材**：品牌是**字体印记**（深蓝面 + 米色「鱼」字或反过来），
   用的是系统可用的中文衬线族；没有任何鲸蛙/鲸鱼图片。取不到衬线就回退雅黑，
   印记还是同一个印记，不会变成一张缺失图。
2. **图标走共享矢量provider**：`pet/context_menus/icons.py` 的语义单色线稿是既有
   图标语言（`add/send/stop/settings/todo/minimize/exit`），本模块只做一件事——把
   那份线稿按本面板的墨色重新覆色（`tinted_icon`），不新画一套图标。
"""

from __future__ import annotations

from PySide6.QtCore import QPointF, QRectF, QSize, Qt
from PySide6.QtGui import (
    QColor,
    QFont,
    QFontMetrics,
    QIcon,
    QImage,
    QPainter,
    QPen,
    QPixmap,
)
from PySide6.QtWidgets import QStyle, QStyledItemDelegate, QWidget

from ..context_menus.icons import vector_widget_icon
from . import theme

#: 侧轨会话条目的行高（深色列里一行的高度，比白底列表略松）。
RAIL_ROW_HEIGHT = 34


def _rgba(value: str, alpha: int) -> QColor:
    color = QColor(value)
    color.setAlpha(max(0, min(255, int(alpha))))
    return color


def tinted_icon(
    host: QWidget,
    name: str,
    color: str,
    size: int = 16,
    *,
    disabled_color: str | None = None,
) -> QIcon:
    """取共享矢量线稿，按本面板的墨色覆色成 QIcon。

    共享 provider 的描边色是按它自己的表面（菜单/设置窗，`#595959` 或 `#d6d6d6`）
    烘进像素的，深蓝侧轨上那两个灰都不对。这里按 alpha 整体覆色：形状与抗锯齿
    边缘原样保留，只换颜色——图标语言仍然只有一套。
    """
    base = vector_widget_icon(host, name, size)
    icon = QIcon()
    for scale in (1.0, 1.25, 1.5, 2.0):
        pixel = max(1, round(size * scale))
        pixmap = base.pixmap(QSize(pixel, pixel))
        icon.addPixmap(_recolor(pixmap, color))
    if disabled_color:
        disabled = base.pixmap(QSize(max(1, round(size * 2)), max(1, round(size * 2))))
        icon.addPixmap(_recolor(disabled, disabled_color), QIcon.Mode.Disabled)
    return icon


def _recolor(source: QPixmap, color: str) -> QPixmap:
    image = source.toImage().convertToFormat(QImage.Format.Format_ARGB32_Premultiplied)
    painter = QPainter(image)
    painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceIn)
    painter.fillRect(image.rect(), QColor(color))
    painter.end()
    return QPixmap.fromImage(image)


class BrandMark(QWidget):
    """36px 圆角方形**字体印记**：米色面 + 深蓝「鱼」（侧轨上的视觉锚点）。

    刻意不是图片：位图品牌素材要跟打包、主题、DPR 三件事一起维护，而这个印记只要
    系统里有一个中文字体就成立。面/字的颜色可反（`face/ink` 互换即可）。
    """

    def __init__(
        self,
        size: int = 36,
        parent: QWidget | None = None,
        *,
        face: str = theme.RAIL_TEXT,
        ink: str = theme.RAIL_BG,
        glyph: str = "鱼",
    ) -> None:
        super().__init__(parent)
        self.setObjectName("assistant-brand-mark")
        self.setFixedSize(int(size), int(size))
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self._glyph = str(glyph)
        self._face = QColor(face)
        self._ink = QColor(ink)
        self._radius = max(6.0, size * 0.28)
        self._font = theme.serif_font(max(11, round(size * 0.58)), QFont.Weight.Medium)

    def glyph(self) -> str:
        return self._glyph

    def sizeHint(self) -> QSize:  # noqa: N802 - Qt API
        return QSize(self.width(), self.height())

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt API
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(self._face)
        painter.drawRoundedRect(
            QRectF(0.5, 0.5, self.width() - 1.0, self.height() - 1.0),
            self._radius, self._radius)
        painter.setPen(self._ink)
        painter.setFont(self._font)
        painter.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, self._glyph)
        painter.end()


class Chevron(QWidget):
    """细线右箭头（意图行的「进这一条」暗示，不是 emoji）。"""

    def __init__(
        self,
        size: int = 16,
        parent: QWidget | None = None,
        *,
        color: str = theme.INK_FAINT,
        weight: float = 1.2,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("assistant-chevron")
        self.setFixedSize(int(size), int(size))
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self._color = QColor(color)
        self._weight = float(weight)

    def set_color(self, color: str) -> None:
        self._color = QColor(color)
        self.update()

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt API
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        pen = QPen(self._color, self._weight)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        painter.setPen(pen)
        width, height = float(self.width()), float(self.height())
        mid = height / 2.0
        left = width * 0.22
        right = width * 0.76
        painter.drawLine(QPointF(left, mid), QPointF(right, mid))
        painter.drawLine(QPointF(right - width * 0.26, mid - height * 0.24),
                         QPointF(right, mid))
        painter.drawLine(QPointF(right - width * 0.26, mid + height * 0.24),
                         QPointF(right, mid))
        painter.end()


class StatusDot(QWidget):
    """状态小圆点（8px）：就绪 / 处理中 / 失败 / 停下。

    **不单靠颜色**：失败与停下另有步骤行、终态标记与状态行文字三重说明，圆点只是
    一眼可扫的索引。
    """

    SIZE = 8

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("assistant-status-dot")
        self.setFixedSize(self.SIZE, self.SIZE)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setProperty("kind", "idle")
        self._kind = "idle"
        self._color = QColor(theme.INK_FAINT)

    def kind(self) -> str:
        return self._kind

    def set_kind(self, kind: str, *, accent: str = theme.DEFAULT_ACCENT) -> None:
        """``idle`` / ``busy`` / ``failed`` / ``stopped``（busy 取当前主题强调色）。"""
        value = str(kind or "idle")
        self._kind = value
        palette = {
            "idle": QColor(theme.INK_FAINT),
            "busy": QColor(accent),
            "failed": QColor(theme.FAIL),
            "stopped": QColor(theme.STOP),
        }
        self._color = palette.get(value, QColor(theme.INK_FAINT))
        self.setProperty("kind", value)
        self.update()

    def set_color(self, color: str) -> None:
        self._color = QColor(color)
        self.update()

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt API
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(self._color)
        painter.drawEllipse(QRectF(0.0, 0.0, float(self.SIZE), float(self.SIZE)))
        painter.end()


class RailItemDelegate(QStyledItemDelegate):
    """深色侧轨里的会话条目：选中 = 浅色高亮条 + 左侧 2px 竖条，不是一块方块。

    QSS 的 `::item` 只能改背景与文字色，画不出「左轨高亮条 + 圆角 + 悬停渐变」，
    所以这一格交给委托自绘——列表本身仍是普通 `QListWidget`（选中语义、键盘导航、
    `currentRowChanged` 全部照旧）。
    """

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._text = QColor(theme.RAIL_MUTED)
        self._text_on = QColor(theme.RAIL_TEXT)
        self._selected_bg = _rgba(theme.RAIL_TEXT, 28)
        self._hover_bg = _rgba(theme.RAIL_TEXT, 16)
        self._bar = QColor(theme.RAIL_TEXT)

    def sizeHint(self, option, index) -> QSize:  # noqa: N802 - Qt API
        return QSize(option.rect.width(), RAIL_ROW_HEIGHT)

    def paint(self, painter: QPainter, option, index) -> None:  # noqa: N802 - Qt API
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        rect = QRectF(option.rect).adjusted(0.0, 2.0, 0.0, -2.0)
        selected = bool(option.state & QStyle.StateFlag.State_Selected)
        hovered = bool(option.state & QStyle.StateFlag.State_MouseOver)
        if selected or hovered:
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(self._selected_bg if selected else self._hover_bg)
            painter.drawRoundedRect(rect, 8.0, 8.0)
        if selected:
            bar = QRectF(rect.left() + 3.0, rect.center().y() - 7.0, 2.0, 14.0)
            painter.setBrush(self._bar)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.drawRoundedRect(bar, 1.0, 1.0)
        painter.setPen(self._text_on if (selected or hovered) else self._text)
        font = option.font
        font.setPixelSize(12)
        painter.setFont(font)
        metrics = QFontMetrics(font)
        inset = 16.0 if not selected else 18.0
        width = max(0, int(rect.width() - inset - 8.0))
        text = metrics.elidedText(str(index.data(Qt.ItemDataRole.DisplayRole) or ""),
                                  Qt.TextElideMode.ElideRight, width)
        painter.drawText(
            QRectF(rect.left() + inset, rect.top(), max(0.0, width), rect.height()),
            int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter), text)
        painter.restore()


class DecorationField(QWidget):
    """空态右侧的低对比装饰：抽象弧线 + 一枚极淡的字印。

    没有鲸蛙图，也不抢左侧导语的戏：线是纸上的发丝线，印是同一个「鱼」字的
    水印级透明。
    """

    def __init__(
        self, size: int = 220, parent: QWidget | None = None, *, accent: str | None = None
    ) -> None:
        super().__init__(parent)
        self.setObjectName("assistant-empty-decoration")
        self.setFixedSize(int(size), int(size))
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self._accent = theme.accent_soft(accent or theme.DEFAULT_ACCENT)

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt API
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
        width, height = float(self.width()), float(self.height())
        # 圆心落在右下角附近：弧线像纸面角落荡开的同心水纹，不压左侧导语。
        center = QPointF(width * 0.88, height * 0.88)
        for index, ratio in enumerate((0.86, 0.64, 0.44)):
            radius = width * ratio
            pen = QPen(_rgba(theme.HAIRLINE, 210 - index * 45), 1.0)
            painter.setPen(pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawArc(
                QRectF(center.x() - radius, center.y() - radius, radius * 2, radius * 2),
                90 * 16, 90 * 16)
        # 一条 accent 弧：整块装饰里唯一有颜色的那一笔
        pen = QPen(QColor(self._accent), 2.0)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        painter.setPen(pen)
        radius = width * 0.75
        painter.drawArc(
            QRectF(center.x() - radius, center.y() - radius, radius * 2, radius * 2),
            34 * 16, 82 * 16)

        # 圆心处一枚极淡的字印：同一个印记的余韵，不构成第二个视觉主角
        seal_size = width * 0.30
        seal = QRectF(center.x() - seal_size / 2.0, center.y() - seal_size / 2.0,
                      seal_size, seal_size)
        painter.setPen(_rgba(theme.INK, 44))
        font = theme.serif_font(max(10, round(seal_size * 0.62)), QFont.Weight.Medium)
        painter.setFont(font)
        painter.drawText(seal, Qt.AlignmentFlag.AlignCenter, "鱼")
        painter.end()
