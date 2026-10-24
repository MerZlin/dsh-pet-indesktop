# -*- coding: utf-8 -*-
"""助手面板的自绘零件（蓝白工作台，第三版）。

这里只放 **QSS 说不清** 的东西：桌宠缩略图、意图卡箭头、状态点、侧栏条目委托、
右下角的 resize 提示。两条纪律：

1. **品牌是桌宠本人**：左上角、消息里的助手头像、空态大图，三处都是同一张**当前桌宠
   缩略图**（圆/超椭圆裁切）。取图顺序是 `pet_window.icon_pixmap()` →
   当前角色 idle 首帧（`animation_thumbnail.decode_representative_frame`）→ 一枚简洁
   占位圆。**不画字印、不放鲸蛙图片**。
2. **图标走共享矢量 provider**：`pet/context_menus/icons.py` 的语义单色线稿是既有图标
   语言（`add/send/stop/settings/todo/minimize/exit/search/file/todo`），本模块只把它们
   按面板的蓝灰重新覆色（`tinted_icon`），不新画一套图标。
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from pathlib import Path

from PySide6.QtCore import QPointF, QRectF, QSize, Qt
from PySide6.QtGui import (
    QColor,
    QFontMetrics,
    QIcon,
    QImage,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
)
from PySide6.QtWidgets import QStyle, QStyledItemDelegate, QWidget

from ..context_menus.icons import vector_widget_icon
from . import theme

log = logging.getLogger(__name__)

#: 侧栏会话条目的行高。
RAIL_ROW_HEIGHT = 34

#: 会话条目右侧相对时间的数据角色（`QListWidgetItem.setData`）。
TIME_ROLE = Qt.ItemDataRole.UserRole + 1

#: 缩略图缓存：键是 (角色 id, 目标边长)。解码一次就够，面板里三处头像共用。
_THUMB_CACHE: dict[tuple[str, int], QPixmap] = {}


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


def character_of(config) -> str:
    """当前角色 id（取不到就用目录默认角色）。"""
    try:
        from .. import catalog

        default = catalog.DEFAULT_CHARACTER
    except Exception:  # noqa: BLE001 - 裁剪包里没有 catalog 时退回空串
        default = ""
    try:
        value = str(config.get("character", "") or "").strip() if config is not None else ""
    except Exception:  # noqa: BLE001 - 配置读取失败只影响头像
        value = ""
    return value or default


def _cropped(pixmap: QPixmap) -> QPixmap:
    """裁掉帧四周的透明留白（角色在原画布里往往只占中间一小块）。

    与 `PetWindow._crop_icon_pixmap` 同一个思路：按 alpha 掩码取包围盒。不裁的话
    88px 的头像里只有一只很小的桌宠，看起来像"加载失败"。
    """
    if pixmap is None or pixmap.isNull():
        return QPixmap()
    try:
        from PySide6.QtGui import QBitmap, QRegion

        image = pixmap.toImage()
        bounds = QRegion(QBitmap.fromImage(image.createAlphaMask())).boundingRect()
        if bounds.isValid() and not bounds.isEmpty():
            return QPixmap.fromImage(image.copy(bounds))
    except Exception:  # noqa: BLE001 - 裁切失败就用原图，不许因此没有头像
        log.debug("桌宠缩略图裁切失败（用原图）", exc_info=True)
    return pixmap


def _idle_frame_pixmap(character_id: str, size: int) -> QPixmap:
    """当前角色 idle 首帧（磁盘/内存都有缓存，128px 缩略图级）。"""
    key = (f"idle:{character_id}", int(size))
    cached = _THUMB_CACHE.get(key)
    if cached is not None:
        return cached
    pixmap = QPixmap()
    try:
        from .. import catalog
        from ..animation_thumbnail import decode_representative_frame

        root = Path(catalog.resolve_character_video_dir(character_id))
        idle_dir = root / "idle"
        candidates = sorted(idle_dir.glob("*.webm")) if idle_dir.is_dir() else []
        if not candidates:
            candidates = sorted(root.glob("**/*.webm"))
        if candidates:
            image = decode_representative_frame(candidates[0])
            if image is not None and not image.isNull():
                pixmap = _cropped(QPixmap.fromImage(image))
    except Exception:  # noqa: BLE001 - 取不到就退回占位圆，不许变成故障点
        log.debug("助手取桌宠 idle 首帧失败（用占位圆）", exc_info=True)
    _THUMB_CACHE[key] = pixmap
    return pixmap


def pet_thumbnail(
    size: int,
    *,
    pet_window=None,
    config=None,
    character_id: str = "",
    allow_idle_fallback: bool | None = None,
) -> QPixmap:
    """当前桌宠缩略图。取不到返回**空** QPixmap（调用方画占位圆）。

    顺序：
    1. 宿主给的图标（`pet_window.icon_pixmap`，托盘/菜单用的同一张，已裁透明留白）；
    2. 当前角色 idle 首帧（解码一次，128px 级，命中缓存）；
    3. 空 → 占位圆。

    第 2 步默认只在**确实有桌宠宿主**时尝试（`allow_idle_fallback` 缺省 = 有宿主且有
    配置）：没有桌宠的上下文（单元测试、设置进程）不该为了一个头像去解 webm。
    """
    getter = getattr(pet_window, "icon_pixmap", None)
    if callable(getter):
        try:
            pixmap = getter(max(int(size) * 2, 64))
        except Exception:  # noqa: BLE001 - 宿主取图失败继续走回退
            log.debug("助手取桌宠图标失败（走 idle 首帧）", exc_info=True)
            pixmap = None
        if pixmap is not None and not pixmap.isNull():
            return pixmap
    if allow_idle_fallback is None:
        allow_idle_fallback = pet_window is not None and config is not None
    if allow_idle_fallback:
        return _idle_frame_pixmap(character_id or character_of(config), int(size))
    return QPixmap()


def tinted_icon(
    host: QWidget,
    name: str,
    color: str,
    size: int = 16,
    *,
    disabled_color: str | None = None,
) -> QIcon:
    """取共享矢量线稿，按面板的墨色覆色成 QIcon（形状与抗锯齿边缘原样保留）。"""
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


class PetAvatar(QWidget):
    """桌宠缩略图头像（圆/超椭圆裁切，可选淡蓝光环）。

    三处复用同一个类：侧栏品牌（36）、消息里（28）、空态大图（88）。**取不到缩略图时
    画一枚简洁占位圆**（浅主蓝底 + 一圈淡主色描边），不是字、不是图、不是故障点。
    """

    def __init__(
        self,
        size: int = 36,
        parent: QWidget | None = None,
        *,
        pet_window=None,
        config=None,
        character_id: str = "",
        halo: bool = False,
        source: QPixmap | None = None,
        allow_idle_fallback: bool | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("assistant-pet-avatar")
        self._size = int(size)
        self.setFixedSize(self._size, self._size)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self._halo = bool(halo)
        self._circle = QPainterPath()
        self._circle.addEllipse(QRectF(0.0, 0.0, float(self._size), float(self._size)))
        if source is None:
            pixmap = pet_thumbnail(
                self._size, pet_window=pet_window, config=config,
                character_id=character_id, allow_idle_fallback=allow_idle_fallback)
        else:
            pixmap = source
        self._pixmap = self._scaled(pixmap)

    def _scaled(self, source: QPixmap) -> QPixmap:
        if source is None or source.isNull():
            return QPixmap()
        side = self._size * 2
        scaled = source.scaled(
            side, side,
            Qt.AspectRatioMode.KeepAspectRatioByExpanding,
            Qt.TransformationMode.SmoothTransformation)
        canvas = QPixmap(side, side)
        canvas.fill(Qt.GlobalColor.transparent)
        painter = QPainter(canvas)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
        circle = QPainterPath()
        circle.addEllipse(QRectF(0.0, 0.0, float(side), float(side)))
        painter.setClipPath(circle)
        painter.drawPixmap(
            int((side - scaled.width()) / 2), int((side - scaled.height()) / 2), scaled)
        painter.end()
        canvas.setDevicePixelRatio(2.0)
        return canvas

    # ---- 自审/测试读的口子 ----------------------------------------------
    def has_pixmap(self) -> bool:
        return not self._pixmap.isNull()

    def pixmap(self) -> QPixmap:
        return QPixmap(self._pixmap)

    def sizeHint(self) -> QSize:  # noqa: N802 - Qt API
        return QSize(self._size, self._size)

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt API
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        rect = QRectF(0.0, 0.0, float(self._size), float(self._size))
        if self._halo:
            ring = QColor(theme.PRIMARY)
            ring.setAlpha(40)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(ring)
            painter.drawEllipse(rect.adjusted(-5.0, -5.0, 5.0, 5.0))
        if self._pixmap.isNull():
            painter.setPen(QPen(_rgba(theme.PRIMARY, 70), 1.0))
            painter.setBrush(QColor(theme.PRIMARY_SOFT))
            painter.drawEllipse(rect.adjusted(0.5, 0.5, -0.5, -0.5))
        else:
            painter.setClipPath(self._circle)
            painter.drawPixmap(0, 0, self._pixmap)
            painter.setClipping(False)
            painter.setPen(QPen(QColor(theme.CARD_BORDER), 1.0))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawEllipse(rect.adjusted(0.5, 0.5, -0.5, -0.5))
        painter.end()


class Chevron(QWidget):
    """细线右箭头（意图卡右上角的"进这一条"暗示，不是 emoji）。"""

    def __init__(
        self,
        size: int = 16,
        parent: QWidget | None = None,
        *,
        color: str = theme.INK_MUTED,
        weight: float = 1.4,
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
    """状态小圆点（7px）：就绪 / 处理中 / 失败 / 停下。

    颜色只借"两种蓝 + 一种红"：进行中 = 主蓝、失败 = 红、就绪/停下 = 灰；停下的区别
    由文字（`已停下`）说清，不单靠颜色。
    """

    SIZE = 7

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("assistant-status-dot")
        self.setFixedSize(self.SIZE, self.SIZE)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setProperty("kind", "idle")
        self._kind = "idle"
        self._color = QColor(theme.INK_MUTED)

    def kind(self) -> str:
        return self._kind

    def set_kind(self, kind: str, *, accent: str = theme.PRIMARY) -> None:
        value = str(kind or "idle")
        self._kind = value
        self._color = {
            "idle": QColor(theme.INK_MUTED),
            "busy": QColor(accent),
            "failed": QColor(theme.FAIL),
            "stopped": QColor(theme.INK_MUTED),
        }.get(value, QColor(theme.INK_MUTED))
        self.setProperty("kind", value)
        self.update()

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt API
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(self._color)
        painter.drawEllipse(QRectF(0.0, 0.0, float(self.SIZE), float(self.SIZE)))
        painter.end()


class RailItemDelegate(QStyledItemDelegate):
    """侧栏会话条目：选中 = 浅主蓝底 + 主蓝字，右侧一枚相对时间。

    浅色侧栏里 QSS 的 `::item` 仍画不出"圆角 + 右侧小字时间"，所以这一格交给委托自绘；
    列表本身还是普通 `QListWidget`（选中语义、键盘导航、`currentRowChanged` 照旧）。
    """

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._text = QColor(theme.INK_MUTED)
        self._text_on = QColor(theme.PRIMARY_DEEP)
        self._time = QColor(theme.INK_MUTED)
        self._selected_bg = QColor(theme.PRIMARY_SOFT)
        self._hover_bg = _rgba(theme.PRIMARY, 18)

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
            painter.drawRoundedRect(rect, 9.0, 9.0)

        stamp = str(index.data(TIME_ROLE) or "")
        time_width = 0.0
        if stamp:
            time_font = option.font
            time_font.setPixelSize(theme.AUX_PX)
            metrics = QFontMetrics(time_font)
            time_width = float(metrics.horizontalAdvance(stamp)) + 2.0
            painter.setPen(self._time)
            painter.setFont(time_font)
            painter.drawText(
                QRectF(rect.right() - time_width - 10.0, rect.top(),
                       time_width, rect.height()),
                int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter), stamp)

        painter.setPen(self._text_on if selected else self._text)
        font = option.font
        font.setPixelSize(theme.AUX_PX)
        painter.setFont(font)
        metrics = QFontMetrics(font)
        inset = 12.0
        width = max(0, int(rect.width() - inset - 10.0 - time_width - 6.0))
        text = metrics.elidedText(str(index.data(Qt.ItemDataRole.DisplayRole) or ""),
                                  Qt.TextElideMode.ElideRight, width)
        painter.drawText(
            QRectF(rect.left() + inset, rect.top(), max(0.0, width), rect.height()),
            int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter), text)
        painter.restore()


class ResizeGrip(QWidget):
    """右下角的**自绘** resize 提示：三道浅蓝斜线，按住可以把窗口拖大拖小。

    换掉原生 `QSizeGrip` 的 `.:`（无边框窗里那个原生角既显眼又不属于这套线条语言）。
    行为与原生的等价（按住拖动改变窗口大小，遵守最小尺寸）。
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
        pen = QPen(_rgba(theme.INK_MUTED, 150), 1.0)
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
