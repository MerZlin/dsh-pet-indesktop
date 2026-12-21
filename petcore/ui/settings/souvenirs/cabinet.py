"""Two illuminated shelves. Only the four cached previews live in settings."""

from __future__ import annotations

import logging
from math import ceil

from PySide6.QtCore import QPointF, QRectF, QSize, Qt
from PySide6.QtGui import (
    QColor,
    QImageReader,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QRadialGradient,
)
from PySide6.QtWidgets import QAbstractButton, QGridLayout, QSizePolicy, QWidget

from ..base import register_search_terms
from ..style import is_dark
from .art import ROOT, Pose, backdrop, collection, draw_item, reduced_motion

log = logging.getLogger(__name__)
CENTER = Qt.AlignmentFlag.AlignCenter


def _shine(p, x, y, r):
    path = QPainterPath()
    path.moveTo(x, y - r)
    for dx, dy in ((r, 0), (0, r), (-r, 0), (0, -r)):
        path.quadTo(x, y, x + dx, y + dy)
    p.fillPath(path, QColor("#e1ca9e"))


class Exhibit(QAbstractButton):
    def __init__(self, item, parent):
        super().__init__(parent)
        self.item = item
        self.setText(item.name)
        self.setObjectName("souvenir_" + item.id)
        self.setAccessibleName(item.name)
        self.setAccessibleDescription(f"{item.dimensions}，按回车检视")
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.preview = None
        self.key = None
        self.thumb = QImageReader(str(ROOT / f"{item.id}-thumb.webp")).read()
        if self.thumb.isNull() or not all(
            item.path(k).is_file() for k in ("front", "back", "front_mask", "back_mask") if getattr(item, k)
        ):
            self.setEnabled(False)
            self.setAccessibleDescription("素材不可用")

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            self.click()
            event.accept()
        else:
            super().keyPressEvent(event)

    def enterEvent(self, event):
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event):
        self.update()
        super().leaveEvent(event)

    def _render(self, area, hover):
        dpr = self.devicePixelRatioF()
        key = (self.size(), dpr, hover, area.height())
        if self.key == key:
            return
        self.key = key
        pix = QPixmap(ceil(self.width() * dpr), ceil(self.height() * dpr))
        pix.setDevicePixelRatio(dpr)
        pix.fill(Qt.GlobalColor.transparent)
        item = self.item
        pose = Pose.initial(item)
        pose.pitch = -5
        pose.yaw += -7 if hover else 2
        pose.roll = (-3 if hover else -1) if item.model == "foil" else (3 if hover else -3)
        if item.model == "dome":
            pose.zoom = 0.82
        if hover:
            area.translate(0, -4)
        with QPainter(pix) as p:
            p.setRenderHint(QPainter.RenderHint.Antialiasing)
            size = pose.scale(item, area) / item.extent
            width, height = size * item.width, size * item.height
            p.save()
            p.translate(area.center() + QPointF(0, height / 2 + 4))
            p.scale(width * 0.68, 11)
            shadow = QRadialGradient(0, 0, 1)
            shadow.setColorAt(0, QColor(0, 4, 20, 190))
            shadow.setColorAt(1, QColor(0, 4, 20, 0))
            p.fillRect(QRectF(-1, -1, 2, 2), shadow)
            p.restore()
            draw_item(p, item, pose, area, self.thumb)
        self.preview = pix

    def paintEvent(self, event):
        with QPainter(self) as p:
            p.setRenderHint(QPainter.RenderHint.Antialiasing)
            hover = self.underMouse() and self.isEnabled()
            box = QRectF(self.rect()).adjusted(2, 2, -2, -2)
            if self.hasFocus() or hover:
                p.setPen(QPen(QColor("#75bbff") if self.hasFocus() else QColor(214, 229, 255, 80), 1.5))
                p.setBrush(QColor(200, 222, 255, 20 if self.isDown() else 10))
                p.drawRoundedRect(box, 10, 10)
            fm = p.fontMetrics()
            label = self.text() if self.isEnabled() else "素材不可用"
            lines = 2 if fm.horizontalAdvance(label) + 20 > self.width() else 1
            plate = QRectF(
                0,
                0,
                min(self.width() - 8, max(88, fm.horizontalAdvance(label) + 30)),
                fm.lineSpacing() * lines + 8,
            )
            plate.moveCenter(QPointF(box.center().x(), box.bottom() - plate.height() / 2 - 6))
            if self.isEnabled():
                self._render(box.adjusted(8, 12, -8, -plate.height() - 18), hover and not reduced_motion())
                p.drawPixmap(0, 0, self.preview)
            metal = QLinearGradient(plate.topLeft(), plate.bottomRight())
            for at, color in ((0, "#435476"), (0.46, "#273654"), (1, "#394a68")):
                metal.setColorAt(at, QColor(color))
            p.setBrush(metal)
            p.setPen(QPen(QColor(199, 218, 254, 95), 1))
            p.drawRoundedRect(plate, 4, 4)
            p.setPen(QColor("#f7f1dd"))
            p.drawText(plate.adjusted(3, 0, -3, 0), CENTER | Qt.TextFlag.TextWordWrap, label)


