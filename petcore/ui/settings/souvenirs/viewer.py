"""Modal, disposable inspector. The pose and input path are renderer-independent."""

from __future__ import annotations

import logging
from dataclasses import replace

from PySide6.QtCore import QElapsedTimer, Signal, Qt, QRectF, QTimer, QVariantAnimation, QEasingCurve
from PySide6.QtGui import QPainter, QShortcut
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QDialog,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from .art import Pose, backdrop, draw_item, reduced_motion

log = logging.getLogger(__name__)


class View(QWidget):
    def __init__(self, item, parent):
        super().__init__(parent)
        self.setMinimumSize(260, 180)
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setCursor(Qt.CursorShape.OpenHandCursor)
        self.setAccessibleDescription("拖动或用方向键旋转，滚轮或加减键缩放，双击或 Home 复位")
        self.drag = None
        self.animation = QVariantAnimation(self)
        self.animation.setEasingCurve(QEasingCurve.Type.InOutCubic)
        self.animation.setStartValue(0.0)
        self.animation.setEndValue(1.0)
        self.animation.valueChanged.connect(self._step)
        self.canvas = None
        self.foil = True
        self.auto_spin = False
        self.clock = QElapsedTimer()
        self.spin_timer = QTimer(self)
        self.spin_timer.setTimerType(Qt.TimerType.PreciseTimer)
        self.spin_timer.timeout.connect(self._spin)
        self.item = item
        self.reset()
        if QApplication.platformName() not in ("offscreen", "minimal"):
            try:
                from .gl import Canvas

                self.canvas = Canvas(self)
                self.canvas.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
                self.canvas.failed.connect(self.fallback, Qt.ConnectionType.QueuedConnection)
            except (ImportError, RuntimeError, OSError):
                log.warning("OpenGL unavailable for souvenirs", exc_info=True)

    def showEvent(self, event):
        super().showEvent(event)
        self._sync_spin()
        if self.canvas is not None:
            QTimer.singleShot(0, self, self._check_context)

    def hideEvent(self, event):
        self.spin_timer.stop()
        super().hideEvent(event)

    def set_auto_spin(self, enabled):
        self.auto_spin = enabled
        self._sync_spin()

    def _sync_spin(self):
        if self.auto_spin and self.isVisible() and not self.window().isMinimized():
            self.clock.start()
            self.spin_timer.start(16 if self.canvas is not None else 40)
        else:
            self.spin_timer.stop()

    def _spin(self):
        # Use elapsed time so the turntable keeps its speed on slower renderers.
        elapsed = min(100, self.clock.restart())
        if self.drag is None and not self.moving:
            self.base = replace(self.base, yaw=(self.base.yaw + elapsed * 0.024) % 360)
            self._display(self.base)

    def set_foil(self, enabled):
        self.foil = enabled
        self._display(self.pose)

    def _check_context(self):
        if self.canvas is not None and not self.canvas.isValid():
            self.fallback()

    def fallback(self):
        if self.canvas is not None:
            canvas, self.canvas = self.canvas, None
            canvas.hide()
            canvas.cleanup()
            canvas.deleteLater()
            self._sync_spin()
            self.update()

    def resizeEvent(self, event):
        if self.canvas is not None:
            self.canvas.setGeometry(self.rect())
        super().resizeEvent(event)

    def frame_rect(self):
        return QRectF(self.rect()).adjusted(
            self.width() * 0.085, self.height() * 0.09, -self.width() * 0.085, -self.height() * 0.09
        )

    def paintEvent(self, event):
        if self.canvas is None:
            with QPainter(self) as p:
                backdrop(p, QRectF(self.rect()))
                draw_item(p, self.item, self.pose, self.frame_rect(), foil=self.foil)

    def _display(self, pose):
        self.pose = pose
        (self.canvas or self).update()

    @property
    def moving(self):
        return self.animation.state() == QVariantAnimation.State.Running

    def _step(self, t):
        a, b = self.start_pose, self.base
        self._display(
            Pose(
                a.yaw + (b.yaw - a.yaw) * t,
                a.pitch + (b.pitch - a.pitch) * t,
                a.roll + (b.roll - a.roll) * t,
                b.zoom,
            )
        )

    def _animate(self, target, duration):
        self.animation.stop()
        self.start_pose, self.base = self.pose, target
        if reduced_motion():
            self._display(target)
        else:
            self.animation.setDuration(duration)
            self.animation.start()

    def select(self, item):
        self.item = item
        self.setAccessibleName(item.name + " 3D 检视")
        self.reset()
        if not reduced_motion():
            self._display(replace(self.base, yaw=self.base.yaw - 19, pitch=11, roll=-4))
            self._animate(self.base, 620)
        self.setFocus()

    def reset(self):
        self.animation.stop()
        self.drag = None
        self.setCursor(Qt.CursorShape.OpenHandCursor)
        self.base = Pose.initial(self.item)
        self._display(self.base)

    def flip(self):
        self._animate(replace(self.base, yaw=self.base.yaw + 180), 380)

    def rotate(self):
        self._animate(replace(self.base, roll=self.base.roll + 90), 270)

    def tilt(self, dx, dy):
        self._animate(self.base.tilted(dx, dy), 180)

    def zoom(self, steps):
        self.animation.stop()
        self.base = replace(self.pose, zoom=min(3.0, max(0.45, self.pose.zoom * 1.12**steps)))
        self._display(self.base)

    def wheelEvent(self, event):
        self.zoom(event.angleDelta().y() / 120 or event.pixelDelta().y() / 80)
        event.accept()

    def mouseDoubleClickEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.reset()

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.animation.stop()
            self.drag = (event.position(), self.pose)
            self.setCursor(Qt.CursorShape.ClosedHandCursor)

    def mouseMoveEvent(self, event):
        if self.drag:
            origin, pose = self.drag
            delta = (event.position() - origin) * (360 / min(self.width(), self.height()))
            self.base = pose.tilted(delta.x(), delta.y())
            self._display(self.base)
        elif not self.auto_spin and not self.moving and not reduced_motion():
            x, y = event.position().toTuple()
            self._display(self.base.tilted(14 * (x / self.width() - 0.5), 14 * (y / self.height() - 0.5)))

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.drag = None
            self.setCursor(Qt.CursorShape.OpenHandCursor)

    def leaveEvent(self, event):
        if not self.drag and not self.moving:
            self._display(self.base)
        super().leaveEvent(event)


