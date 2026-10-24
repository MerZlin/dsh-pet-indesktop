# -*- coding: utf-8 -*-
"""助手面板的自绘零件（Deep-Sea Workbench，第二版）。

这里只放**QSS 说不清**的那几件东西——品牌方印、意图行箭头、状态点、侧轨条目委托、
右下角的 resize 提示。共同的两条纪律：

1. **不引入位图品牌素材**：品牌是**字体方印**（米色面 + 深蓝「鱼」字 + 内缩细框），
   用的是系统可用的中文衬线族（与 H1 同族）；没有任何鲸蛙/鲸鱼图片。
2. **图标走共享矢量 provider**：`pet/context_menus/icons.py` 的语义单色线稿是既有图标
   语言（`add/send/stop/settings/todo/minimize/exit`），本模块只把它们按面板墨色
   重新覆色（`tinted_icon`），不新画一套图标。
"""

from __future__ import annotations

from datetime import datetime, timezone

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

#: 会话条目右侧相对时间的数据角色（`QListWidgetItem.setData`）。
TIME_ROLE = Qt.ItemDataRole.UserRole + 1


def _rgba(value: str, alpha: int) -> QColor:
    color = QColor(value)
    color.setAlpha(max(0, min(255, int(alpha))))
    return color


def format_relative_time(value, *, now: datetime | None = None) -> str:
    """把 ISO 时间串/时间对象说成「刚刚 / 12 分钟前 / 昨天 / 10-22」。"""
    stamp: datetime | None
    if isinstance(value, datetime):
        stamp = value
    else:
        text = str(value or "").strip()
        if not text:
            return ""
        try:
            stamp = datetime.fromisoformat(text)
        except ValueError:
            return ""
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    reference = now or datetime.now().astimezone()
    if reference.tzinfo is None:
        reference = reference.astimezone()
    try:
        local = stamp.astimezone(reference.tzinfo)
    except (ValueError, OSError):
        local = stamp
    seconds = (reference - local).total_seconds()
    if seconds < 60:
        return "刚刚"
    if seconds < 3600:
        return f"{int(seconds // 60)} 分钟前"
    if seconds < 86400 and local.date() == reference.date():
        return f"{int(seconds // 3600)} 小时前"
    if (reference.date() - local.date()).days == 1:
        return "昨天"
    return local.strftime("%m-%d")


