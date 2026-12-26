"""无边框圆角外壳的离屏缓存阴影：只在尺寸/比例停手后重算，不在 live 控件上挂阴影特效。

做法与生产 `panel._shell_shadow_pixmap` 同源：`QGraphicsScene` 只在离屏渲染一次
「圆角填充 + QGraphicsDropShadowEffect」成 `QImage`，再贴回主窗 `paintEvent`。
子控件重绘（光标、hover、流式文本）绝不触发阴影模糊重算。
"""

from __future__ import annotations

from PySide6.QtCore import QObject, QRect, QRectF, QSize, Qt, QTimer
from PySide6.QtGui import QColor, QImage, QPainter, QPainterPath, QPixmap
from PySide6.QtWidgets import QGraphicsDropShadowEffect, QGraphicsPixmapItem, QGraphicsScene

SHELL_MARGIN = 12
SHELL_RADIUS = 14.0
SHELL_SHADOW_BLUR = 22.0
SHELL_SHADOW_DY = 3.0
SHELL_SHADOW_RGBA = (28, 48, 100, 44)
SHELL_SETTLE_MS = 120


def build_shell_shadow_pixmap(size: QSize, ratio: float = 1.0,
                              radius: float = SHELL_RADIUS, margin: int = SHELL_MARGIN) -> QPixmap:
    scale = max(0.5, float(ratio))
    w = max(1, int(round(size.width() * scale)))
    h = max(1, int(round(size.height() * scale)))
    pad = max(1, int(round(margin * scale)))
    rad = float(radius) * scale

    card = QPixmap(w, h)
    card.fill(Qt.GlobalColor.transparent)
    p = QPainter(card)
    p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(QColor("#FFFFFF"))
    path = QPainterPath()
    path.addRoundedRect(0.0, 0.0, float(w), float(h), rad, rad)
    p.drawPath(path)
    p.end()

    item = QGraphicsPixmapItem(card)
    effect = QGraphicsDropShadowEffect()
    effect.setBlurRadius(SHELL_SHADOW_BLUR * scale)
    effect.setOffset(0.0, SHELL_SHADOW_DY * scale)
    r, g, b, a = SHELL_SHADOW_RGBA
    effect.setColor(QColor(r, g, b, a))
    item.setGraphicsEffect(effect)
    scene = QGraphicsScene()
    scene.addItem(item)

    image = QImage(w + pad * 2, h + pad * 2, QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(0x00000000)
    painter = QPainter(image)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    scene.render(painter, QRectF(0, 0, w + pad * 2, h + pad * 2), QRectF(-pad, -pad, w + pad * 2, h + pad * 2))
    painter.end()
    out = QPixmap.fromImage(image)
    out.setDevicePixelRatio(scale)
    return out


class ShellShadowCache(QObject):
    """主窗持有的一份阴影缓存：拖拽缩放时先用旧图顶帧，停手 120ms 后精确重算。"""

    def __init__(self, window, parent=None):
        super().__init__(parent or window)
        self._window = window
        self._cached: tuple[QSize, float, QPixmap] | None = None
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setInterval(SHELL_SETTLE_MS)
        self._timer.timeout.connect(self._settle_now)

    def invalidate(self):
        if self._window.isMaximized() or self._window.isFullScreen():
            return
        self._timer.start()

    def reset(self):
        self._cached = None
        self._timer.stop()
        self._window.update()

    def _settle_now(self):
        self._cached = None
        if self._window.isVisible():
            self._window.update()

    def draw(self, painter: QPainter, shell_rect: QRect):
        if shell_rect.width() <= 0 or shell_rect.height() <= 0:
            return
        size = shell_rect.size()
        ratio = max(0.5, float(self._window.devicePixelRatioF()))
        cached = self._cached
        if cached is None:
            self._cached = (size, ratio, build_shell_shadow_pixmap(size, ratio))
            cached = self._cached
        elif cached[0] != size or abs(cached[1] - ratio) > 1e-6:
            self._timer.start()

        _, _, pm = cached
        target = QRect(shell_rect.left() - SHELL_MARGIN, shell_rect.top() - SHELL_MARGIN,
                       shell_rect.width() + 2 * SHELL_MARGIN, shell_rect.height() + 2 * SHELL_MARGIN)
        painter.drawPixmap(target, pm)