class Inspector(QDialog):
    title_changed = Signal()

    def __init__(self, items, index, parent):
        super().__init__(parent)
        self.setObjectName("souvenirInspector")
        self.setWindowTitle("纪念品检视")
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        available = self.screen().availableGeometry()
        self.resize(min(930, available.width() - 40), min(646, available.height() - 72))
        self.items = items
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.setSpacing(12)
        top, bottom = QHBoxLayout(), QHBoxLayout()
        self.title = QLabel(self)
        self.title.setObjectName("sectionTitle")
        self.title.setWordWrap(True)
        self.view = View(items[index], self)

        def button(row, name, label, callback, tip):
            btn = QPushButton(label, self)
            btn.setAutoDefault(False)
            btn.setObjectName(name)
            btn.setToolTip(tip)
            btn.setAccessibleName(tip)
            btn.clicked.connect(lambda: callback())
            row.addWidget(btn)

        button(top, "leaveSouvenir", "返回", self.reject, "返回陈列柜 (Esc)")
        top.addWidget(self.title, 1)
        button(top, "prevSouvenir", "上一件", lambda: self.select(self.index - 1), "检视上一件")
        button(top, "nextSouvenir", "下一件", lambda: self.select(self.index + 1), "检视下一件")
        layout.addLayout(top)
        layout.addWidget(self.view, 1)
        hint = QLabel("拖动旋转 · 滚轮缩放 · 双击复位", self)
        hint.setWordWrap(True)
        hint.setObjectName("settingHint")
        bottom.addWidget(hint, 1)
        self.spin_switch = QCheckBox("自动旋转", self)
        self.spin_switch.setObjectName("autoSpin")
        self.spin_switch.setAccessibleName("自动旋转纪念品")
        self.spin_switch.setToolTip("自动展示正反面，拖动时暂停")
        self.spin_switch.toggled.connect(self.view.set_auto_spin)
        bottom.addWidget(self.spin_switch)
        self.foil_switch = QCheckBox("镭射", self)
        self.foil_switch.setObjectName("showFoil")
        self.foil_switch.setAccessibleName("镭射与闪钻效果")
        self.foil_switch.setChecked(True)
        self.foil_switch.setToolTip("适用于双面镭射票和银葱双闪徽章")
        self.foil_switch.toggled.connect(self.view.set_foil)
        bottom.addWidget(self.foil_switch)
        bottom.addSpacing(12)
        flip, rotate = self.view.flip, self.view.rotate
        button(bottom, "flipSouvenir", "翻面  F", flip, "翻面 (F)")
        button(bottom, "rollSouvenir", "旋转  R", rotate, "顺时针旋转 90° (R)")
        button(bottom, "resetSouvenir", "复位", self.view.reset, "恢复初始视角 (Home)")
        layout.addLayout(bottom)
        for key, fn in (
            ("F", flip),
            ("R", rotate),
            ("Home", self.view.reset),
            ("+", lambda: self.view.zoom(1)),
            ("=", lambda: self.view.zoom(1)),
            ("-", lambda: self.view.zoom(-1)),
            ("Left", lambda: self.view.tilt(-12, 0)),
            ("Right", lambda: self.view.tilt(12, 0)),
            ("Up", lambda: self.view.tilt(0, -12)),
            ("Down", lambda: self.view.tilt(0, 12)),
        ):
            QShortcut(key, self).activated.connect(fn)
        self.select(index)

    def select(self, index):
        self.index = index % len(self.items)
        item = self.items[self.index]
        self.title.setText(
            f"{self.index + 1:02}  /  {len(self.items):02}     {item.name}    ·    {item.dimensions}"
        )
        self.foil_switch.setEnabled(item.model in ("foil", "dome"))
        self.view.select(item)
        self.title_changed.emit()

    def done(self, result):
        self.view.set_auto_spin(False)
        self.view.animation.stop()
        if self.view.canvas is not None:
            self.view.canvas.cleanup()
        super().done(result)
