"""旅行肥鱼五页手账浮窗（小屋 / 出发 / 杂货 / 明信片 / 图鉴），适配明暗主题与 440px 窄窗。"""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from PySide6.QtCore import QPointF, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import (
    QColor,
    QFont,
    QFontMetrics,
    QIcon,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
)
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSpinBox,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

try:
    from petcore.ui.settings.style import is_dark
except ImportError:

    def is_dark() -> bool:
        app = QApplication.instance()
        if app is None:
            return False
        return app.palette().window().color().lightness() < 128

from . import catalog as catalog_mod
from . import engine
from . import home_engine
from .room_canvas import TravelRoomCanvas

_LIGHT_PALETTE = {
    "bg": "#faf8f3",
    "surface": "#ffffff",
    "surface_soft": "#f4efe6",
    "border": "#e5ddd0",
    "border_strong": "#d4c8b6",
    "text": "#25231f",
    "muted": "#6e675e",
    "accent": "#2d7c62",
    "accent_hover": "#23644f",
    "accent_soft": "#e5f3ee",
    "accent_text": "#ffffff",
    "stamp": "#c4684b",
    "stamp_soft": "#faece6",
    "pill_bg": "#f1ece2",
    "pill_hover": "#e7dfd1",
    "danger": "#b94a48",
    "danger_soft": "#fbeaea",
}

_DARK_PALETTE = {
    "bg": "#1e2024",
    "surface": "#272a31",
    "surface_soft": "#2f333d",
    "border": "#3b404c",
    "border_strong": "#4c5363",
    "text": "#eceef2",
    "muted": "#a1a7b5",
    "accent": "#3ea483",
    "accent_hover": "#348d70",
    "accent_soft": "#223b33",
    "accent_text": "#0f1916",
    "stamp": "#e28f72",
    "stamp_soft": "#3a2a25",
    "pill_bg": "#313540",
    "pill_hover": "#3b404d",
    "danger": "#e27270",
    "danger_soft": "#3b2626",
}


def _dialog_qss(dark: bool) -> str:
    p = _DARK_PALETTE if dark else _LIGHT_PALETTE
    return f"""
QDialog#travelJournalDialog {{
    background: {p["bg"]};
    color: {p["text"]};
    font-size: 13px;
}}
QScrollArea, QScrollArea > QWidget > QWidget {{
    background: transparent;
    border: none;
}}
QScrollBar:vertical {{
    background: transparent;
    width: 7px;
    margin: 2px 1px 2px 1px;
}}
QScrollBar::handle:vertical {{
    background: {p["border_strong"]};
    border-radius: 3px;
    min-height: 28px;
}}
QScrollBar::handle:vertical:hover {{
    background: {p["muted"]};
}}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical,
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {{
    background: transparent;
    height: 0px;
}}
QFrame#journalCard {{
    background: {p["surface"]};
    border: 1px solid {p["border"]};
    border-radius: 14px;
}}
QFrame#journalSubCard {{
    background: {p["surface_soft"]};
    border: 1px solid {p["border"]};
    border-radius: 11px;
}}
QFrame#destTile {{
    background: {p["surface"]};
    border: 1px solid {p["border"]};
    border-radius: 11px;
}}
QFrame#destTile[selected="true"] {{
    background: {p["accent_soft"]};
    border: 2px solid {p["accent"]};
}}
QFrame#tabBarFrame {{
    background: {p["surface_soft"]};
    border: 1px solid {p["border"]};
    border-radius: 12px;
}}
QPushButton#tabButton {{
    background: transparent;
    border: none;
    border-radius: 9px;
    padding: 7px 10px;
    color: {p["muted"]};
    font-weight: 600;
    font-size: 13px;
}}
QPushButton#tabButton:hover {{
    color: {p["text"]};
}}
QPushButton#tabButton:checked {{
    background: {p["surface"]};
    color: {p["accent"]};
    border: 1px solid {p["border"]};
}}
QPushButton#pillButton {{
    background: {p["pill_bg"]};
    border: 1px solid {p["border"]};
    border-radius: 9px;
    padding: 6px 10px;
    color: {p["text"]};
    font-size: 12px;
    font-weight: 500;
}}
QPushButton#pillButton:hover {{
    background: {p["pill_hover"]};
}}
QPushButton#pillButton:checked {{
    background: {p["accent"]};
    border: 1px solid {p["accent"]};
    color: {p["accent_text"]};
    font-weight: 600;
}}
QPushButton#pillButton:disabled {{
    background: {p["surface_soft"]};
    border: 1px dashed {p["border"]};
    color: {p["muted"]};
}}
QPushButton#primaryBtn {{
    background: {p["accent"]};
    border: 1px solid {p["accent"]};
    border-radius: 10px;
    padding: 9px 16px;
    color: {p["accent_text"]};
    font-size: 13px;
    font-weight: 600;
}}
QPushButton#primaryBtn:hover {{
    background: {p["accent_hover"]};
}}
QPushButton#primaryBtn:disabled {{
    background: {p["pill_bg"]};
    border: 1px solid {p["border"]};
    color: {p["muted"]};
}}
QPushButton#secondaryBtn {{
    background: {p["surface"]};
    border: 1px solid {p["border_strong"]};
    border-radius: 9px;
    padding: 6px 12px;
    color: {p["text"]};
    font-size: 12px;
    font-weight: 500;
}}
QPushButton#secondaryBtn:hover {{
    background: {p["pill_hover"]};
}}
QPushButton#ghostBtn {{
    background: transparent;
    border: 1px solid transparent;
    border-radius: 7px;
    padding: 4px 8px;
    color: {p["accent"]};
    font-size: 12px;
    font-weight: 600;
}}
QPushButton#ghostBtn:hover {{
    background: {p["accent_soft"]};
}}
QPushButton#dangerGhostBtn {{
    background: transparent;
    border: 1px solid transparent;
    border-radius: 7px;
    padding: 4px 8px;
    color: {p["danger"]};
    font-size: 12px;
    font-weight: 600;
}}
QPushButton#dangerGhostBtn:hover {{
    background: {p["danger_soft"]};
}}
QLabel#journalTitle {{
    font-size: 18px;
    font-weight: 700;
    color: {p["text"]};
}}
QLabel#sectionHeading {{
    font-size: 13px;
    font-weight: 700;
    color: {p["text"]};
}}
QLabel#mutedText {{
    font-size: 12px;
    color: {p["muted"]};
}}
QLabel#statusPill {{
    background: {p["accent_soft"]};
    color: {p["accent"]};
    border: 1px solid {p["border"]};
    border-radius: 10px;
    padding: 3px 9px;
    font-size: 12px;
    font-weight: 600;
}}
QLabel#stampTag {{
    background: {p["stamp_soft"]};
    color: {p["stamp"]};
    border-radius: 7px;
    padding: 2px 7px;
    font-size: 11px;
    font-weight: 600;
}}
QLabel#accentTag {{
    background: {p["accent_soft"]};
    color: {p["accent"]};
    border-radius: 7px;
    padding: 2px 7px;
    font-size: 11px;
    font-weight: 600;
}}
QLabel#countdownLabel {{
    font-size: 32px;
    font-weight: 700;
    color: {p["accent"]};
}}
QLabel#letterBody {{
    font-size: 13px;
    line-height: 1.5;
    color: {p["text"]};
}}
QLabel#souvenirStrip {{
    background: {p["surface_soft"]};
    border: 1px solid {p["border"]};
    border-radius: 8px;
    padding: 6px 10px;
    font-size: 12px;
    color: {p["text"]};
}}
QProgressBar#travelProgress {{
    background: {p["pill_bg"]};
    border: none;
    border-radius: 4px;
    min-height: 7px;
    max-height: 7px;
}}
QProgressBar#travelProgress::chunk {{
    background: {p["accent"]};
    border-radius: 4px;
}}
QComboBox, QSpinBox {{
    background: {p["surface"]};
    border: 1px solid {p["border_strong"]};
    border-radius: 8px;
    padding: 4px 8px;
    color: {p["text"]};
    min-height: 24px;
}}
QCheckBox {{
    color: {p["text"]};
    spacing: 6px;
    font-size: 12px;
}}
QPushButton:focus, QComboBox:focus, QSpinBox:focus, QCheckBox:focus {{
    outline: none;
    border: 1px solid #0a84ff;
}}
"""