class Cabinet(QWidget):
    def __init__(self, parent, config):
        super().__init__(parent)
        self.config = config
        self.preferred_height = 512
        self.session = None
        self.selected_id = ""
        self.status = ""
        register_search_terms(self, "双面镭射票", "银葱双闪徽章", "小卡", "拍立得")
        self.buttons = []
        grid = QGridLayout(self)
        grid.setContentsMargins(12, 43, 12, 14)
        grid.setHorizontalSpacing(4)
        grid.setVerticalSpacing(16)
        grid.setRowStretch(0, 10)
        grid.setRowStretch(1, 11)
        for col in range(3):
            grid.setColumnStretch(col, 1)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)

    def fit_height(self, height):
        self.preferred_height = max(318, min(512, height - 193))
        self.updateGeometry()

    def sizeHint(self):
        return QSize(340, self.preferred_height)

    def minimumSizeHint(self):
        return QSize(280, 318 + max(0, self.fontMetrics().height() - 19) * 4)

    def showEvent(self, event):
        super().showEvent(event)
        if self.buttons:
            return
        grid = self.layout()
        try:
            items = collection()
        except (OSError, TypeError, ValueError):
            log.warning("Missing souvenir catalogue", exc_info=True)
            items = ()
        for i, item in enumerate(items):
            btn = Exhibit(item, self)
            btn.clicked.connect(lambda checked=False, button=btn: self.inspect(button))
            self.buttons.append(btn)
            grid.addWidget(btn, int(i > 0), max(0, i - 1), 1, 1 if i else 3)
            btn.show()

    @property
    def viewer_ready(self):
        return self.session is not None and self.session.ready and not self.session.closing

    def inspect(self, button):
        if self.session is not None:
            return
        from .session import Inspection

        self.status = "正在打开…"
        self.update()
        self.selected_id = button.item.id
        self.session = Inspection(self)
        self.session.selected.connect(self._selected)
        self.session.finished.connect(self._finished)
        self.session.start(self.selected_id, self.config.get("ui_font_size") or 13, is_dark())

    def _selected(self, item_id):
        self.selected_id = item_id
        self.status = "检视中"
        self.update()

    def _finished(self, ok):
        closing = self.session.closing
        self.session = None
        self.status = "" if ok else "检视失败，请重试"
        self.update()
        if self.isVisible() and not closing:
            for button in self.buttons:
                if button.item.id == self.selected_id:
                    button.setFocus(Qt.FocusReason.OtherFocusReason)
                    break

    def hideEvent(self, event):
        self.dispose()
        super().hideEvent(event)

    def dispose(self):
        if self.session is not None:
            self.session.stop()
        for btn in self.buttons:
            self.layout().removeWidget(btn)
            btn.hide()
            btn.preview = btn.thumb = None
            btn.setObjectName("")
            btn.deleteLater()
        self.buttons.clear()
        self.status = ""

    def paintEvent(self, event):
        with QPainter(self) as p:
            p.setRenderHint(QPainter.RenderHint.Antialiasing)
            rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
            path = QPainterPath()
            path.addRoundedRect(rect, 12, 12)
            p.setClipPath(path)
            backdrop(p, rect)
            p.setPen(QPen(QColor(170, 207, 255, 24), 1))
            for y in range(12, self.height(), 17):
                p.drawPoints([QPointF(x, y) for x in range(12, self.width(), 17)])
            p.setPen(QPen(QColor(197, 216, 250, 45), 1))
            p.drawRoundedRect(rect.adjusted(7, 7, -7, -7), 8, 8)
            _shine(p, 27, 26, 9)
            p.setPen(QColor("#f6e7c9"))
            p.drawText(
                QRectF(46, 10, self.width() - 140, 32),
                Qt.AlignmentFlag.AlignVCenter,
                "深深的纪念品" if self.buttons else "纪念品目录不可用",
            )
            count = sum(b.isEnabled() for b in self.buttons)
            p.drawText(
                QRectF(0, 10, self.width() - 24, 32),
                Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                self.status or f"{count:02}  /  {len(self.buttons):02}",
            )
            if not self.buttons:
                return
            y = self.buttons[0].geometry().bottom() + 8
            line = QLinearGradient(10, y, self.width() - 10, y)
            for at, color in ((0, "#334162"), (0.5, "#aca583"), (1, "#334162")):
                line.setColorAt(at, QColor(color))
            p.fillRect(QRectF(16, y, self.width() - 32, 1), line)
            _shine(p, self.width() / 2, y, 6)