def tinted_icon(
    host: QWidget,
    name: str,
    color: str,
    size: int = 16,
    *,
    disabled_color: str | None = None,
) -> QIcon:
    """取共享矢量线稿，按本面板的墨色覆色成 QIcon（形状与抗锯齿边缘原样保留）。"""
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
    """36px **方印**：米色面 + 内缩 1px 细框 + 深蓝「鱼」（与 H1 同一支衬线）。

    刻意不是图片：位图品牌素材要跟打包、主题、DPR 三件事一起维护，而方印只要系统里
    有一个中文字体就成立。圆角 4px、内框内缩 3px——印章的"刻"感，不是 App 图标。
    """

    def __init__(
        self,
        size: int = 36,
        parent: QWidget | None = None,
        *,
        face: str = theme.RAIL_TEXT,
        ink: str = theme.PRIMARY,
        glyph: str = "鱼",
    ) -> None:
        super().__init__(parent)
        self.setObjectName("assistant-brand-mark")
        self.setFixedSize(int(size), int(size))
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self._glyph = str(glyph)
        self._face = QColor(face)
        self._ink = QColor(ink)
        self._radius = min(4.0, max(2.5, size * 0.11))
        self._inset = max(2.0, size * 0.083)
        self._font = theme.serif_font(max(11, round(size * 0.55)), QFont.Weight.Medium)

    def glyph(self) -> str:
        return self._glyph

    def sizeHint(self) -> QSize:  # noqa: N802 - Qt API
        return QSize(self.width(), self.height())

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt API
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
        outer = QRectF(0.5, 0.5, self.width() - 1.0, self.height() - 1.0)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(self._face)
        painter.drawRoundedRect(outer, self._radius, self._radius)

        inner = outer.adjusted(self._inset, self._inset, -self._inset, -self._inset)
        frame = QColor(self._ink)
        frame.setAlpha(170)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(QPen(frame, 1.0))
        painter.drawRoundedRect(inner, 1.5, 1.5)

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

    颜色只用三种语义色的其中两支（深蓝 = 进行中、砖红 = 失败）；停下与就绪走墨色，
    两者的区别由文字说清（`未完成 / 已停下` 小字），**不单靠颜色**。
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

    def set_kind(self, kind: str, *, accent: str = theme.PRIMARY) -> None:
        """``idle`` / ``busy`` / ``failed`` / ``stopped``。"""
        value = str(kind or "idle")
        self._kind = value
        palette = {
            "idle": QColor(theme.INK_FAINT),
            "busy": QColor(accent),
            "failed": QColor(theme.FAIL),
            "stopped": QColor(theme.INK_MUTED),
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
    """深色侧轨里的会话条目：选中 = 浅色高亮条 + 左侧 2px 竖条，右侧一枚相对时间。

    QSS 的 `::item` 画不出「左轨高亮条 + 右侧小字时间」，所以这一格交给委托自绘——
    列表本身仍是普通 `QListWidget`（选中语义、键盘导航、`currentRowChanged` 照旧）。
    """

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._text = QColor(theme.RAIL_MUTED)
        self._text_on = QColor(theme.RAIL_TEXT)
        self._time = QColor(theme.RAIL_MUTED)
        self._time.setAlpha(190)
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

        stamp = str(index.data(TIME_ROLE) or "")
        time_width = 0.0
        if stamp:
            time_font = option.font
            time_font.setPixelSize(11)
            time_metrics = QFontMetrics(time_font)
            time_width = float(time_metrics.horizontalAdvance(stamp)) + 2.0
            painter.setPen(self._time)
            painter.setFont(time_font)
            painter.drawText(
                QRectF(rect.right() - time_width - 8.0, rect.top(), time_width, rect.height()),
                int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter), stamp)

        painter.setPen(self._text_on if (selected or hovered) else self._text)
        font = option.font
        font.setPixelSize(12)
        painter.setFont(font)
        metrics = QFontMetrics(font)
        inset = 18.0 if selected else 16.0
        width = max(0, int(rect.width() - inset - 8.0 - time_width - 6.0))
        text = metrics.elidedText(str(index.data(Qt.ItemDataRole.DisplayRole) or ""),
                                  Qt.TextElideMode.ElideRight, width)
        painter.drawText(
            QRectF(rect.left() + inset, rect.top(), max(0.0, width), rect.height()),
            int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter), text)
        painter.restore()


class ResizeGrip(QWidget):
    """右下角的**自绘** resize 提示：三道浅斜线，按住可以把窗口拖大拖小。

    换掉原生 `QSizeGrip` 的 `.:`（复审 P0-8）：无边框窗里那个原生角既显眼又不属于
    这套线条语言。行为与原生的等价（按住拖动改变窗口大小，遵守最小尺寸）。
    """

    SIZE = 16

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("assistant-resize-grip")
        self.setFixedSize(self.SIZE, self.SIZE)
        self.setCursor(Qt.CursorShape.SizeFDiagCursor)
        self.setToolTip("拖动调整窗口大小")
        self._origin = None
        self._size = None

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt API
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        pen = QPen(_rgba(theme.INK_FAINT, 190), 1.0)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        painter.setPen(pen)
        span = float(self.SIZE)
        for index in (1, 2, 3):
            offset = span * index / 3.4
            painter.drawLine(QPointF(span - offset, span - 1.0),
                             QPointF(span - 1.0, span - offset))
        painter.end()

    def mousePressEvent(self, event) -> None:  # noqa: N802 - Qt API
        if event.button() == Qt.MouseButton.LeftButton:
            self._origin = event.globalPosition().toPoint()
            self._size = self.window().size()
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:  # noqa: N802 - Qt API
        if self._origin is None or self._size is None:
            super().mouseMoveEvent(event)
            return
        delta = event.globalPosition().toPoint() - self._origin
        window = self.window()
        minimum = window.minimumSize()
        window.resize(
            max(minimum.width(), self._size.width() + delta.x()),
            max(minimum.height(), self._size.height() + delta.y()))
        event.accept()

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802 - Qt API
        self._origin = None
        self._size = None
        super().mouseReleaseEvent(event)
