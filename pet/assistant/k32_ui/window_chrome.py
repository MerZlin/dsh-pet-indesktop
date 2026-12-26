# -*- coding: utf-8 -*-
"""无边框窗口的纯 Qt 边缘/角落拖拽改尺寸（8 个边缘 grip，不依赖 Win32 WS_THICKFRAME）。"""

from __future__ import annotations

from PySide6.QtCore import QPoint, QRect, Qt
from PySide6.QtGui import QGuiApplication, QMouseEvent
from PySide6.QtWidgets import QWidget

_GRIP_PX = 6

_EDGE_CURSORS = {
    "l": Qt.CursorShape.SizeHorCursor,
    "r": Qt.CursorShape.SizeHorCursor,
    "t": Qt.CursorShape.SizeVerCursor,
    "b": Qt.CursorShape.SizeVerCursor,
    "tl": Qt.CursorShape.SizeFDiagCursor,
    "br": Qt.CursorShape.SizeFDiagCursor,
    "tr": Qt.CursorShape.SizeBDiagCursor,
    "bl": Qt.CursorShape.SizeBDiagCursor,
}


class _EdgeGrip(QWidget):
    def __init__(self, controller: "FramelessEdgeResizer", edge: str, cursor: Qt.CursorShape):
        super().__init__(controller.window)
        self.setObjectName(f"edgeGrip_{edge}")
        self._controller = controller
        self.edge = edge
        self._dragging = False
        self._start_global = QPoint()
        self._start_geom = QRect()
        self.setCursor(cursor)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, False)

    def mousePressEvent(self, event: QMouseEvent):
        if event.button() == Qt.MouseButton.LeftButton and self._controller.can_resize():
            self._dragging = True
            self._start_global = event.globalPosition().toPoint()
            self._start_geom = self.window().geometry()
            self.grabMouse()
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent):
        if self._dragging and self._controller.can_resize():
            self._controller.apply_drag(self.edge, self._start_global, self._start_geom, event.globalPosition().toPoint())
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent):
        if self._dragging:
            self._dragging = False
            self.releaseMouse()
            event.accept()
            return
        super().mouseReleaseEvent(event)


class FramelessEdgeResizer:
    """Attach to a top-level window: installs 8 edge grips and keeps them aligned."""

    def __init__(self, window: QWidget, thickness: int = _GRIP_PX):
        self.window = window
        self.thickness = int(thickness)
        self.grips: dict[str, _EdgeGrip] = {}
        for edge, cursor in _EDGE_CURSORS.items():
            self.grips[edge] = _EdgeGrip(self, edge, cursor)
        self.sync()

    def can_resize(self) -> bool:
        return not self.window.isMaximized() and not self.window.isFullScreen()

    def sync(self):
        w, h, t = self.window.width(), self.window.height(), self.thickness
        if w <= 0 or h <= 0 or not self.can_resize():
            for g in self.grips.values():
                g.hide()
            return
        t = min(t, max(2, w // 6), max(2, h // 6))
        inset = max(0, int(getattr(self.window, "shell_inset", 0)))
        inset = min(inset, max(0, min(w, h) // 4))
        half = t // 2
        lx = max(0, min(w - t, inset - half))
        rx = max(0, min(w - t, w - inset - half))
        ty = max(0, min(h - t, inset - half))
        by = max(0, min(h - t, h - inset - half))
        span_h = max(0, h - 2 * inset)
        span_x = max(0, w - 2 * inset - 2 * t)
        geo = {
            "l": (lx, inset, t, span_h),
            "r": (rx, inset, t, span_h),
            "t": (inset + t, ty, span_x, t),
            "b": (inset + t, by, span_x, t),
            "tl": (lx, ty, t, t),
            "br": (rx, by, t, t),
            "tr": (rx, ty, t, t),
            "bl": (lx, by, t, t),
        }
        for key, rect_tuple in geo.items():
            g = self.grips[key]
            g.setGeometry(*rect_tuple)
            g.show()
            g.raise_()

    def apply_drag(self, edge: str, start_global: QPoint, start_geom: QRect, current: QPoint):
        win = self.window
        min_w = max(1, int(win.minimumWidth()))
        min_h = max(1, int(win.minimumHeight()))
        dx = current.x() - start_global.x()
        dy = current.y() - start_global.y()

        x, y, w, h = start_geom.left(), start_geom.top(), start_geom.width(), start_geom.height()
        if "l" in edge:
            right = x + w
            x = min(right - min_w, x + dx)
            w = right - x
        elif "r" in edge:
            w = max(min_w, w + dx)
        if "t" in edge:
            bottom = y + h
            y = min(bottom - min_h, y + dy)
            h = bottom - y
        elif "b" in edge:
            h = max(min_h, h + dy)

        screen = QGuiApplication.screenAt(current) or win.screen()
        if screen is not None and not ("l" in edge or "t" in edge):
            avail = screen.availableGeometry()
            w = min(w, max(min_w, avail.right() + 1 - x))
            h = min(h, max(min_h, avail.bottom() + 1 - y))
        win.setGeometry(x, y, w, h)