def _scaled_cropped_pixmap(path: Path | None, width: int, height: int) -> QPixmap | None:
    if path is None or not path.is_file() or width <= 0 or height <= 0:
        return None
    source = QPixmap(str(path))
    if source.isNull():
        return None
    scaled = source.scaled(
        width,
        height,
        Qt.AspectRatioMode.KeepAspectRatioByExpanding,
        Qt.TransformationMode.SmoothTransformation,
    )
    x = max(0, (scaled.width() - width) // 2)
    y = max(0, (scaled.height() - height) // 2)
    return scaled.copy(x, y, min(width, scaled.width()), min(height, scaled.height()))


class _JournalBadgeIcon(QWidget):
    """矢量自绘明信片小徽章（不依赖 core.ui.icons）。"""

    def __init__(self, dark: bool, parent=None) -> None:
        super().__init__(parent)
        self._dark = dark
        self.setFixedSize(28, 28)

    def paintEvent(self, _event) -> None:
        p = _DARK_PALETTE if self._dark else _LIGHT_PALETTE
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        rect = QRectF(1.5, 1.5, 25.0, 25.0)
        painter.setBrush(QColor(p["accent_soft"]))
        painter.setPen(QPen(QColor(p["accent"]), 1.4))
        painter.drawRoundedRect(rect, 7.0, 7.0)

        # 简约信封 + 小邮票线条
        env = QRectF(6.0, 8.0, 16.0, 12.0)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(QPen(QColor(p["accent"]), 1.6, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
        painter.drawRoundedRect(env, 2.2, 2.2)
        painter.drawLine(QPointF(7.0, 9.2), QPointF(14.0, 14.2))
        painter.drawLine(QPointF(21.0, 9.2), QPointF(14.0, 14.2))

        painter.setBrush(QColor(p["stamp"]))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.drawEllipse(QPointF(20.0, 8.5), 2.5, 2.5)
        painter.end()


class _CoverBanner(QWidget):
    """圆角 16:9 封面卡，支持斜向邮戳水印与随缘神秘态绘制。"""

    def __init__(
        self,
        *,
        dark: bool,
        height: int = 186,
        radius: int = 12,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self._dark = dark
        self._radius = radius
        self._image_path: Path | None = None
        self._stamp_text = ""
        self._mystery = False
        self._mystery_caption = "随缘漫游中 · 归来揭晓目的地"
        self.setMinimumHeight(height)
        self.setMaximumHeight(height)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

    def set_content(
        self,
        image_path: Path | None,
        *,
        stamp_text: str = "",
        mystery: bool = False,
        mystery_caption: str = "",
    ) -> None:
        self._image_path = image_path
        self._stamp_text = stamp_text
        self._mystery = mystery
        if mystery_caption:
            self._mystery_caption = mystery_caption
        self.update()

    def paintEvent(self, _event) -> None:
        p = _DARK_PALETTE if self._dark else _LIGHT_PALETTE
        w, h = self.width(), self.height()
        if w <= 2 or h <= 2:
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)

        rect = QRectF(0.5, 0.5, w - 1.0, h - 1.0)
        clip = QPainterPath()
        clip.addRoundedRect(rect, self._radius, self._radius)
        painter.setClipPath(clip)

        if self._mystery or self._image_path is None or not self._image_path.is_file():
            grad = QLinearGradient(0, 0, w, h)
            if self._dark:
                grad.setColorAt(0.0, QColor("#25363a"))
                grad.setColorAt(0.55, QColor("#2c3445"))
                grad.setColorAt(1.0, QColor("#3c3034"))
            else:
                grad.setColorAt(0.0, QColor("#e3f1ea"))
                grad.setColorAt(0.55, QColor("#f2ecdf"))
                grad.setColorAt(1.0, QColor("#f7e5dc"))
            painter.fillRect(rect, grad)

            # 柔和虚线旅途轨迹 + 指南星饰纹
            pen = QPen(QColor(p["accent"]), 1.6, Qt.PenStyle.DashLine)
            painter.setPen(pen)
            path = QPainterPath(QPointF(w * 0.14, h * 0.68))
            path.cubicTo(
                QPointF(w * 0.35, h * 0.22),
                QPointF(w * 0.65, h * 0.80),
                QPointF(w * 0.86, h * 0.32),
            )
            painter.drawPath(path)

            painter.setPen(QColor(p["text"]))
            font = QFont(self.font())
            font.setPointSize(11)
            font.setBold(True)
            painter.setFont(font)
            painter.drawText(
                QRectF(16, h * 0.36, w - 32, 48),
                Qt.AlignmentFlag.AlignCenter | Qt.TextFlag.TextWordWrap,
                self._mystery_caption,
            )
        else:
            dpr = max(1.0, float(self.devicePixelRatioF()))
            pix = _scaled_cropped_pixmap(
                self._image_path, int(round(w * dpr)), int(round(h * dpr))
            )
            if pix is not None:
                pix.setDevicePixelRatio(dpr)
                painter.drawPixmap(0, 0, pix)
            # 底部极淡柔光过渡，保证轮廓精致
            shade = QLinearGradient(0, h * 0.72, 0, h)
            shade.setColorAt(0.0, QColor(0, 0, 0, 0))
            shade.setColorAt(1.0, QColor(0, 0, 0, 42))
            painter.fillRect(QRectF(0, h * 0.72, w, h * 0.28), shade)

        # 斜向手绘邮戳水印
        if self._stamp_text and not self._mystery:
            painter.save()
            cx = w - 48
            cy = 42
            painter.translate(cx, cy)
            painter.rotate(-12)
            stamp_bg = QColor(p["surface"])
            stamp_bg.setAlpha(205)
            stamp_fg = QColor(p["stamp"])
            painter.setBrush(stamp_bg)
            painter.setPen(QPen(stamp_fg, 1.5))
            painter.drawEllipse(QPointF(0, 0), 30, 30)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(QPen(stamp_fg, 0.9, Qt.PenStyle.DashLine))
            painter.drawEllipse(QPointF(0, 0), 25, 25)
            font = QFont(self.font())
            font.setPointSize(8)
            font.setBold(True)
            painter.setFont(font)
            painter.setPen(stamp_fg)
            painter.drawText(
                QRectF(-24, -14, 48, 28),
                Qt.AlignmentFlag.AlignCenter | Qt.TextFlag.TextWordWrap,
                self._stamp_text[:6],
            )
            painter.restore()

        painter.setClipping(False)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(QPen(QColor(p["border"]), 1.0))
        painter.drawRoundedRect(rect, self._radius, self._radius)
        painter.end()


class _ThumbLabel(QLabel):
    def __init__(self, width: int = 88, height: int = 50, parent=None) -> None:
        super().__init__(parent)
        self._tw = width
        self._th = height
        self.setFixedSize(width, height)
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)

    def set_image(self, path: Path | None) -> None:
        dpr = max(1.0, float(self.devicePixelRatioF()))
        pix = _scaled_cropped_pixmap(
            path, int(round(self._tw * dpr)), int(round(self._th * dpr))
        )
        if pix is None:
            self.clear()
            return
        rounded = QPixmap(pix.size())
        rounded.fill(Qt.GlobalColor.transparent)
        painter = QPainter(rounded)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        clip = QPainterPath()
        clip.addRoundedRect(QRectF(0, 0, pix.width(), pix.height()), 8 * dpr, 8 * dpr)
        painter.setClipPath(clip)
        painter.drawPixmap(0, 0, pix)
        painter.end()
        rounded.setDevicePixelRatio(dpr)
        self.setPixmap(rounded)


class _SpriteThumbLabel(QLabel):
    """保持纵横比绘制透明精灵缩略图（家具/访客图标专用，不裁剪边缘）。"""

    def __init__(self, size: int = 44, parent=None) -> None:
        super().__init__(parent)
        self._size = int(size)
        self.setFixedSize(self._size, self._size)
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)

    def set_sprite(self, path: Path | None, fallback_text: str = "✨") -> None:
        if path is None or not path.is_file():
            self.setPixmap(QPixmap())
            self.setText(fallback_text)
            return
        pm = QPixmap(str(path))
        if pm.isNull():
            self.setPixmap(QPixmap())
            self.setText(fallback_text)
            return
        self.setText("")
        self.setPixmap(
            pm.scaled(
                self._size - 4,
                self._size - 4,
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
        )


def _clear_layout(layout) -> None:
    while layout.count():
        child = layout.takeAt(0)
        widget = child.widget()
        if widget is not None:
            widget.hide()
            widget.setParent(None)
            widget.deleteLater()
        else:
            sub = child.layout()
            if sub is not None:
                _clear_layout(sub)


class _DestTile(QFrame):
    clicked = Signal(str)

    def __init__(
        self,
        dest_id: str,
        name: str,
        subtitle: str,
        image_path: Path | None,
        visited: bool,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.dest_id = dest_id
        self.setObjectName("destTile")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setProperty("selected", False)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(7, 7, 8, 7)
        layout.setSpacing(8)

        thumb = _ThumbLabel(68, 40, self)
        thumb.set_image(image_path)
        layout.addWidget(thumb)

        text_col = QVBoxLayout()
        text_col.setContentsMargins(0, 0, 0, 0)
        text_col.setSpacing(2)
        title = QLabel(f"{name}{' ✓' if visited else ''}", self)
        title.setObjectName("sectionHeading")
        title.setWordWrap(True)
        sub = QLabel(subtitle, self)
        sub.setObjectName("mutedText")
        sub.setWordWrap(True)
        text_col.addWidget(title)
        text_col.addWidget(sub)
        layout.addLayout(text_col, 1)

    def set_selected(self, selected: bool) -> None:
        self.setProperty("selected", bool(selected))
        self.style().unpolish(self)
        self.style().polish(self)

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit(self.dest_id)
        super().mousePressEvent(event)


class _MarketArt(QWidget):
    """两端共用的手绘底图。背包格使用独立的可聚焦按钮。"""
    def __init__(self, runtime, name, height, parent):
        super().__init__(parent)
        self.setFixedHeight(height)
        self.art = QPixmap(str(runtime.resolve_resource_image(f"images/market/{name}.webp")))
        self.title = "肥鱼杂货铺" if name == "awning" else ""

    def paintEvent(self, event):
        with QPainter(self) as p:
            p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
            p.drawPixmap(self.rect(), self.art)
            if self.title:
                font = QFont(self.font())
                font.setPixelSize(19)
                font.setBold(True)
                p.setFont(font)
                p.setPen(QColor("#71442a"))
                p.drawText(self.rect().translated(0, 10), Qt.AlignmentFlag.AlignCenter, self.title)


class _ItemTile(QPushButton):
    def __init__(self, parent, *, slot=False):
        super().__init__(parent)
        self.slot = slot
        self.caption = ""
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.setFixedHeight(82 if slot else 100)
        self.setCheckable(not slot)

    def show_item(self, name, icon, caption, selected=False):
        self.setText(name)
        self.setIcon(icon)
        self.caption = caption
        self.setChecked(selected)
        self.setAccessibleName(f"{name} {caption}")
        self.update()

    def paintEvent(self, event):
        with QPainter(self) as p:
            p.setRenderHint(QPainter.RenderHint.Antialiasing)
            active = self.isChecked() or self.hasFocus()
            if not self.slot or active or self.underMouse():
                p.setPen(QPen(QColor("#247459" if active else "#cf9a62"), 2 if active else 1))
                p.setBrush(QColor("#e3f3da" if active else "#fff0cc" if self.underMouse() else "#fff9e9"))
                p.drawRoundedRect(self.rect().adjusted(2, 2, -2, -2), 10, 10)
            width = self.width()
            side = 40 if self.slot else 50
            self.icon().paint(p, (width-side)//2, 4 if self.underMouse() else 6, side, side)
            p.setPen(QColor("#543526"))
            font = QFont(self.font())
            font.setBold(True)
            font.setPixelSize(12)
            p.setFont(font)
            label = p.fontMetrics().elidedText(self.text(), Qt.TextElideMode.ElideRight, max(10,width-9))
            p.drawText(0, side+4, width, 19, Qt.AlignmentFlag.AlignCenter, label)
            font.setPixelSize(11)
            p.setFont(font)
            p.setPen(QColor("#247459" if active else "#97542c"))
            p.drawText(0, side+22, width, 17, Qt.AlignmentFlag.AlignCenter, self.caption)


class TravelJournalDialog(QDialog):
    """非模态旅行手账窗口：小屋 / 出发 / 杂货 / 明信片 / 图鉴。"""

    def __init__(
        self,
        runtime: Any,
        *,
        initial_slot: int = 0,
        initial_tab: int = 0,
        dark: bool | None = None,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.runtime = runtime
        self._slot = int(initial_slot)
        self._dark = is_dark() if dark is None else bool(dark)

        self._selected_snack = "fish_biscuits"
        self._selected_charm = "clover_bookmark"
        self._dest_filter = "random"  # "random" | "visit" | "party" | "anecdote" | "witness"
        self._selected_target_id = ""
        self._postcard_filter = "all"  # "all" | "favorite" | "visit" | "party" | "anecdote" | "witness"
        self._album_subtab = "stamps"  # "stamps" | "titles" | "pantry"
        self._shop_subtab = "bag"
        self._shop_selection = {}
        self._bag_tab = "snack"
        self._decorate_open = False
        self._decorate_slot = "rug_toy"
        self._wall_picker_open = False
        self._visitor_drawer_open = False
        self._last_lottery_outcome: dict[str, Any] | None = None
        self._force_night: bool | None = None
        self._delete_armed_id = ""
        self._dest_tiles: dict[str, _DestTile] = {}
        self._icon_cache: dict[str, QIcon] = {}

        self.setObjectName("travelJournalDialog")
        self.setWindowTitle("旅行手账")
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.resize(640, 720)
        self.setMinimumSize(440, 540)
        self.setStyleSheet(_dialog_qss(self._dark))

        root = QVBoxLayout(self)
        root.setContentsMargins(14, 12, 14, 12)
        root.setSpacing(8)

        # ---- 顶栏 ----
        header = QHBoxLayout()
        header.setSpacing(8)
        header.addWidget(_JournalBadgeIcon(self._dark, self))
        title = QLabel("旅行手账", self)
        title.setObjectName("journalTitle")
        header.addWidget(title)

        self.pet_combo = QComboBox(self)
        self.pet_combo.setAccessibleName("选择出发桌宠")
        self.pet_combo.currentIndexChanged.connect(self._on_pet_combo_changed)
        header.addWidget(self.pet_combo)

        header.addStretch(1)
        self.status_pill = QLabel("在家休息", self)
        self.status_pill.setObjectName("statusPill")
        header.addWidget(self.status_pill)
        root.addLayout(header)

        # ---- 五页分段导航 ----
        tab_frame = QFrame(self)
        tab_frame.setObjectName("tabBarFrame")
        tab_layout = QHBoxLayout(tab_frame)
        tab_layout.setContentsMargins(4, 4, 4, 4)
        tab_layout.setSpacing(4)
        self.tab_home_btn = QPushButton("小屋", tab_frame)
        self.tab_depart_btn = QPushButton("出发", tab_frame)
        self.tab_shop_btn = QPushButton("杂货", tab_frame)
        self.tab_cards_btn = QPushButton("明信片", tab_frame)
        self.tab_album_btn = QPushButton("图鉴", tab_frame)
        self._tab_buttons = (
            self.tab_home_btn,
            self.tab_depart_btn,
            self.tab_shop_btn,
            self.tab_cards_btn,
            self.tab_album_btn,
        )
        for idx, btn in enumerate(self._tab_buttons):
            btn.setObjectName("tabButton")
            btn.setCheckable(True)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.setAccessibleName(btn.text())
            btn.clicked.connect(lambda _c=False, i=idx: self.switch_tab(i))
            tab_layout.addWidget(btn, 1)
        root.addWidget(tab_frame)

        # ---- 轻反馈提示条 ----
        self.toast_label = QLabel("", self)
        self.toast_label.setObjectName("statusPill")
        self.toast_label.setWordWrap(True)
        self.toast_label.hide()
        root.addWidget(self.toast_label)

        # ---- 五页堆栈 ----
        self.pages = QStackedWidget(self)
        self.pages.addWidget(self._build_home_room_tab())
        self.pages.addWidget(self._build_depart_tab())
        self.pages.addWidget(self._build_shop_tab())
        self.pages.addWidget(self._build_postcards_tab())
        self.pages.addWidget(self._build_album_tab())
        root.addWidget(self.pages, 1)

        # ---- 1s 倒计时刷新器（仅在旅途中活跃） ----
        self._tick_timer = QTimer(self)
        self._tick_timer.setInterval(1000)
        self._tick_timer.timeout.connect(self._tick_countdown)

        self._unsub = self.runtime.subscribe(self.refresh)
        self.switch_tab(initial_tab)
        self.refresh()

    def closeEvent(self, event) -> None:
        self._tick_timer.stop()
        self.room_canvas.shutdown()
        if callable(self._unsub):
            self._unsub()
            self._unsub = None
        super().closeEvent(event)

    # ---------------------------------------------------------------- 构建 Tab 0: 小屋大厅

    def _build_home_room_tab(self) -> QWidget:
        scroll = QScrollArea(self)
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        container = QWidget(scroll)
        layout = QVBoxLayout(container)
        layout.setContentsMargins(0, 2, 2, 6)
        layout.setSpacing(8)

        # 顶栏资源卡
        res_card = QFrame(container)
        res_card.setObjectName("journalCard")
        res_layout = QVBoxLayout(res_card)
        res_layout.setContentsMargins(10, 8, 10, 8)
        res_layout.setSpacing(6)

        res_top = QHBoxLayout()
        res_top.setSpacing(6)
        self.home_clovers_lbl = QLabel("🍀 0", res_card)
        self.home_clovers_lbl.setObjectName("accentTag")
        self.home_tickets_lbl = QLabel("🎟️ 0", res_card)
        self.home_tickets_lbl.setObjectName("stampTag")
        self._home_title_raw = "🏷️ 去图鉴佩戴称号"
        self.home_title_lbl = QLabel(self._home_title_raw, res_card)
        self.home_title_lbl.setObjectName("mutedText")
        self.home_title_lbl.setWordWrap(False)
        self.home_title_lbl.setSizePolicy(
            QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred
        )
        res_top.addWidget(self.home_clovers_lbl)
        res_top.addWidget(self.home_tickets_lbl)
        res_top.addWidget(self.home_title_lbl, 1)

        self.day_night_btn = QPushButton("☀/🌙", res_card)
        self.day_night_btn.setObjectName("ghostBtn")
        self.day_night_btn.setToolTip("切换小屋日间/夜间光影预览")
        self.day_night_btn.setAccessibleName("切换小屋日夜光影")
        self.day_night_btn.clicked.connect(self._toggle_day_night)
        res_top.addWidget(self.day_night_btn)

        self.harvest_all_btn = QPushButton("一键收草", res_card)
        self.harvest_all_btn.setObjectName("secondaryBtn")
        self.harvest_all_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.harvest_all_btn.setAccessibleName("一键收割窗台三叶草")
        self.harvest_all_btn.clicked.connect(self._on_harvest_all_clicked)
        res_top.addWidget(self.harvest_all_btn)
        res_layout.addLayout(res_top)
        layout.addWidget(res_card)

        # 交互式手绘小屋舞台
        self.room_canvas = TravelRoomCanvas(
            self.runtime, slot=self._slot, dark=self._dark, parent=container
        )
        self.room_canvas.clover_harvested.connect(self._on_canvas_clover_harvested)
        self.room_canvas.pet_clicked.connect(self._on_canvas_pet_clicked)
        self.room_canvas.slot_clicked.connect(self._on_canvas_slot_clicked)
        self.room_canvas.visitor_clicked.connect(self._on_canvas_visitor_clicked)
        self.room_canvas.wall_frame_clicked.connect(self._on_canvas_wall_clicked)
        layout.addWidget(self.room_canvas)

        # 快捷操作 2×2 按钮栏（适配 440px 窄窗不溢出）
        action_grid = QGridLayout()
        action_grid.setSpacing(6)
        self.home_decorate_btn = QPushButton("布置小屋", container)
        self.home_decorate_btn.setObjectName("pillButton")
        self.home_decorate_btn.setCheckable(True)
        self.home_decorate_btn.setAccessibleName("布置小屋家具")
        self.home_decorate_btn.clicked.connect(self._toggle_decorate_drawer)

        self.home_bento_btn = QPushButton("桌边留粮", container)
        self.home_bento_btn.setObjectName("pillButton")
        self.home_bento_btn.setAccessibleName("配置桌边留粮自动出行")
        self.home_bento_btn.clicked.connect(lambda _c=False: self.switch_tab(1))

        self.home_visitor_btn = QPushButton("摇铃请客", container)
        self.home_visitor_btn.setObjectName("pillButton")
        self.home_visitor_btn.setAccessibleName("招待或邀请小屋访客")
        self.home_visitor_btn.clicked.connect(self._on_home_visitor_btn)

        self.home_wall_btn = QPushButton("墙面挂画", container)
        self.home_wall_btn.setObjectName("pillButton")
        self.home_wall_btn.setCheckable(True)
        self.home_wall_btn.setAccessibleName("选择小屋墙面挂画明信片")
        self.home_wall_btn.clicked.connect(self._toggle_wall_picker)

        action_grid.addWidget(self.home_decorate_btn, 0, 0)
        action_grid.addWidget(self.home_bento_btn, 0, 1)
        action_grid.addWidget(self.home_visitor_btn, 1, 0)
        action_grid.addWidget(self.home_wall_btn, 1, 1)
        layout.addLayout(action_grid)

        # 访客招待内联卡片（有 AI 娘访客时展示）
        self.visitor_card = QFrame(container)
        self.visitor_card.setObjectName("journalCard")
        self.visitor_layout = QVBoxLayout(self.visitor_card)
        self.visitor_layout.setContentsMargins(10, 9, 10, 9)
        self.visitor_layout.setSpacing(6)
        self.visitor_card.hide()
        layout.addWidget(self.visitor_card)

        # 布置小屋抽屉（按 7 个点位更换已拥有家具）
        self.decorate_card = QFrame(container)
        self.decorate_card.setObjectName("journalCard")
        self.decorate_layout = QVBoxLayout(self.decorate_card)
        self.decorate_layout.setContentsMargins(10, 9, 10, 9)
        self.decorate_layout.setSpacing(8)
        self.decorate_card.hide()
        layout.addWidget(self.decorate_card)

        # 墙面明信片选择器
        self.wall_picker_card = QFrame(container)
        self.wall_picker_card.setObjectName("journalCard")
        self.wall_picker_layout = QVBoxLayout(self.wall_picker_card)
        self.wall_picker_layout.setContentsMargins(10, 9, 10, 9)
        self.wall_picker_layout.setSpacing(6)
        self.wall_picker_card.hide()
        layout.addWidget(self.wall_picker_card)

        tip = QLabel(
            "小提示：点击或按住拖过窗台花槽即可收割三叶草；戳一戳肥鱼会开心互动；点已摆好的玩具/美食会叫她跑过去玩！",
            container,
        )
        tip.setObjectName("mutedText")
        tip.setWordWrap(True)
        layout.addWidget(tip)

        layout.addStretch(1)
        scroll.setWidget(container)
        return scroll

    # ---------------------------------------------------------------- 构建 Tab 2: 杂货与福引摇奖

    def _build_shop_tab(self) -> QWidget:
        scroll = QScrollArea(self)
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        container = QWidget(scroll)
        layout = QVBoxLayout(container)
        layout.setContentsMargins(0, 2, 2, 6)
        layout.setSpacing(10)

        layout.addWidget(_MarketArt(self.runtime, "awning", 84, container))
        top = QHBoxLayout()
        self.shop_balance_lbl = QLabel(container)
        self.shop_balance_lbl.setObjectName("accentTag")
        top.addWidget(self.shop_balance_lbl)
        top.addStretch(1)
        self.shop_return = QPushButton("回去打包", container)
        self.shop_return.setObjectName("ghostBtn")
        self.shop_return.clicked.connect(lambda: self.switch_tab(1))
        top.addWidget(self.shop_return)
        layout.addLayout(top)
        lot_card = QWidget(container)
        lot_l = QVBoxLayout(lot_card)
        lot_l.setContentsMargins(8, 8, 8, 8)
        self.lottery_card = lot_card
        self.lottery_pity_lbl = QLabel("", lot_card)
        self.lottery_pity_lbl.setObjectName("mutedText")
        self.lottery_pity_lbl.setWordWrap(True)
        lot_l.addWidget(self.lottery_pity_lbl)

        self.lottery_spin_btn = QPushButton("摇一次福引（消耗 5 🎟️）", lot_card)
        self.lottery_spin_btn.setObjectName("primaryBtn")
        self.lottery_spin_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.lottery_spin_btn.setAccessibleName("消耗 5 张抽奖券摇一次福引")
        self.lottery_spin_btn.clicked.connect(self._on_spin_lottery_clicked)
        lot_l.addWidget(self.lottery_spin_btn)

        self.lottery_result_lbl = QLabel("", lot_card)
        self.lottery_result_lbl.setObjectName("souvenirStrip")
        self.lottery_result_lbl.setWordWrap(True)
        self.lottery_result_lbl.hide()
        lot_l.addWidget(self.lottery_result_lbl)

        # 货架子切换
        sub_row = QHBoxLayout()
        sub_row.setSpacing(6)
        self._shop_sub_btns: dict[str, QPushButton] = {}
        for key, text in (("bag", "便当"), ("charm", "护符"), ("furniture", "家具"), ("lottery", "福引")):
            btn = QPushButton(text, container)
            btn.setObjectName("pillButton")
            btn.setCheckable(True)
            btn.setAccessibleName(text)
            btn.clicked.connect(lambda _c=False, k=key: self._set_shop_subtab(k))
            self._shop_sub_btns[key] = btn
            sub_row.addWidget(btn, 1)
        layout.addLayout(sub_row)

        layout.addWidget(lot_card)
        self.shop_counter = QFrame(container)
        self.shop_counter.setObjectName("journalSubCard")
        counter = QHBoxLayout(self.shop_counter)
        self.shop_detail = QLabel(self.shop_counter)
        self.shop_detail.setObjectName("letterBody")
        self.shop_detail.setWordWrap(True)
        self.shop_detail.setMinimumWidth(0)
        counter.addWidget(self.shop_detail, 1)
        self.shop_buy = QPushButton(self.shop_counter)
        self.shop_buy.setObjectName("primaryBtn")
        self.shop_buy.clicked.connect(self._purchase_selected)
        counter.addWidget(self.shop_buy)
        layout.addWidget(self.shop_counter)
        self.shop_tiles = {}
        self.shop_shelves = {}
        cat = self.runtime.catalog()
        self._goods = {
            "bag": [i for i in cat.shop_bag_items() if i.slot_type == "snack"],
            "charm": [i for i in cat.shop_bag_items() if i.slot_type == "charm"],
            "furniture": [i for i in cat.furniture if i.source in ("shop", "lottery")],
        }
        for key, items in self._goods.items():
            holder = QWidget(container)
            self.shop_shelves[key] = holder
            grid = QGridLayout(holder)
            grid.setContentsMargins(0, 0, 0, 0)
            grid.setSpacing(4)
            for i, item in enumerate(items):
                tile = _ItemTile(holder)
                tile.clicked.connect(lambda _, iid=item.id: self._select_goods(iid))
                self.shop_tiles[item.id] = tile
                grid.addWidget(tile, (i//3)*2, i%3)
                if i%3 == 0:
                    grid.addWidget(_MarketArt(self.runtime, "shelf", 15, holder), (i//3)*2+1, 0, 1, 3)
            layout.addWidget(holder)
        layout.addStretch(1)
        scroll.setWidget(container)
        return scroll

    # ---------------------------------------------------------------- 构建 Tab 1: 出发

    def _build_depart_tab(self) -> QWidget:
        self.depart_stack = QStackedWidget(self)
        self.depart_stack.addWidget(self._build_home_depart_page())
        self.depart_stack.addWidget(self._build_traveling_page())
        return self.depart_stack

    def _build_home_depart_page(self) -> QWidget:
        scroll = QScrollArea(self)
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        container = QWidget(scroll)
        layout = QVBoxLayout(container)
        layout.setContentsMargins(0, 2, 2, 4)
        layout.setSpacing(10)

        cat = self.runtime.catalog()

        # ① 准备行囊
        bag_card = QFrame(container)
        bag_card.setObjectName("journalCard")
        bag_layout = QVBoxLayout(bag_card)
        bag_layout.setContentsMargins(12, 10, 12, 10)
        bag_layout.setSpacing(8)

        bag_head = QHBoxLayout()
        step1_title = QLabel("① 准备行囊", bag_card)
        step1_title.setObjectName("sectionHeading")
        bag_head.addWidget(step1_title)
        bag_head.addStretch(1)
        random_bag_btn = QPushButton("随缘打包", bag_card)
        random_bag_btn.setObjectName("ghostBtn")
        random_bag_btn.setAccessibleName("随缘打包行囊")
        random_bag_btn.clicked.connect(self._randomize_bag)
        bag_head.addWidget(random_bag_btn)
        bag_layout.addLayout(bag_head)

        pack = _MarketArt(self.runtime, "pack", 162, bag_card)
        slots = QHBoxLayout(pack)
        slots.setContentsMargins(0, 0, 0, 0)
        slots.setSpacing(0)
        slots.addStretch(18)
        self.bag_slots = {}
        self.bag_tabs = {}
        self.bag_grids = {}
        tab_row = QHBoxLayout()
        bag_layout.addWidget(pack)
        bag_layout.addLayout(tab_row)
        self._snack_btns = {}
        self._charm_btns = {}
        for key, title, items, buttons in (
            ("snack", "食物", cat.snacks(), self._snack_btns),
            ("charm", "护身符", cat.charms(), self._charm_btns),
        ):
            slot = _ItemTile(pack, slot=True)
            slot.clicked.connect(lambda _, k=key: self._unpack(k))
            self.bag_slots[key] = slot
            if key == "charm":
                slots.addStretch(4)
            # 槽位对齐背包插画的内衬。
            column = QVBoxLayout()
            column.addSpacing(51)
            column.addWidget(slot)
            column.addStretch()
            slots.addLayout(column, 30)
            tab = QPushButton(title, bag_card)
            tab.setObjectName("pillButton")
            tab.setCheckable(True)
            tab.clicked.connect(lambda _, k=key: self._set_bag_tab(k))
            self.bag_tabs[key] = tab
            tab_row.addWidget(tab, 1)
            grid = QGridLayout()
            grid.setSpacing(4)
            self.bag_grids[key] = grid
            for item in items:
                tile = _ItemTile(bag_card)
                tile.clicked.connect(lambda _, it=item: self._pack_item(it))
                buttons[item.id] = tile
            bag_layout.addLayout(grid)
        slots.addStretch(18)
        shop = QPushButton("去补货", bag_card)
        shop.setObjectName("ghostBtn")
        shop.clicked.connect(self._jump_to_shop_bag)
        tab_row.addWidget(shop)
        self.bag_hint_label = QLabel("", bag_card)
        self.bag_hint_label.setObjectName("mutedText")
        self.bag_hint_label.setWordWrap(True)
        bag_layout.insertWidget(2, self.bag_hint_label)
        layout.addWidget(bag_card)

        # ② 选择去向
        dest_card = QFrame(container)
        dest_card.setObjectName("journalCard")
        dest_layout = QVBoxLayout(dest_card)
        dest_layout.setContentsMargins(12, 10, 12, 10)
        dest_layout.setSpacing(8)

        dest_head = QHBoxLayout()
        step2_title = QLabel("② 选择去向", dest_card)
        step2_title.setObjectName("sectionHeading")
        dest_head.addWidget(step2_title)
        dest_head.addStretch(1)
        self.change_cover_btn = QPushButton("换封面", dest_card)
        self.change_cover_btn.setObjectName("ghostBtn")
        self.change_cover_btn.setAccessibleName("更换当前目的地封面")
        self.change_cover_btn.clicked.connect(self._pick_custom_cover)
        self.reset_cover_btn = QPushButton("恢复默认", dest_card)
        self.reset_cover_btn.setObjectName("ghostBtn")
        self.reset_cover_btn.setAccessibleName("恢复默认封面")
        self.reset_cover_btn.clicked.connect(self._reset_custom_cover)
        dest_head.addWidget(self.change_cover_btn)
        dest_head.addWidget(self.reset_cover_btn)
        dest_layout.addLayout(dest_head)

        filter_grid = QGridLayout()
        filter_grid.setSpacing(6)
        self._dest_filter_btns: dict[str, QPushButton] = {}
        random_btn = QPushButton(
            f"随缘出发（推荐 · {len(cat.destinations)} 种奇遇）", dest_card
        )
        random_btn.setObjectName("pillButton")
        random_btn.setCheckable(True)
        random_btn.setAccessibleName("随缘出发")
        random_btn.clicked.connect(lambda _c=False: self._set_dest_filter("random"))
        self._dest_filter_btns["random"] = random_btn
        filter_grid.addWidget(random_btn, 0, 0, 1, 2)

        for idx, (key, text) in enumerate(
            (
                ("visit", f"单人串门 ({len(cat.friends())})"),
                ("party", f"聚会组合 ({len(cat.parties())})"),
                ("anecdote", f"圈内趣事 ({len(cat.anecdotes())})"),
                ("witness", f"方舟见证 ({len(cat.witnesses())})"),
            )
        ):
            btn = QPushButton(text, dest_card)
            btn.setObjectName("pillButton")
            btn.setCheckable(True)
            btn.setAccessibleName(text)
            btn.clicked.connect(lambda _c=False, k=key: self._set_dest_filter(k))
            self._dest_filter_btns[key] = btn
            filter_grid.addWidget(btn, 1 + idx // 2, idx % 2)
        dest_layout.addLayout(filter_grid)

        self.preview_banner = _CoverBanner(dark=self._dark, height=168, parent=dest_card)
        dest_layout.addWidget(self.preview_banner)

        self.preview_title = QLabel("", dest_card)
        self.preview_title.setObjectName("sectionHeading")
        self.preview_title.setWordWrap(True)
        self.preview_desc = QLabel("", dest_card)
        self.preview_desc.setObjectName("mutedText")
        self.preview_desc.setWordWrap(True)
        dest_layout.addWidget(self.preview_title)
        dest_layout.addWidget(self.preview_desc)

        self.dest_grid_holder = QWidget(dest_card)
        self.dest_grid = QGridLayout(self.dest_grid_holder)
        self.dest_grid.setContentsMargins(0, 2, 0, 0)
        self.dest_grid.setSpacing(6)
        dest_layout.addWidget(self.dest_grid_holder)
        layout.addWidget(dest_card)

        # ③ 设时长并出发
        go_card = QFrame(container)
        go_card.setObjectName("journalCard")
        go_layout = QVBoxLayout(go_card)
        go_layout.setContentsMargins(12, 10, 12, 10)
        go_layout.setSpacing(8)

        step3_title = QLabel("③ 设时长并出发", go_card)
        step3_title.setObjectName("sectionHeading")
        go_layout.addWidget(step3_title)

        dur_grid = QGridLayout()
        dur_grid.setSpacing(6)
        self._dur_btns: dict[int, QPushButton] = {}
        for idx, (mins, label) in enumerate(
            ((5, "5 分钟"), (15, "15 分钟"), (30, "30 分钟"), (60, "1 小时"))
        ):
            btn = QPushButton(label, go_card)
            btn.setObjectName("pillButton")
            btn.setCheckable(True)
            btn.setAccessibleName(f"旅行时长 {label}")
            btn.clicked.connect(lambda _c=False, m=mins: self._set_duration(m))
            self._dur_btns[mins] = btn
            dur_grid.addWidget(btn, 0, idx)
        go_layout.addLayout(dur_grid)

        opt_row = QHBoxLayout()
        opt_row.setSpacing(8)
        custom_lbl = QLabel("自定义", go_card)
        custom_lbl.setObjectName("mutedText")
        self.duration_spin = QSpinBox(go_card)
        self.duration_spin.setRange(engine.MIN_DURATION_MIN, engine.MAX_DURATION_MIN)
        self.duration_spin.setSuffix(" 分钟")
        self.duration_spin.setAccessibleName("自定义旅行时长分钟")
        self.duration_spin.valueChanged.connect(self._on_duration_spin_changed)

        self.hide_pet_cb = QCheckBox("出门时暂离桌面", go_card)
        self.hide_pet_cb.setAccessibleName("出门时暂离桌面")
        self.hide_pet_cb.toggled.connect(self._on_hide_toggled)

        opt_row.addWidget(custom_lbl)
        opt_row.addWidget(self.duration_spin)
        opt_row.addStretch(1)
        opt_row.addWidget(self.hide_pet_cb)
        go_layout.addLayout(opt_row)

        footer = QHBoxLayout()
        footer.setSpacing(10)
        self.eta_label = QLabel("", go_card)
        self.eta_label.setObjectName("mutedText")
        self.eta_label.setWordWrap(True)
        self.depart_btn = QPushButton("背上行囊，出发！", go_card)
        self.depart_btn.setObjectName("primaryBtn")
        self.depart_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.depart_btn.setAccessibleName("背上行囊，出发")
        self.depart_btn.clicked.connect(self._on_depart_clicked)
        footer.addWidget(self.eta_label, 1)
        footer.addWidget(self.depart_btn)
        go_layout.addLayout(footer)
        layout.addWidget(go_card)

        # ④ 桌边留粮（经典旅行肥鱼自动出发）
        bento_card = QFrame(container)
        bento_card.setObjectName("journalCard")
        bl = QVBoxLayout(bento_card)
        bl.setContentsMargins(12, 10, 12, 10)
        bl.setSpacing(6)
        bento_head = QLabel("④ 桌边留粮 · 佛系自主出行", bento_card)
        bento_head.setObjectName("sectionHeading")
        bl.addWidget(bento_head)
        self.table_bento_status_lbl = QLabel("", bento_card)
        self.table_bento_status_lbl.setObjectName("mutedText")
        self.table_bento_status_lbl.setWordWrap(True)
        bl.addWidget(self.table_bento_status_lbl)

        bento_btns = QHBoxLayout()
        bento_btns.setSpacing(6)
        self.set_bento_btn = QPushButton("把当前行囊摆上餐桌", bento_card)
        self.set_bento_btn.setObjectName("secondaryBtn")
        self.set_bento_btn.setAccessibleName("将当前行囊摆上小屋餐桌留粮")
        self.set_bento_btn.clicked.connect(self._on_save_table_bento)
        self.clear_bento_btn = QPushButton("清空餐桌", bento_card)
        self.clear_bento_btn.setObjectName("ghostBtn")
        self.clear_bento_btn.setAccessibleName("清空餐桌留粮")
        self.clear_bento_btn.clicked.connect(self._on_clear_table_bento)
        bento_btns.addWidget(self.set_bento_btn, 1)
        bento_btns.addWidget(self.clear_bento_btn)
        bl.addLayout(bento_btns)
        layout.addWidget(bento_card)

        layout.addStretch(1)
        scroll.setWidget(container)
        return scroll

    def _build_traveling_page(self) -> QWidget:
        scroll = QScrollArea(self)
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        container = QWidget(scroll)
        layout = QVBoxLayout(container)
        layout.setContentsMargins(0, 2, 2, 4)
        layout.setSpacing(10)

        card = QFrame(container)
        card.setObjectName("journalCard")
        inner = QVBoxLayout(card)
        inner.setContentsMargins(14, 14, 14, 16)
        inner.setSpacing(12)

        self.trip_banner = _CoverBanner(dark=self._dark, height=204, parent=card)
        inner.addWidget(self.trip_banner)

        self.trip_dest_label = QLabel("", card)
        self.trip_dest_label.setObjectName("journalTitle")
        self.trip_dest_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.trip_dest_label.setWordWrap(True)
        inner.addWidget(self.trip_dest_label)

        self.trip_progress = QProgressBar(card)
        self.trip_progress.setObjectName("travelProgress")
        self.trip_progress.setRange(0, 1000)
        self.trip_progress.setTextVisible(False)
        inner.addWidget(self.trip_progress)

        self.trip_countdown = QLabel("00:00:00", card)
        self.trip_countdown.setObjectName("countdownLabel")
        self.trip_countdown.setAlignment(Qt.AlignmentFlag.AlignCenter)
        inner.addWidget(self.trip_countdown)

        self.trip_bag_label = QLabel("", card)
        self.trip_bag_label.setObjectName("souvenirStrip")
        self.trip_bag_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.trip_bag_label.setWordWrap(True)
        inner.addWidget(self.trip_bag_label)

        self.trip_hint_label = QLabel(
            "正在旅途中四处张望、写明信片，关闭此窗口也会继续计时。", card
        )
        self.trip_hint_label.setObjectName("mutedText")
        self.trip_hint_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.trip_hint_label.setWordWrap(True)
        inner.addWidget(self.trip_hint_label)

        self.recall_btn = QPushButton("提前召回（立刻收信）", card)
        self.recall_btn.setObjectName("primaryBtn")
        self.recall_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.recall_btn.setAccessibleName("提前召回并收信")
        self.recall_btn.clicked.connect(self._on_recall_clicked)
        inner.addWidget(self.recall_btn)

        self.cancel_trip_btn = QPushButton("取消本次行程", card)
        self.cancel_trip_btn.setObjectName("secondaryBtn")
        self.cancel_trip_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.cancel_trip_btn.setAccessibleName("取消本次行程")
        self.cancel_trip_btn.clicked.connect(self._on_cancel_trip_clicked)
        inner.addWidget(self.cancel_trip_btn)

        layout.addWidget(card)
        layout.addStretch(1)
        scroll.setWidget(container)
        return scroll

    # ---------------------------------------------------------------- 构建 Tab 2: 明信片

    def _build_postcards_tab(self) -> QWidget:
        page = QWidget(self)
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 2, 0, 0)
        layout.setSpacing(8)

        bar_head = QHBoxLayout()
        bar_head.setSpacing(6)
        filter_lbl = QLabel("筛选明信片", page)
        filter_lbl.setObjectName("mutedText")
        bar_head.addWidget(filter_lbl)
        bar_head.addStretch(1)
        self.cards_count_label = QLabel("", page)
        self.cards_count_label.setObjectName("mutedText")
        bar_head.addWidget(self.cards_count_label)
        layout.addLayout(bar_head)

        bar_grid = QGridLayout()
        bar_grid.setSpacing(6)
        self._card_filter_btns: dict[str, QPushButton] = {}
        for idx, (key, text) in enumerate(
            (
                ("all", "全部"),
                ("favorite", "我的收藏"),
                ("visit", "单人串门"),
                ("party", "聚会组合"),
                ("anecdote", "圈内趣事"),
                ("witness", "方舟见证"),
            )
        ):
            btn = QPushButton(text, page)
            btn.setObjectName("pillButton")
            btn.setCheckable(True)
            btn.setAccessibleName(f"筛选明信片：{text}")
            btn.clicked.connect(lambda _c=False, k=key: self._set_postcard_filter(k))
            self._card_filter_btns[key] = btn
            bar_grid.addWidget(btn, idx // 3, idx % 3)
        layout.addLayout(bar_grid)

        self.cards_scroll = QScrollArea(page)
        self.cards_scroll.setWidgetResizable(True)
        self.cards_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.cards_holder = QWidget(self.cards_scroll)
        self.cards_layout = QVBoxLayout(self.cards_holder)
        self.cards_layout.setContentsMargins(0, 0, 2, 4)
        self.cards_layout.setSpacing(10)
        self.cards_scroll.setWidget(self.cards_holder)
        layout.addWidget(self.cards_scroll, 1)
        return page

    # ---------------------------------------------------------------- 构建 Tab 4: 图鉴与称号

    def _build_album_tab(self) -> QWidget:
        wrapper = QWidget(self)
        wl = QVBoxLayout(wrapper)
        wl.setContentsMargins(0, 2, 0, 0)
        wl.setSpacing(8)

        sub_row = QHBoxLayout()
        sub_row.setSpacing(6)
        self._album_sub_btns: dict[str, QPushButton] = {}
        for key, text in (
            ("stamps", "邮戳与伙伴"),
            ("titles", "称号簿"),
            ("pantry", "特产柜"),
        ):
            btn = QPushButton(text, wrapper)
            btn.setObjectName("pillButton")
            btn.setCheckable(True)
            btn.setAccessibleName(text)
            btn.clicked.connect(lambda _c=False, k=key: self._set_album_subtab(k))
            self._album_sub_btns[key] = btn
            sub_row.addWidget(btn, 1)
        wl.addLayout(sub_row)

        scroll = QScrollArea(wrapper)
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.album_holder = QWidget(scroll)
        self.album_layout = QVBoxLayout(self.album_holder)
        self.album_layout.setContentsMargins(0, 0, 2, 6)
        self.album_layout.setSpacing(10)
        scroll.setWidget(self.album_holder)
        wl.addWidget(scroll, 1)
        return wrapper

    # ---------------------------------------------------------------- 公开控制

    def select_slot(self, slot: int) -> None:
        self._slot = int(slot)
        self.room_canvas.set_slot(self._slot)

    def switch_tab(self, index: int) -> None:
        idx = max(0, min(len(self._tab_buttons) - 1, int(index)))
        prev = self.pages.currentIndex()
        self.pages.setCurrentIndex(idx)
        for i, btn in enumerate(self._tab_buttons):
            btn.blockSignals(True)
            btn.setChecked(i == idx)
            btn.blockSignals(False)
        self.room_canvas.set_active(idx == 0)
        if idx != prev:
            self.toast_label.hide()
        if idx == 3:
            self.runtime.mark_postcards_read()
        self._sync_scroll_areas()

    def _sync_scroll_areas(self) -> None:
        """强制刷新所有 QScrollArea 内层容器的精确换行高度，杜绝 Qt6 纵向挤压卡片或漏出滚动条。"""
        self._update_elided_home_title()
        self._apply_scroll_heights()
        QTimer.singleShot(0, self._apply_scroll_heights)

    def _apply_scroll_heights(self) -> None:
        try:
            areas = self.findChildren(QScrollArea)
        except RuntimeError:
            return
        for area in areas:
            widget = area.widget()
            if widget is None or widget.layout() is None:
                continue
            # 动态新建卡片在未 polish/show 前会被隐藏，先确保子卡片可见再测高度
            if area.isVisible():
                for child in widget.findChildren(QFrame):
                    if child.objectName() in ("journalCard", "journalSubCard") and child not in (
                        self.visitor_card,
                        self.decorate_card,
                        self.wall_picker_card,
                    ):
                        if child.isHidden():
                            child.show()
                QApplication.sendPostedEvents(widget, 0)
            widget.setMinimumHeight(0)
            widget.layout().invalidate()
            widget.layout().activate()
            vw = area.viewport().width()
            if vw < 200:
                vw = max(360, self.width() - 36)
            hfw = widget.heightForWidth(vw) if widget.hasHeightForWidth() else -1
            hint_h = widget.sizeHint().height()
            min_h = max(0, hfw, hint_h)
            if min_h > 40:
                widget.setMinimumHeight(min_h)
                widget.resize(vw, max(area.viewport().height(), min_h))
            widget.updateGeometry()
            area.viewport().update()
        self._update_elided_home_title()

    def _update_elided_home_title(self) -> None:
        if not hasattr(self, "home_title_lbl"):
            return
        avail = max(48, self.home_title_lbl.contentsRect().width() - 6)
        if avail <= 52:
            avail = max(56, self.width() - 340)
        fm = QFontMetrics(self.home_title_lbl.font())
        elided = fm.elidedText(self._home_title_raw, Qt.TextElideMode.ElideRight, avail)
        self.home_title_lbl.setText(elided)
        self.home_title_lbl.setToolTip(self._home_title_raw)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._sync_scroll_areas()

    def _show_toast(self, message: str) -> None:
        text = str(message or "").strip()
        if not text:
            self.toast_label.hide()
            return
        self.toast_label.setText(text)
        self.toast_label.show()

    # ---------------------------------------------------------------- 刷新逻辑

    def refresh(self) -> None:
        self._refresh_pet_selector()
        prefs = self.runtime.preferences()
        home = self.runtime.home_state()
        state = self.runtime.store().state()
        state["home"] = home
        postcards = self.runtime.store().postcards()
        cat = self.runtime.catalog()
        stats = engine.collection_summary(cat, state)
        trip = self.runtime.store().active_trip(self._slot)

        # 更新分页徽章（统一格式，紧凑文案保证 5 页在 440px 下不溢出）
        unread = self.runtime.unread_postcards()
        if postcards:
            suffix = f"({len(postcards)})" + ("·新" if unread else "")
            self.tab_cards_btn.setText(f"明信片{suffix}")
        else:
            self.tab_cards_btn.setText("明信片")
        self.tab_album_btn.setText("图鉴")

        # 顶栏状态
        if trip is not None:
            rem = engine.trip_remaining_seconds(trip, float(self.runtime.now()))
            self.status_pill.setText(f"旅途中 {engine.format_countdown(rem)}")
            self.depart_stack.setCurrentIndex(1)
            self._refresh_traveling_view(trip)
            if not self._tick_timer.isActive():
                self._tick_timer.start()
        else:
            self.status_pill.setText("在家休息" if prefs["enabled"] else "已停用")
            self.depart_stack.setCurrentIndex(0)
            self._tick_timer.stop()
            self._refresh_home_view(prefs, state, home)

        self._refresh_room_tab(home, postcards, trip)
        self._refresh_shop_view(home)
        self._refresh_postcards_view(postcards)
        self._refresh_album_view(state, stats, home)
        self._sync_scroll_areas()

    def _refresh_pet_selector(self) -> None:
        pets = self.runtime.pets()
        self.pet_combo.blockSignals(True)
        self.pet_combo.clear()
        if len(pets) <= 1:
            self.pet_combo.hide()
        else:
            self.pet_combo.show()
            chosen_idx = 0
            for idx, pet in enumerate(pets):
                slot = int(pet.slot)
                label = f"{self.runtime.pet_name(slot)} · {'主宠' if slot == 0 else f'#{slot}'}"
                self.pet_combo.addItem(label, slot)
                if slot == self._slot:
                    chosen_idx = idx
            self.pet_combo.setCurrentIndex(chosen_idx)
        self.pet_combo.blockSignals(False)

    def _on_pet_combo_changed(self, _index: int) -> None:
        data = self.pet_combo.currentData()
        if data is not None:
            self._slot = int(data)
            self.room_canvas.set_slot(self._slot)
            self.refresh()

    def _resolve_wall_postcard_path(
        self, home: dict[str, Any], postcards: list[dict[str, Any]]
    ) -> Path | None:
        if not postcards:
            return None
        chosen_id = str(home.get("wall_postcard_id", "") or "").strip()
        target_card = None
        if chosen_id:
            target_card = next(
                (c for c in postcards if str(c.get("id", "")) == chosen_id), None
            )
        if target_card is None:
            target_card = next(
                (c for c in postcards if bool(c.get("favorite", False))), postcards[0]
            )
        return self.runtime.resolve_destination_image(str(target_card.get("target_id", "")))

    def _refresh_room_tab(
        self,
        home: dict[str, Any],
        postcards: list[dict[str, Any]],
        trip: dict[str, Any] | None,
    ) -> None:
        cat = self.runtime.catalog()
        clovers = int(home.get("clovers", 0) or 0)
        tickets = int(home.get("tickets", 0) or 0)
        self.home_clovers_lbl.setText(f"🍀 {clovers}")
        self.home_tickets_lbl.setText(f"🎟️ {tickets}")

        eq_id = str(home.get("equipped_title", "") or "").strip()
        tdef = cat.title_by_id(eq_id) if eq_id else None
        self._home_title_raw = (
            f"🏷️ {tdef.name}" if tdef is not None else "🏷️ 去图鉴佩戴称号"
        )
        self._update_elided_home_title()

        grown_cnt, four_cnt = home_engine.count_grown_clovers(home)
        if grown_cnt > 0:
            star = f"含{four_cnt}金" if four_cnt else ""
            self.harvest_all_btn.setText(f"收草 ({grown_cnt}{star})")
            self.harvest_all_btn.setEnabled(True)
        else:
            self.harvest_all_btn.setText("花槽生长中")
            self.harvest_all_btn.setEnabled(False)

        travel_note = ""
        if trip is not None:
            rem = engine.trip_remaining_seconds(trip, float(self.runtime.now()))
            travel_note = f"外出云游中…\n预计 {engine.format_countdown(rem)} 归来"
        self.room_canvas.sync_state(
            home,
            is_traveling=trip is not None,
            travel_note=travel_note,
            wall_postcard_path=self._resolve_wall_postcard_path(home, postcards),
        )
        self.room_canvas.set_decorate_mode(
            self._decorate_open, self._decorate_slot if self._decorate_open else ""
        )

        # 快捷操作按钮状态
        self.home_decorate_btn.blockSignals(True)
        self.home_decorate_btn.setChecked(self._decorate_open)
        self.home_decorate_btn.blockSignals(False)

        bento = home.get("table_bento") or {}
        self.home_bento_btn.setText(
            "桌边已留粮 ✓" if bool(bento.get("enabled", False)) else "桌边留粮"
        )

        visitor = home.get("visitor")
        if isinstance(visitor, dict):
            vp = cat.visitor_by_id(str(visitor.get("friend_id", "")))
            vname = vp.name if vp is not None else "小伙伴"
            self.home_visitor_btn.setText(
                f"{vname} 做客中" if bool(visitor.get("fed", False)) else f"招待 {vname}"
            )
        else:
            self.home_visitor_btn.setText("摇铃请客")

        self.home_wall_btn.blockSignals(True)
        self.home_wall_btn.setChecked(self._wall_picker_open)
        self.home_wall_btn.blockSignals(False)

        # 1) 访客招待内联卡片
        _clear_layout(self.visitor_layout)
        if isinstance(visitor, dict):
            vp = cat.visitor_by_id(str(visitor.get("friend_id", "")))
            if vp is not None:
                self.visitor_card.show()
                vh = QHBoxLayout()
                vh.setSpacing(8)
                vthumb = _SpriteThumbLabel(46, self.visitor_card)
                vthumb.set_sprite(self.runtime.resolve_resource_image(vp.sprite_rel), "🐾")
                vh.addWidget(vthumb)
                vinfo = QVBoxLayout()
                vinfo.setSpacing(2)
                vtitle = QLabel(f"小屋访客 · {vp.name}", self.visitor_card)
                vtitle.setObjectName("sectionHeading")
                vline = QLabel(
                    str(visitor.get("reaction_line") or visitor.get("arrive_line") or ""),
                    self.visitor_card,
                )
                vline.setObjectName("mutedText")
                vline.setWordWrap(True)
                vinfo.addWidget(vtitle)
                vinfo.addWidget(vline)
                vh.addLayout(vinfo, 1)
                self.visitor_layout.addLayout(vh)

                if bool(visitor.get("fed", False)):
                    rew = QLabel(str(visitor.get("reward_text", "已完成招待！")), self.visitor_card)
                    rew.setObjectName("souvenirStrip")
                    rew.setWordWrap(True)
                    self.visitor_layout.addWidget(rew)
                else:
                    pantry = home.get("pantry") or {}
                    available_sids = [
                        (sid, int(cnt))
                        for sid, cnt in pantry.items()
                        if int(cnt or 0) > 0 and cat.souvenir_by_id(sid) is not None
                    ]
                    if available_sids:
                        hint = QLabel("选择一份旅途带回的特产招待她（投喂后回礼三叶草与抽奖券）：", self.visitor_card)
                        hint.setObjectName("mutedText")
                        hint.setWordWrap(True)
                        self.visitor_layout.addWidget(hint)
                        pgrid = QGridLayout()
                        pgrid.setSpacing(6)
                        for idx, (sid, cnt) in enumerate(available_sids[:8]):
                            res_s = cat.souvenir_by_id(sid)
                            sname = res_s[0].name if res_s is not None else sid
                            btn = QPushButton(f"{sname} ×{cnt}", self.visitor_card)
                            btn.setObjectName("secondaryBtn")
                            btn.setAccessibleName(f"用{sname}招待{vp.name}")
                            btn.clicked.connect(
                                lambda _c=False, s=sid: self._on_feed_visitor(s)
                            )
                            pgrid.addWidget(btn, idx // 2, idx % 2)
                        self.visitor_layout.addLayout(pgrid)
                    else:
                        empty_row = QHBoxLayout()
                        elbl = QLabel("特产柜暂时空空，先派小肥鱼出门带回伴手礼吧！", self.visitor_card)
                        elbl.setObjectName("mutedText")
                        elbl.setWordWrap(True)
                        go_btn = QPushButton("去出发", self.visitor_card)
                        go_btn.setObjectName("secondaryBtn")
                        go_btn.clicked.connect(lambda _c=False: self.switch_tab(1))
                        empty_row.addWidget(elbl, 1)
                        empty_row.addWidget(go_btn)
                        self.visitor_layout.addLayout(empty_row)
            else:
                self.visitor_card.hide()
        else:
            self.visitor_card.hide()

        # 2) 布置小屋抽屉
        _clear_layout(self.decorate_layout)
        if self._decorate_open:
            self.decorate_card.show()
            dhead = QHBoxLayout()
            dlbl = QLabel("布置小屋 · 点击点位换上喜欢的家具或玩具", self.decorate_card)
            dlbl.setObjectName("sectionHeading")
            dlbl.setWordWrap(True)
            shop_jump = QPushButton("去杂货铺买更多", self.decorate_card)
            shop_jump.setObjectName("ghostBtn")
            shop_jump.clicked.connect(lambda _c=False: self.switch_tab(2))
            dhead.addWidget(dlbl, 1)
            dhead.addWidget(shop_jump)
            self.decorate_layout.addLayout(dhead)

            slot_grid = QGridLayout()
            slot_grid.setSpacing(5)
            for idx, (sid, slabel) in enumerate(catalog_mod.FURNITURE_SLOTS):
                sbtn = QPushButton(slabel, self.decorate_card)
                sbtn.setObjectName("pillButton")
                sbtn.setCheckable(True)
                sbtn.setChecked(sid == self._decorate_slot)
                sbtn.clicked.connect(
                    lambda _c=False, s=sid: self._select_decorate_slot(s)
                )
                slot_grid.addWidget(sbtn, idx // 4, idx % 4)
            self.decorate_layout.addLayout(slot_grid)

            owned_set = set(home.get("owned_furniture") or [])
            placed = home.get("placed_furniture") or {}
            cur_placed = placed.get(self._decorate_slot, "")
            slot_items = [
                item
                for item in cat.furniture_for_slot(self._decorate_slot)
                if item.id in owned_set
            ]
            item_grid = QGridLayout()
            item_grid.setSpacing(6)
            for idx, item in enumerate(slot_items):
                sub = QFrame(self.decorate_card)
                sub.setObjectName("journalSubCard")
                sl = QHBoxLayout(sub)
                sl.setContentsMargins(7, 6, 7, 6)
                sl.setSpacing(6)
                thumb = _SpriteThumbLabel(38, sub)
                thumb.set_sprite(
                    self.runtime.resolve_resource_image(item.image_rel), "🖼️"
                )
                sl.addWidget(thumb)
                info = QVBoxLayout()
                info.setSpacing(2)
                nl = QLabel(item.name, sub)
                nl.setObjectName("sectionHeading")
                nl.setWordWrap(True)
                info.addWidget(nl)
                is_on = cur_placed == item.id
                act = QPushButton("摆放中 ✓" if is_on else "摆上", sub)
                act.setObjectName("secondaryBtn" if is_on else "primaryBtn")
                act.setEnabled(not is_on)
                act.clicked.connect(
                    lambda _c=False, s=self._decorate_slot, fid=item.id: self._on_equip_furniture(
                        s, fid
                    )
                )
                info.addWidget(act)
                sl.addLayout(info, 1)
                item_grid.addWidget(sub, idx // 2, idx % 2)
            self.decorate_layout.addLayout(item_grid)

            if cur_placed:
                un_btn = QPushButton("收起当前槽位摆件", self.decorate_card)
                un_btn.setObjectName("ghostBtn")
                un_btn.clicked.connect(
                    lambda _c=False, s=self._decorate_slot: self._on_unequip_furniture(s)
                )
                self.decorate_layout.addWidget(un_btn)
        else:
            self.decorate_card.hide()

        # 3) 墙面挂画选择抽屉
        _clear_layout(self.wall_picker_layout)
        if self._wall_picker_open:
            self.wall_picker_card.show()
            wh = QHBoxLayout()
            wtitle = QLabel("墙面相框 · 选择挂上小屋的旅行明信片", self.wall_picker_card)
            wtitle.setObjectName("sectionHeading")
            wtitle.setWordWrap(True)
            auto_btn = QPushButton("自动展示最新", self.wall_picker_card)
            auto_btn.setObjectName("ghostBtn")
            auto_btn.clicked.connect(lambda _c=False: self._on_set_wall_postcard(""))
            wh.addWidget(wtitle, 1)
            wh.addWidget(auto_btn)
            self.wall_picker_layout.addLayout(wh)

            if not postcards:
                wl = QLabel("还没有收到旅行明信片，出发一次就能把照片挂上墙啦！", self.wall_picker_card)
                wl.setObjectName("mutedText")
                wl.setWordWrap(True)
                self.wall_picker_layout.addWidget(wl)
            else:
                cur_wall = str(home.get("wall_postcard_id", "") or "")
                wgrid = QGridLayout()
                wgrid.setSpacing(6)
                for idx, card in enumerate(postcards[:8]):
                    cid = str(card.get("id", ""))
                    cname = str(card.get("target_name", "旅途"))
                    short_name = cname if len(cname) <= 8 else cname[:7] + "…"
                    btn = QPushButton(
                        f"{short_name} ✓" if cid == cur_wall else short_name,
                        self.wall_picker_card,
                    )
                    btn.setToolTip(cname)
                    btn.setObjectName("pillButton")
                    btn.setCheckable(True)
                    btn.setChecked(cid == cur_wall)
                    btn.clicked.connect(
                        lambda _c=False, pid=cid: self._on_set_wall_postcard(pid)
                    )
                    wgrid.addWidget(btn, idx // 2, idx % 2)
                self.wall_picker_layout.addLayout(wgrid)
        else:
            self.wall_picker_card.hide()

    def _refresh_shop_view(self, home: dict[str, Any]) -> None:
        clovers = int(home.get("clovers", 0) or 0)
        tickets = int(home.get("tickets", 0) or 0)
        stats = home.get("stats") or {}
        pity = int(stats.get("lottery_pity", 0) or 0)
        left_pity = max(1, home_engine.LOTTERY_GOLD_PITY - pity)

        self.shop_balance_lbl.setText(f"🍀 {clovers}  ·  🎟️ {tickets}")
        self.lottery_pity_lbl.setText(
            f"白球补给 · 蓝球定向车票 · 绿球金四叶草 · 金球传说限定家具（再摇 {left_pity} 次必出金球保底）"
        )
        self.lottery_spin_btn.setEnabled(tickets >= home_engine.LOTTERY_TICKET_COST)
        if self._last_lottery_outcome is not None:
            o = self._last_lottery_outcome
            self.lottery_result_lbl.setText(f"【{o['ball_label']}】{o['reward_text']}")
            self.lottery_result_lbl.show()
        else:
            self.lottery_result_lbl.hide()

        for key, btn in self._shop_sub_btns.items():
            btn.blockSignals(True)
            btn.setChecked(key == self._shop_subtab)
            btn.blockSignals(False)

        key = self._shop_subtab
        self.lottery_card.setVisible(key == "lottery")
        self.shop_counter.setVisible(key != "lottery")
        for name, holder in self.shop_shelves.items():
            holder.setVisible(name == key)
        goods = self._goods.get(key, [])
        if not goods:
            return
        selected = self._shop_selection.setdefault(key, goods[0].id)
        owned = set(home.get("owned_furniture", []))
        placed = set((home.get("placed_furniture") or {}).values())
        for it in goods:
            furniture = key == "furniture"
            limited = furniture and it.source == "lottery"
            have = furniture and it.id in owned
            price = f"{it.price} 三叶草"
            if have:
                price = "已摆放" if it.id in placed else "已拥有"
            elif limited:
                price = "金球限定"
            note = it.description if furniture else it.hint
            tile = self.shop_tiles[it.id]
            tile.show_item(it.name, self._item_icon(it.image_rel), price, it.id == selected)
            tile.setToolTip(note)
            if it.id != selected:
                continue
            stock = "" if furniture else f"  ·  库存 {home_engine.bag_item_count(home,it) or 0}"
            self.shop_detail.setText(f"{it.name}{stock}\n{note}")
            affordable = clovers >= it.price
            self.shop_buy.setEnabled(have or limited or affordable)
            self.shop_buy.setText("去摆放" if have else "去福引" if limited else f"购买 · {it.price}" if affordable else f"还差 {it.price-clovers} 草")

    def _select_goods(self, iid):
        self._shop_selection[self._shop_subtab] = iid
        self._refresh_shop_view(self.runtime.home_state())
        self._sync_scroll_areas()

    def _purchase_selected(self):
        key = self._shop_subtab
        item = next(i for i in self._goods[key] if i.id == self._shop_selection[key])
        if key != "furniture":
            self._on_buy_bag_item(item.id)
        elif item.id in self.runtime.home_state().get("owned_furniture", []):
            self._jump_to_decorate(item.slot)
        elif item.source == "lottery":
            self._set_shop_subtab("lottery")
        else:
            self._on_buy_furniture(item.id)

    def _set_bag_tab(self, key):
        self._bag_tab = key
        self._refresh_bag(self.runtime.home_state())
        self._sync_scroll_areas()

    def _unpack(self, key):
        if key == "snack":
            self._selected_snack = ""
        else:
            self._selected_charm = ""
        self._bag_tab = key
        self.refresh()

    def _pack_item(self, item):
        if not home_engine.bag_item_available(self.runtime.home_state(), item):
            if item.price and not item.lottery_only:
                self._shop_selection["bag" if item.slot_type == "snack" else "charm"] = item.id
                self._jump_to_shop_bag()
            else:
                self._show_toast(item.hint)
            return
        if item.slot_type == "snack":
            self._select_snack(item.id)
        else:
            self._select_charm(item.id)

    def _refresh_bag(self, home):
        cat = self.runtime.catalog()
        for key, items, buttons, selected in (
            ("snack", cat.snacks(), self._snack_btns, self._selected_snack),
            ("charm", cat.charms(), self._charm_btns, self._selected_charm),
        ):
            active = key == self._bag_tab
            self.bag_tabs[key].setChecked(active)
            item = cat.bag_item_by_id(selected)
            self.bag_slots[key].show_item(
                item.name if item else ("＋ 食物" if key == "snack" else "＋ 护身符"),
                self._item_icon(item.image_rel) if item else QIcon(),
                "点击取出" if item else ("请选择" if key == "snack" else "可选"),
            )
            grid = self.bag_grids[key]
            for i, it in enumerate(items):
                tile = buttons[it.id]
                if grid.indexOf(tile) < 0:
                    grid.addWidget(tile, i//3, i%3)
                tile.setVisible(active)
                if active:
                    count = home_engine.bag_item_count(home, it)
                    caption = "常备" if count is None else f"库存 ×{count}" if count else "去补货" if it.price else "福引限定"
                    tile.show_item(it.name, self._item_icon(it.image_rel), "✓ 已装入" if it.id == selected else caption, it.id == selected)
                    tile.setToolTip(it.hint)
        self.depart_btn.setEnabled(bool(self._selected_snack))
        self.set_bento_btn.setEnabled(bool(self._selected_snack))

    def _refresh_home_view(
        self, prefs: dict[str, Any], state: dict[str, Any], home: dict[str, Any]
    ) -> None:
        cat = self.runtime.catalog()

        # 若当前选中的消耗品已用完，自动回落到免费基础项
        cur_snack = cat.bag_item_by_id(self._selected_snack)
        if self._selected_snack and (cur_snack is None or not home_engine.bag_item_available(home, cur_snack)):
            self._selected_snack = "fish_biscuits"
        if self._selected_charm:
            cur_charm = cat.bag_item_by_id(self._selected_charm)
            if cur_charm is None or not home_engine.bag_item_available(home, cur_charm):
                self._selected_charm = "clover_bookmark"

        self._refresh_bag(home)

        hints = []
        snack = cat.bag_item_by_id(self._selected_snack)
        charm = cat.bag_item_by_id(self._selected_charm)
        if snack:
            hints.append(f"{snack.name}：{snack.hint}")
        if charm:
            hints.append(f"{charm.name}：{charm.hint}")
        self.bag_hint_label.setText("  ".join(hints) if hints else "轻装出发，全凭缘分遇见小伙伴。")

        # 桌边留粮状态
        bento = home.get("table_bento") or {}
        if bool(bento.get("enabled", False)):
            bs = cat.bag_item_by_id(str(bento.get("snack_id", "")))
            bc = cat.bag_item_by_id(str(bento.get("charm_id", "")))
            parts = [bs.name if bs else "便当"]
            if bc:
                parts.append(bc.name)
            self.table_bento_status_lbl.setText(
                f"餐桌已留粮：{' + '.join(parts)}（行程 {bento.get('duration_min', 15)} 分钟）。小肥鱼在屋里逛够后会自己背着溜出去玩！"
            )
            self.clear_bento_btn.setEnabled(True)
        else:
            self.table_bento_status_lbl.setText(
                "当前餐桌空空，小肥鱼会安心宅家陪你。点击下方即可把上面选好的行囊留在小屋餐桌上。"
            )
            self.clear_bento_btn.setEnabled(False)

        # 目的地筛选与预览
        for key, btn in self._dest_filter_btns.items():
            btn.setChecked(key == self._dest_filter)

        while self.dest_grid.count():
            child = self.dest_grid.takeAt(0)
            widget = child.widget()
            if widget is not None:
                widget.hide()
                widget.setParent(None)
                widget.deleteLater()
        self._dest_tiles.clear()

        if self._dest_filter == "random":
            self._selected_target_id = ""
            self.dest_grid_holder.hide()
            self.change_cover_btn.hide()
            self.reset_cover_btn.hide()
            self.preview_banner.set_content(
                None,
                mystery=True,
                mystery_caption="随缘出发 · 让今天的行囊决定去串门、赶聚会还是围观趣事见证",
            )
            self.preview_title.setText("随缘出发（推荐）")
            self.preview_desc.setText(
                "背上零食和护身符自由溜达；想直奔单人串门、鲸鱼娘/AI 娘聚会、圈内趣事或明日方舟见证，点上方标签即可直选。"
            )
        else:
            self.dest_grid_holder.show()
            items = cat.by_kind(self._dest_filter)
            stamps = state.get("stamps") or {}
            if not any(item.id == self._selected_target_id for item in items):
                self._selected_target_id = items[0].id if items else ""
            for idx, dest in enumerate(items):
                visited = int((stamps.get(dest.id) or {}).get("count", 0) or 0) > 0
                img_path = self.runtime.resolve_destination_image(dest.id)
                tile = _DestTile(
                    dest.id,
                    dest.name,
                    dest.place,
                    img_path,
                    visited,
                    self.dest_grid_holder,
                )
                tile.set_selected(dest.id == self._selected_target_id)
                tile.clicked.connect(self._select_destination)
                self._dest_tiles[dest.id] = tile
                self.dest_grid.addWidget(tile, idx // 2, idx % 2)
            self._update_selected_dest_preview()

        # 时长与出发栏
        if not self.duration_spin.hasFocus() and self.duration_spin.value() <= 1:
            self.duration_spin.blockSignals(True)
            self.duration_spin.setValue(int(prefs["default_duration_min"]))
            self.duration_spin.blockSignals(False)
        elif self.duration_spin.property("initialized") is None:
            self.duration_spin.setProperty("initialized", True)
            self.duration_spin.blockSignals(True)
            self.duration_spin.setValue(int(prefs["default_duration_min"]))
            self.duration_spin.blockSignals(False)

        mins = self.duration_spin.value()
        for preset, btn in self._dur_btns.items():
            btn.setChecked(preset == mins)

        self.hide_pet_cb.blockSignals(True)
        self.hide_pet_cb.setChecked(bool(prefs["hide_pet_while_traveling"]))
        self.hide_pet_cb.blockSignals(False)

        eta = datetime.fromtimestamp(float(self.runtime.now())) + timedelta(minutes=mins)
        self.eta_label.setText(f"预计 {eta.strftime('%H:%M')} 寄回明信片")
        self.depart_btn.setEnabled(bool(prefs["enabled"]))

    def _update_selected_dest_preview(self) -> None:
        dest = self.runtime.catalog().destination_by_id(self._selected_target_id)
        if dest is None:
            return
        img_path = self.runtime.resolve_destination_image(dest.id)
        self.preview_banner.set_content(img_path, stamp_text=dest.stamp_title, mystery=False)
        kind_tag = engine.kind_badge(dest.kind)
        self.preview_title.setText(f"{dest.name} · {dest.place}（{kind_tag}）")
        self.preview_desc.setText(dest.tagline)
        self.change_cover_btn.show()
        self.reset_cover_btn.setVisible(self.runtime.store().has_custom_cover(dest.id))
        for did, tile in self._dest_tiles.items():
            tile.set_selected(did == dest.id)

    def _refresh_traveling_view(self, trip: dict[str, Any]) -> None:
        cat = self.runtime.catalog()
        dest = cat.destination_by_id(str(trip.get("dest_id", "")))
        mystery = bool(trip.get("mystery_target", False))
        now_ts = float(self.runtime.now())
        rem = engine.trip_remaining_seconds(trip, now_ts)
        prog = engine.trip_progress(trip, now_ts)
        pet_name = self.runtime.pet_name(self._slot)

        if mystery or dest is None:
            self.trip_banner.set_content(
                None,
                mystery=True,
                mystery_caption=f"{pet_name} 正在随缘旅途中 · 归来揭晓惊喜明信片",
            )
            self.trip_dest_label.setText(f"{pet_name} 正在路上四处张望…")
        else:
            img_path = self.runtime.resolve_destination_image(dest.id)
            self.trip_banner.set_content(img_path, stamp_text=dest.stamp_title, mystery=False)
            verb = engine.kind_verb(dest.kind)
            self.trip_dest_label.setText(f"{pet_name} · {verb}「{dest.name}」")

        self.trip_progress.setValue(int(round(prog * 1000)))
        self.trip_countdown.setText(engine.format_countdown(rem))
        bag_items = engine.resolve_bag_items(cat, trip.get("bag_ids") or ())
        bag_names = " + ".join(item.name for item in bag_items) if bag_items else "轻装出行"
        hide_tip = " · 已暂离桌面（召回即现身）" if trip.get("hide_pet") else ""
        self.trip_bag_label.setText(f"携带行囊：{bag_names}{hide_tip}")

    def _tick_countdown(self) -> None:
        trip = self.runtime.store().active_trip(self._slot)
        if trip is None:
            self._tick_timer.stop()
            self.refresh()
            return
        now_ts = float(self.runtime.now())
        rem = engine.trip_remaining_seconds(trip, now_ts)
        prog = engine.trip_progress(trip, now_ts)
        self.trip_countdown.setText(engine.format_countdown(rem))
        self.trip_progress.setValue(int(round(prog * 1000)))
        self.status_pill.setText(f"旅途中 {engine.format_countdown(rem)}")

    def _refresh_postcards_view(self, postcards: list[dict[str, Any]]) -> None:
        for key, btn in self._card_filter_btns.items():
            btn.setChecked(key == self._postcard_filter)

        if self._postcard_filter == "favorite":
            visible = [c for c in postcards if bool(c.get("favorite", False))]
        elif self._postcard_filter in catalog_mod.VALID_KINDS:
            visible = [c for c in postcards if c.get("kind") == self._postcard_filter]
        else:
            visible = list(postcards)

        self.cards_count_label.setText(f"共 {len(visible)} 张")

        while self.cards_layout.count():
            child = self.cards_layout.takeAt(0)
            widget = child.widget()
            if widget is not None:
                widget.hide()
                widget.setParent(None)
                widget.deleteLater()

        if not visible:
            empty_card = QFrame(self.cards_holder)
            empty_card.setObjectName("journalCard")
            el = QVBoxLayout(empty_card)
            el.setContentsMargins(18, 28, 18, 24)
            el.setSpacing(10)
            msg = QLabel(
                "还没有收到这一类明信片呢。\n给桌宠装上零食和护身符，派它去串门或看看远方吧！",
                empty_card,
            )
            msg.setObjectName("mutedText")
            msg.setAlignment(Qt.AlignmentFlag.AlignCenter)
            msg.setWordWrap(True)
            go_btn = QPushButton("去「出发」派它走一趟", empty_card)
            go_btn.setObjectName("primaryBtn")
            go_btn.clicked.connect(lambda _c=False: self.switch_tab(0))
            el.addWidget(msg)
            el.addWidget(go_btn, 0, Qt.AlignmentFlag.AlignCenter)
            self.cards_layout.addWidget(empty_card)
            self.cards_layout.addStretch(1)
            return

        for card in visible:
            self.cards_layout.addWidget(self._make_postcard_widget(card))
        self.cards_layout.addStretch(1)

    def _make_postcard_widget(self, card: dict[str, Any]) -> QFrame:
        frame = QFrame(self.cards_holder)
        frame.setObjectName("journalCard")
        layout = QVBoxLayout(frame)
        layout.setContentsMargins(12, 12, 12, 10)
        layout.setSpacing(8)

        dest_id = str(card.get("target_id", ""))
        img_path = self.runtime.resolve_destination_image(dest_id)
        banner = _CoverBanner(dark=self._dark, height=176, parent=frame)
        banner.set_content(
            img_path,
            stamp_text=str(card.get("stamp_title", "")),
            mystery=False,
        )
        layout.addWidget(banner)

        head = QHBoxLayout()
        head.setSpacing(6)
        title = QLabel(
            f"{card.get('target_name', '')} · {card.get('place', '')}", frame
        )
        title.setObjectName("sectionHeading")
        title.setWordWrap(True)
        head.addWidget(title, 1)

        card_kind = str(card.get("kind", "visit") or "visit")
        kind_lbl = QLabel(engine.kind_badge(card_kind), frame)
        kind_lbl.setObjectName(
            "accentTag" if card_kind in ("visit", "party") else "stampTag"
        )
        head.addWidget(kind_lbl, 0, Qt.AlignmentFlag.AlignTop)

        src_lbl = QLabel(
            "AI 现写" if card.get("source") == "llm" else "手账典藏", frame
        )
        src_lbl.setObjectName("mutedText")
        head.addWidget(src_lbl, 0, Qt.AlignmentFlag.AlignTop)
        layout.addLayout(head)

        body = QLabel(str(card.get("body", "")), frame)
        body.setObjectName("letterBody")
        body.setWordWrap(True)
        body.setTextFormat(Qt.TextFormat.PlainText)
        body.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
            | Qt.TextInteractionFlag.TextSelectableByKeyboard
        )
        layout.addWidget(body)

        souvenir_name = str(card.get("souvenir_name", "")).strip()
        if souvenir_name:
            souvenir_note = str(card.get("souvenir_note", "")).strip()
            strip = QLabel(
                f"带回伴手礼：{souvenir_name}"
                + (f" — {souvenir_note}" if souvenir_note else ""),
                frame,
            )
            strip.setObjectName("souvenirStrip")
            strip.setWordWrap(True)
            layout.addWidget(strip)

        created = str(card.get("created_at", ""))[:16].replace("-", "/")
        date_lbl = QLabel(f"{card.get('pet_name', '')} · {created}", frame)
        date_lbl.setObjectName("mutedText")
        date_lbl.setWordWrap(True)
        layout.addWidget(date_lbl)

        foot = QHBoxLayout()
        foot.setSpacing(4)
        card_id = str(card.get("id", ""))
        replay_btn = QPushButton("冒泡重温", frame)
        replay_btn.setObjectName("ghostBtn")
        replay_btn.setAccessibleName("发送到桌面气泡重温")
        replay_btn.clicked.connect(
            lambda _c=False, c=dict(card): self._replay_card(c)
        )

        copy_btn = QPushButton("复制", frame)
        copy_btn.setObjectName("ghostBtn")
        copy_btn.setAccessibleName("复制明信片文案")
        copy_btn.clicked.connect(
            lambda _c=False, txt=str(card.get("body", "")): self._copy_text(txt)
        )

        fav_on = bool(card.get("favorite", False))
        fav_btn = QPushButton("已收藏" if fav_on else "收藏", frame)
        fav_btn.setObjectName("ghostBtn")
        fav_btn.setAccessibleName("切换收藏状态")
        fav_btn.clicked.connect(
            lambda _c=False, cid=card_id: self._toggle_favorite(cid)
        )

        cur_wall = str(self.runtime.home_state().get("wall_postcard_id", "") or "")
        is_hung = bool(card_id and cur_wall == card_id)
        wall_btn = QPushButton("已挂墙 ✓" if is_hung else "挂墙上", frame)
        wall_btn.setObjectName("ghostBtn")
        wall_btn.setAccessibleName("将这张明信片挂到小屋墙面相框")
        wall_btn.clicked.connect(
            lambda _c=False, cid=card_id: self._on_set_wall_postcard(cid)
        )

        del_armed = self._delete_armed_id == card_id
        del_btn = QPushButton("确认删除" if del_armed else "删除", frame)
        del_btn.setObjectName("dangerGhostBtn")
        del_btn.setAccessibleName("删除明信片")
        del_btn.clicked.connect(
            lambda _c=False, cid=card_id: self._delete_card(cid)
        )

        for btn in (replay_btn, copy_btn, fav_btn, wall_btn):
            foot.addWidget(btn)
        foot.addStretch(1)
        foot.addWidget(del_btn)
        layout.addLayout(foot)
        return frame

    def _refresh_album_view(
        self, state: dict[str, Any], stats: dict[str, int], home: dict[str, Any]
    ) -> None:
        for key, btn in self._album_sub_btns.items():
            btn.blockSignals(True)
            btn.setChecked(key == self._album_subtab)
            btn.blockSignals(False)

        _clear_layout(self.album_layout)

        cat = self.runtime.catalog()
        if self._album_subtab == "titles":
            self._build_titles_album_section(cat, state, home)
            return
        if self._album_subtab == "pantry":
            self._build_pantry_album_section(cat, state, home)
            return

        stamps = state.get("stamps") or {}
        souvenirs = state.get("souvenirs") or {}

        # 总收集度卡片
        prog_card = QFrame(self.album_holder)
        prog_card.setObjectName("journalCard")
        pl = QVBoxLayout(prog_card)
        pl.setContentsMargins(12, 10, 12, 10)
        pl.setSpacing(6)
        summary = QLabel(
            f"单人串门 {stats['friends_visited']}/{stats['friends_total']} · "
            f"聚会组合 {stats['parties_visited']}/{stats['parties_total']} · "
            f"圈内趣事 {stats['anecdotes_seen']}/{stats['anecdotes_total']} · "
            f"方舟见证 {stats['witness_seen']}/{stats['witness_total']} · "
            f"伴手礼 {stats['souvenirs_owned']}/{stats['souvenirs_total']}",
            prog_card,
        )
        summary.setObjectName("sectionHeading")
        summary.setWordWrap(True)
        bar = QProgressBar(prog_card)
        bar.setObjectName("travelProgress")
        total_items = stats["all_total"]
        done_items = stats["all_visited"]
        bar.setRange(0, max(1, total_items))
        bar.setValue(done_items)
        bar.setTextVisible(False)
        pl.addWidget(summary)
        pl.addWidget(bar)
        self.album_layout.addWidget(prog_card)

        # 1) 10 位 AI 娘与梗伙伴（单人串门）
        f_head = QLabel(f"AI 娘与梗伙伴（{len(cat.friends())} 位）", self.album_holder)
        f_head.setObjectName("sectionHeading")
        self.album_layout.addWidget(f_head)

        f_grid_holder = QWidget(self.album_holder)
        f_grid = QGridLayout(f_grid_holder)
        f_grid.setContentsMargins(0, 0, 0, 0)
        f_grid.setSpacing(8)
        for idx, dest in enumerate(cat.friends()):
            count = int((stamps.get(dest.id) or {}).get("count", 0) or 0)
            tier, _lvl = engine.affinity_tier(count)
            card = QFrame(f_grid_holder)
            card.setObjectName("journalCard")
            cl = QVBoxLayout(card)
            cl.setContentsMargins(9, 9, 9, 9)
            cl.setSpacing(6)

            top = QHBoxLayout()
            top.setSpacing(8)
            thumb = _ThumbLabel(74, 42, card)
            thumb.set_image(self.runtime.resolve_destination_image(dest.id))
            top.addWidget(thumb)

            info = QVBoxLayout()
            info.setSpacing(2)
            name_lbl = QLabel(dest.name, card)
            name_lbl.setObjectName("sectionHeading")
            name_lbl.setWordWrap(True)
            tier_lbl = QLabel(f"{tier} · 拜访 {count} 次", card)
            tier_lbl.setObjectName("mutedText")
            tier_lbl.setWordWrap(True)
            info.addWidget(name_lbl)
            info.addWidget(tier_lbl)
            top.addLayout(info, 1)
            cl.addLayout(top)

            btns = QHBoxLayout()
            btns.setSpacing(2)
            go_btn = QPushButton("去串门", card)
            go_btn.setObjectName("secondaryBtn")
            go_btn.clicked.connect(
                lambda _c=False, did=dest.id: self._jump_to_destination(did, "visit")
            )
            visit_btn = QPushButton("邀进屋", card)
            visit_btn.setObjectName("ghostBtn")
            visit_btn.setToolTip("邀请她坐到小屋门口软垫上做客")
            visit_btn.clicked.connect(
                lambda _c=False, did=dest.id: self._invite_friend_to_room(did)
            )
            bubble_btn = QPushButton("冒泡", card)
            bubble_btn.setObjectName("ghostBtn")
            bubble_btn.setToolTip("请她在桌面气泡打个招呼")
            bubble_btn.clicked.connect(
                lambda _c=False, did=dest.id, n=dest.name: self._invite_friend_visit(did, n)
            )
            btns.addWidget(go_btn, 1)
            btns.addWidget(visit_btn)
            btns.addWidget(bubble_btn)
            cl.addLayout(btns)
            f_grid.addWidget(card, idx // 2, idx % 2)
        self.album_layout.addWidget(f_grid_holder)

        # 2) AI 娘聚会与鲸鱼娘组合
        p_head = QLabel(
            f"AI 娘聚会与鲸鱼娘组合（{len(cat.parties())} 场）", self.album_holder
        )
        p_head.setObjectName("sectionHeading")
        self.album_layout.addWidget(p_head)

        p_grid_holder = QWidget(self.album_holder)
        p_grid = QGridLayout(p_grid_holder)
        p_grid.setContentsMargins(0, 0, 0, 0)
        p_grid.setSpacing(8)
        for idx, dest in enumerate(cat.parties()):
            count = int((stamps.get(dest.id) or {}).get("count", 0) or 0)
            card = QFrame(p_grid_holder)
            card.setObjectName("journalCard")
            cl = QVBoxLayout(card)
            cl.setContentsMargins(9, 9, 9, 9)
            cl.setSpacing(6)

            top = QHBoxLayout()
            top.setSpacing(8)
            thumb = _ThumbLabel(74, 42, card)
            thumb.set_image(self.runtime.resolve_destination_image(dest.id))
            top.addWidget(thumb)

            info = QVBoxLayout()
            info.setSpacing(2)
            name_lbl = QLabel(dest.name, card)
            name_lbl.setObjectName("sectionHeading")
            name_lbl.setWordWrap(True)
            badge = QLabel(
                f"已参加 · {dest.stamp_title} ×{count}" if count > 0 else "待聚会",
                card,
            )
            badge.setObjectName("accentTag" if count > 0 else "mutedText")
            badge.setWordWrap(True)
            info.addWidget(name_lbl)
            info.addWidget(badge)
            top.addLayout(info, 1)
            cl.addLayout(top)

            btns = QHBoxLayout()
            btns.setSpacing(4)
            go_btn = QPushButton("参加聚会", card)
            go_btn.setObjectName("secondaryBtn")
            go_btn.clicked.connect(
                lambda _c=False, did=dest.id: self._jump_to_destination(did, "party")
            )
            visit_btn = QPushButton("请来串门", card)
            visit_btn.setObjectName("ghostBtn")
            visit_btn.clicked.connect(
                lambda _c=False, did=dest.id, n=dest.name: self._invite_friend_visit(did, n)
            )
            btns.addWidget(go_btn, 1)
            btns.addWidget(visit_btn)
            cl.addLayout(btns)
            p_grid.addWidget(card, idx // 2, idx % 2)
        self.album_layout.addWidget(p_grid_holder)

        # 3) AI 圈趣事与笑话见证
        a_head = QLabel(
            f"AI 圈趣事与笑话见证（{len(cat.anecdotes())} 篇）", self.album_holder
        )
        a_head.setObjectName("sectionHeading")
        self.album_layout.addWidget(a_head)

        a_grid_holder = QWidget(self.album_holder)
        a_grid = QGridLayout(a_grid_holder)
        a_grid.setContentsMargins(0, 0, 0, 0)
        a_grid.setSpacing(8)
        for idx, dest in enumerate(cat.anecdotes()):
            count = int((stamps.get(dest.id) or {}).get("count", 0) or 0)
            card = QFrame(a_grid_holder)
            card.setObjectName("journalCard")
            cl = QVBoxLayout(card)
            cl.setContentsMargins(9, 9, 9, 9)
            cl.setSpacing(6)

            top = QHBoxLayout()
            top.setSpacing(8)
            thumb = _ThumbLabel(74, 42, card)
            thumb.set_image(self.runtime.resolve_destination_image(dest.id))
            top.addWidget(thumb)

            info = QVBoxLayout()
            info.setSpacing(2)
            name_lbl = QLabel(dest.name, card)
            name_lbl.setObjectName("sectionHeading")
            name_lbl.setWordWrap(True)
            badge = QLabel(
                f"已吃瓜 · {dest.stamp_title} ×{count}" if count > 0 else "待围观",
                card,
            )
            badge.setObjectName("stampTag" if count > 0 else "mutedText")
            badge.setWordWrap(True)
            info.addWidget(name_lbl)
            info.addWidget(badge)
            top.addLayout(info, 1)
            cl.addLayout(top)

            go_btn = QPushButton("前往围观", card)
            go_btn.setObjectName("secondaryBtn")
            go_btn.clicked.connect(
                lambda _c=False, did=dest.id: self._jump_to_destination(did, "anecdote")
            )
            cl.addWidget(go_btn)
            a_grid.addWidget(card, idx // 2, idx % 2)
        self.album_layout.addWidget(a_grid_holder)

        # 4) 明日方舟旁观见证
        w_head = QLabel(
            f"明日方舟旁观见证（{len(cat.witnesses())} 篇）", self.album_holder
        )
        w_head.setObjectName("sectionHeading")
        self.album_layout.addWidget(w_head)

        w_grid_holder = QWidget(self.album_holder)
        w_grid = QGridLayout(w_grid_holder)
        w_grid.setContentsMargins(0, 0, 0, 0)
        w_grid.setSpacing(8)
        for idx, dest in enumerate(cat.witnesses()):
            count = int((stamps.get(dest.id) or {}).get("count", 0) or 0)
            card = QFrame(w_grid_holder)
            card.setObjectName("journalCard")
            cl = QVBoxLayout(card)
            cl.setContentsMargins(9, 9, 9, 9)
            cl.setSpacing(6)

            top = QHBoxLayout()
            top.setSpacing(8)
            thumb = _ThumbLabel(74, 42, card)
            thumb.set_image(self.runtime.resolve_destination_image(dest.id))
            top.addWidget(thumb)

            info = QVBoxLayout()
            info.setSpacing(2)
            name_lbl = QLabel(dest.name, card)
            name_lbl.setObjectName("sectionHeading")
            name_lbl.setWordWrap(True)
            badge = QLabel(
                f"已盖章 · {dest.stamp_title} ×{count}" if count > 0 else "待见证",
                card,
            )
            badge.setObjectName("stampTag" if count > 0 else "mutedText")
            badge.setWordWrap(True)
            info.addWidget(name_lbl)
            info.addWidget(badge)
            top.addLayout(info, 1)
            cl.addLayout(top)

            go_btn = QPushButton("前往见证", card)
            go_btn.setObjectName("secondaryBtn")
            go_btn.clicked.connect(
                lambda _c=False, did=dest.id: self._jump_to_destination(did, "witness")
            )
            cl.addWidget(go_btn)
            w_grid.addWidget(card, idx // 2, idx % 2)
        self.album_layout.addWidget(w_grid_holder)

        # 伴手礼陈列柜
        s_card = QFrame(self.album_holder)
        s_card.setObjectName("journalCard")
        sl = QVBoxLayout(s_card)
        sl.setContentsMargins(12, 10, 12, 10)
        sl.setSpacing(6)
        s_head = QLabel("已收集伴手礼", s_card)
        s_head.setObjectName("sectionHeading")
        sl.addWidget(s_head)
        owned_lines = []
        for dest in cat.destinations:
            cnt = int((souvenirs.get(dest.souvenir.id) or {}).get("count", 0) or 0)
            if cnt > 0:
                owned_lines.append(
                    f"• {dest.souvenir.name} ×{cnt}（来自 {dest.name}）— {dest.souvenir.note}"
                )
        s_body = QLabel(
            "\n".join(owned_lines)
            if owned_lines
            else "出发归来后会把沿途收集的纪念伴手礼陈列在这里。",
            s_card,
        )
        s_body.setObjectName("mutedText")
        s_body.setWordWrap(True)
        sl.addWidget(s_body)
        self.album_layout.addWidget(s_card)

        credit = QLabel(
            "二创形象灵感致敬 ZipZipPipe《大AI和小AI们》、这个刀子真甜及社区开源设定集（CC BY-NC-SA 非商业同人体验），可在「出发」页随时替换自定义封面。",
            self.album_holder,
        )
        credit.setObjectName("mutedText")
        credit.setWordWrap(True)
        self.album_layout.addWidget(credit)
        self.album_layout.addStretch(1)

    def _build_titles_album_section(
        self,
        cat: catalog_mod.TravelCatalog,
        state: dict[str, Any],
        home: dict[str, Any],
    ) -> None:
        unlocked = set(home.get("titles_unlocked") or [])
        equipped = str(home.get("equipped_title", "") or "")
        head = QLabel(
            f"旅途称号簿（已解锁 {len(unlocked)}/{len(cat.titles)}）",
            self.album_holder,
        )
        head.setObjectName("sectionHeading")
        self.album_layout.addWidget(head)

        grid_holder = QWidget(self.album_holder)
        grid = QGridLayout(grid_holder)
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setSpacing(8)
        for idx, tdef in enumerate(cat.titles):
            card = QFrame(grid_holder)
            card.setObjectName("journalCard")
            cl = QVBoxLayout(card)
            cl.setContentsMargins(10, 8, 10, 8)
            cl.setSpacing(5)

            is_unlocked = tdef.id in unlocked
            is_equipped = equipped == tdef.id
            cur_val = min(tdef.threshold, home_engine.title_progress(cat, state, tdef.rule))

            top = QHBoxLayout()
            nl = QLabel(tdef.name, card)
            nl.setObjectName("sectionHeading")
            nl.setWordWrap(True)
            tag = QLabel(
                "佩戴中" if is_equipped else ("已解锁" if is_unlocked else f"{cur_val}/{tdef.threshold}"),
                card,
            )
            tag.setObjectName("accentTag" if is_unlocked else "mutedText")
            top.addWidget(nl, 1)
            top.addWidget(tag, 0, Qt.AlignmentFlag.AlignTop)
            cl.addLayout(top)

            dl = QLabel(tdef.desc, card)
            dl.setObjectName("mutedText")
            dl.setWordWrap(True)
            cl.addWidget(dl)

            if tdef.bonus_hint:
                bl = QLabel(tdef.bonus_hint, card)
                bl.setObjectName("stampTag" if is_unlocked else "mutedText")
                bl.setWordWrap(True)
                cl.addWidget(bl)

            bar = QProgressBar(card)
            bar.setObjectName("travelProgress")
            bar.setRange(0, tdef.threshold)
            bar.setValue(cur_val)
            bar.setTextVisible(False)
            cl.addWidget(bar)

            if is_unlocked:
                act = QPushButton("取下称号" if is_equipped else "佩戴称号", card)
                act.setObjectName("secondaryBtn" if is_equipped else "primaryBtn")
                act.clicked.connect(
                    lambda _c=False, tid="" if is_equipped else tdef.id: self._on_equip_title(tid)
                )
                cl.addWidget(act)
            grid.addWidget(card, idx // 2, idx % 2)
        self.album_layout.addWidget(grid_holder)
        self.album_layout.addStretch(1)

    def _build_pantry_album_section(
        self,
        cat: catalog_mod.TravelCatalog,
        state: dict[str, Any],
        home: dict[str, Any],
    ) -> None:
        souvenirs = state.get("souvenirs") or {}
        pantry = home.get("pantry") or {}
        total_pantry = sum(int(v or 0) for v in pantry.values())
        head = QLabel(
            f"旅途特产柜（当前可招待库存 {total_pantry} 份 · 在小屋招待来访 AI 娘可换三叶草与抽奖券）",
            self.album_holder,
        )
        head.setObjectName("sectionHeading")
        head.setWordWrap(True)
        self.album_layout.addWidget(head)

        grid_holder = QWidget(self.album_holder)
        grid = QGridLayout(grid_holder)
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setSpacing(6)
        for idx, dest in enumerate(cat.destinations):
            sid = dest.souvenir.id
            ever_cnt = int((souvenirs.get(sid) or {}).get("count", 0) or 0)
            stock_cnt = int(pantry.get(sid, 0) or 0)
            card = QFrame(grid_holder)
            card.setObjectName("journalSubCard")
            cl = QVBoxLayout(card)
            cl.setContentsMargins(8, 7, 8, 7)
            cl.setSpacing(3)
            title = QLabel(
                dest.souvenir.name if ever_cnt > 0 else "？？？",
                card,
            )
            title.setObjectName("sectionHeading")
            title.setWordWrap(True)
            meta = QLabel(
                f"累计带回 ×{ever_cnt} · 可招待 ×{stock_cnt}"
                if ever_cnt > 0
                else f"来自「{dest.name}」",
                card,
            )
            meta.setObjectName("accentTag" if stock_cnt > 0 else "mutedText")
            meta.setWordWrap(True)
            cl.addWidget(title)
            cl.addWidget(meta)
            grid.addWidget(card, idx // 2, idx % 2)
        self.album_layout.addWidget(grid_holder)
        self.album_layout.addStretch(1)

    # ---------------------------------------------------------------- 交互回调

    def _toggle_day_night(self) -> None:
        if self._force_night is None:
            self._force_night = True
            self._show_toast("已切为夜间暖灯小屋预览。")
        elif self._force_night is True:
            self._force_night = False
            self._show_toast("已切为日间晨光小屋预览。")
        else:
            self._force_night = None
            self._show_toast("已恢复按本机时间自动切换日夜光影。")
        self.room_canvas.set_force_night(self._force_night)

    def _on_harvest_all_clicked(self) -> None:
        res = self.runtime.harvest_all_clovers()
        if res["harvested"] <= 0:
            self._show_toast("窗台三叶草正在慢慢发芽，过一会儿再来收吧～")
            return
        four_note = f"，居然收获了 {res['four_leaf']} 片✨金闪闪四叶草！" if res["four_leaf"] else "！"
        self._show_toast(
            f"一口气收割了 {res['harvested']} 丛三叶草（+{res['clovers']} 🍀）{four_note}"
        )

    def _on_canvas_clover_harvested(
        self, _slot_idx: int, is_four_leaf: bool, gain: int
    ) -> None:
        if is_four_leaf:
            self._show_toast(f"好运降临！摘到一片金闪闪四叶草（+{gain} 🍀 +1 护身符）！")
        else:
            self._show_toast(f"摘下三叶草 +{gain} 🍀")

    def _on_canvas_pet_clicked(self, msg: str) -> None:
        if msg:
            self._show_toast(f"小肥鱼：{msg}")

    def _on_canvas_slot_clicked(self, slot_id: str) -> None:
        self._decorate_slot = slot_id
        self._decorate_open = True
        self.refresh()

    def _on_canvas_visitor_clicked(self, _friend_id: str) -> None:
        self._visitor_drawer_open = True
        self._show_toast("在下方挑选特产招待来访伙伴吧！")

    def _on_canvas_wall_clicked(self) -> None:
        self._wall_picker_open = not self._wall_picker_open
        self.refresh()

    def _toggle_decorate_drawer(self) -> None:
        self._decorate_open = not self._decorate_open
        if self._decorate_open:
            self._wall_picker_open = False
        self.refresh()

    def _select_decorate_slot(self, slot_id: str) -> None:
        self._decorate_slot = slot_id
        self.refresh()

    def _toggle_wall_picker(self) -> None:
        self._wall_picker_open = not self._wall_picker_open
        if self._wall_picker_open:
            self._decorate_open = False
        self.refresh()

    def _on_home_visitor_btn(self) -> None:
        home = self.runtime.home_state()
        if isinstance(home.get("visitor"), dict):
            self._show_toast("伙伴正在门口软垫上等你用特产招待呢！")
            return
        _ok, msg, _v = self.runtime.invite_room_visitor()
        self._show_toast(msg)

    def _on_feed_visitor(self, souvenir_id: str) -> None:
        _ok, msg, _detail = self.runtime.feed_room_visitor(souvenir_id)
        self._show_toast(msg)

    def _on_equip_furniture(self, slot_id: str, item_id: str) -> None:
        ok, msg = self.runtime.equip_furniture(slot_id, item_id)
        self._show_toast(msg)
        if ok:
            self.room_canvas.nudge_pet_to_slot(slot_id)

    def _on_unequip_furniture(self, slot_id: str) -> None:
        _ok, msg = self.runtime.unequip_furniture(slot_id)
        self._show_toast(msg)

    def _on_set_wall_postcard(self, postcard_id: str) -> None:
        _ok, msg = self.runtime.set_wall_postcard(postcard_id)
        self._show_toast(msg)

    def _set_shop_subtab(self, key: str) -> None:
        self._shop_subtab = key
        self.pages.widget(2).verticalScrollBar().setValue(0)
        self._refresh_shop_view(self.runtime.home_state())
        self._sync_scroll_areas()

    def _on_buy_furniture(self, item_id: str) -> None:
        _ok, msg = self.runtime.buy_furniture(item_id)
        self._show_toast(msg)

    def _on_buy_bag_item(self, item_id: str) -> None:
        _ok, msg = self.runtime.buy_bag_item(item_id)
        self._show_toast(msg)

    def _on_spin_lottery_clicked(self) -> None:
        ok, msg, outcome = self.runtime.spin_lottery()
        if ok and outcome is not None:
            self._last_lottery_outcome = outcome
        self._show_toast(msg)
        self.refresh()

    def _item_icon(self, image_rel: str) -> QIcon:
        key = str(image_rel or "").strip()
        if not key:
            return QIcon()
        cached = self._icon_cache.get(key)
        if cached is not None:
            return cached
        path = self.runtime.resolve_resource_image(key)
        if path is not None and path.is_file():
            pm = QPixmap(str(path))
            if not pm.isNull():
                icon = QIcon(
                    pm.scaled(
                        112,
                        112,
                        Qt.AspectRatioMode.KeepAspectRatio,
                        Qt.TransformationMode.SmoothTransformation,
                    )
                )
                self._icon_cache[key] = icon
                return icon
        self._icon_cache[key] = QIcon()
        return QIcon()

    def set_dark_mode(self, dark: bool) -> None:
        self._dark = bool(dark)
        self.setStyleSheet(_dialog_qss(self._dark))
        self.room_canvas.set_dark(self._dark)
        self.refresh()

    def _jump_to_shop_bag(self) -> None:
        self._shop_subtab = "bag" if self._bag_tab == "snack" else "charm"
        self.pages.widget(2).verticalScrollBar().setValue(0)
        self.switch_tab(2)
        self.refresh()

    def _jump_to_decorate(self, slot_id: str) -> None:
        self._decorate_slot = slot_id
        self._decorate_open = True
        self._wall_picker_open = False
        self.switch_tab(0)
        self.refresh()

    def _on_save_table_bento(self) -> None:
        _ok, msg = self.runtime.save_table_bento(
            enabled=True,
            snack_id=self._selected_snack,
            charm_id=self._selected_charm,
            duration_min=self.duration_spin.value(),
        )
        self._show_toast(msg)

    def _on_clear_table_bento(self) -> None:
        _ok, msg = self.runtime.save_table_bento(
            enabled=False,
            snack_id=self._selected_snack,
            charm_id=self._selected_charm,
            duration_min=self.duration_spin.value(),
        )
        self._show_toast(msg)

    def _set_album_subtab(self, key: str) -> None:
        self._album_subtab = key
        self.refresh()

    def _on_equip_title(self, title_id: str) -> None:
        _ok, msg = self.runtime.equip_title(title_id)
        self._show_toast(msg)

    def _invite_friend_to_room(self, friend_id: str) -> None:
        ok, msg, _v = self.runtime.invite_room_visitor(friend_id)
        self._show_toast(msg)
        if ok:
            self.switch_tab(0)

    def _select_snack(self, item_id: str) -> None:
        self._selected_snack = item_id
        self._bag_tab = "snack"
        self.refresh()

    def _select_charm(self, item_id: str) -> None:
        self._selected_charm = item_id
        self._bag_tab = "charm"
        self.refresh()

    def _randomize_bag(self) -> None:
        cat = self.runtime.catalog()
        home = self.runtime.home_state()
        avail_snacks = [
            item for item in cat.snacks() if home_engine.bag_item_available(home, item)
        ]
        if avail_snacks:
            self._selected_snack = self.runtime.rng.choice(avail_snacks).id
        avail_charms = [
            item.id
            for item in cat.charms()
            if home_engine.bag_item_available(home, item)
        ] + [""]
        self._selected_charm = self.runtime.rng.choice(avail_charms)
        self._show_toast("已随缘打好行囊，准备出发吧！")
        self.refresh()

    def _set_dest_filter(self, key: str) -> None:
        self._dest_filter = key
        if key == "random":
            self._selected_target_id = ""
        self.refresh()

    def _select_destination(self, dest_id: str) -> None:
        self._selected_target_id = dest_id
        self._update_selected_dest_preview()

    def _jump_to_destination(self, dest_id: str, kind: str) -> None:
        self._dest_filter = kind
        self._selected_target_id = dest_id
        self.switch_tab(1)
        self.refresh()

    def _set_duration(self, minutes: int) -> None:
        self.duration_spin.setValue(int(minutes))

    def _on_duration_spin_changed(self, minutes: int) -> None:
        for preset, btn in self._dur_btns.items():
            btn.setChecked(preset == minutes)
        eta = datetime.fromtimestamp(float(self.runtime.now())) + timedelta(minutes=minutes)
        self.eta_label.setText(f"预计 {eta.strftime('%H:%M')} 寄回明信片")

    def _on_hide_toggled(self, checked: bool) -> None:
        prefs = self.runtime.preferences()
        prefs["hide_pet_while_traveling"] = bool(checked)
        self.runtime.apply_preferences(prefs, persist=True)

    def _on_depart_clicked(self) -> None:
        bag = [item for item in (self._selected_snack, self._selected_charm) if item]
        target = "" if self._dest_filter == "random" else self._selected_target_id
        ok, msg = self.runtime.depart(
            self._slot,
            target_id=target,
            bag_ids=bag,
            duration_minutes=self.duration_spin.value(),
            hide_pet=self.hide_pet_cb.isChecked(),
        )
        self._show_toast(msg)
        if ok:
            self.refresh()

    def _on_recall_clicked(self) -> None:
        ok, msg = self.runtime.recall(self._slot)
        self._show_toast(msg)
        if ok and self.runtime.store().active_trip(self._slot) is None:
            self.switch_tab(3)
            self.refresh()

    def _on_cancel_trip_clicked(self) -> None:
        _ok, msg = self.runtime.cancel_trip(self._slot)
        self._show_toast(msg)
        self.refresh()

    def _pick_custom_cover(self) -> None:
        if not self._selected_target_id:
            return
        file_path, _ = QFileDialog.getOpenFileName(
            self,
            "选择自定义封面图片",
            "",
            "图片文件 (*.png *.jpg *.jpeg *.webp *.bmp)",
        )
        if not file_path:
            return
        try:
            self.runtime.store().save_custom_cover(self._selected_target_id, file_path)
            self._show_toast("已保存自定义封面。")
            self.refresh()
        except (OSError, ValueError) as exc:
            self._show_toast(f"替换封面失败：{exc}")

    def _reset_custom_cover(self) -> None:
        if not self._selected_target_id:
            return
        self.runtime.store().clear_custom_cover(self._selected_target_id)
        self._show_toast("已恢复默认随包插画。")
        self.refresh()

    def _set_postcard_filter(self, key: str) -> None:
        self._postcard_filter = key
        self._delete_armed_id = ""
        self.refresh()

    def _replay_card(self, card: dict[str, Any]) -> None:
        if self.runtime.replay_postcard_bubble(card, slot=self._slot):
            self._show_toast("已将明信片发送到桌面气泡。")
        else:
            self._show_toast("当前处于免打扰或无法显示气泡。")

    def _copy_text(self, text: str) -> None:
        app = QApplication.instance()
        if app is not None and app.clipboard() is not None:
            app.clipboard().setText(text)
            self._show_toast("已复制明信片正文。")

    def _toggle_favorite(self, card_id: str) -> None:
        state = self.runtime.store().toggle_favorite(card_id)
        if state is not None:
            self._show_toast("已加入收藏。" if state else "已取消收藏。")
            self.refresh()

    def _delete_card(self, card_id: str) -> None:
        if self._delete_armed_id != card_id:
            self._delete_armed_id = card_id
            self._show_toast("再次点击「确认删除」以移除这张明信片。")
            self.refresh()
            return
        self._delete_armed_id = ""
        if self.runtime.store().delete_postcard(card_id):
            self._show_toast("已删除该明信片。")
            self.refresh()

    def _invite_friend_visit(self, friend_id: str, name: str) -> None:
        if self.runtime.trigger_friend_visit(friend_id, slot=self._slot, manual=True):
            self._show_toast(f"{name} 刚来桌面气泡跟你打了个招呼！")
        else:
            self._show_toast("当前处于免打扰或桌宠不可展示，未能显示回访气泡。")
