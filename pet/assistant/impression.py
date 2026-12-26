# -*- coding: utf-8 -*-
"""印象工作台的静态纸面与事件光影。

光影只解释一次状态变化：开始工作、鱼群聚拢、交付或失败时局部亮起，
随后在同一位置散去。没有环境漂浮、持续时钟或跨表面的生成曲线。
"""

from __future__ import annotations

import math

from PySide6.QtCore import QElapsedTimer, QObject, QPointF, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QPainter, QPen, QRadialGradient
from PySide6.QtWidgets import QWidget

from . import theme
from .chrome import theme_tokens, token_colour, widget_config

IDLE = "idle"
THINKING = "thinking"
TOOL = "tool"
SCHOOL = "school"
SUCCESS = "success"
FAILURE = "failure"
STATES = frozenset({IDLE, THINKING, TOOL, SCHOOL, SUCCESS, FAILURE})
VARIANTS = frozenset({"canvas", "sigil", "ribbon", "brand", "banner"})
FRAME_INTERVAL_MS = 40
EVENT_DURATION_S = 0.72
STATIC_PHASE = 0.0


class ImpressionClock(QObject):
    """A bounded, GUI-thread event clock shared by a panel's impression surfaces."""

    ticked = Signal(float)
    stateChanged = Signal(str)

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._phase = STATIC_PHASE
        self._state = IDLE
        self._audience = 0
        self._paused = False
        self._active = False
        self._elapsed = QElapsedTimer()
        self._timer = QTimer(self)
        self._timer.setInterval(FRAME_INTERVAL_MS)
        self._timer.setTimerType(Qt.TimerType.CoarseTimer)
        self._timer.timeout.connect(self._on_timeout)

    def phase(self) -> float:
        return self._phase

    def static_phase(self) -> float:
        return STATIC_PHASE

    def state(self) -> str:
        return self._state

    def is_running(self) -> bool:
        return self._timer.isActive()

    def attach(self) -> None:
        self._audience += 1
        self.sync_motion()

    def detach(self) -> None:
        self._audience = max(0, self._audience - 1)
        self.sync_motion()

    def set_paused(self, paused: bool) -> None:
        paused = bool(paused)
        if paused == self._paused:
            return
        self._paused = paused
        self.sync_motion()

    def set_state(self, state: str) -> None:
        if state not in STATES:
            raise ValueError(f"unknown impression state: {state!r}")
        if state == self._state:
            return
        self._state = state
        self._active = state != IDLE
        self._phase = STATIC_PHASE
        self.stateChanged.emit(state)
        self.ticked.emit(self._phase)
        if self._active:
            self._elapsed.start()
        self.sync_motion()

    def note_status(self, text: str, kind: str = "", *, activity: str = THINKING) -> None:
        if not str(text):
            state = IDLE
        elif kind == "failed":
            state = FAILURE
        elif kind == "busy":
            state = activity if activity in {THINKING, TOOL, SCHOOL} else THINKING
        elif kind == "stopped":
            state = IDLE
        else:
            state = SUCCESS
        self.set_state(state)

    def sync_motion(self) -> None:
        allowed = theme.motion_ms(FRAME_INTERVAL_MS) > 0
        should_run = allowed and self._active and self._audience and not self._paused
        if should_run:
            if not self._timer.isActive():
                self._elapsed.start()
                self._timer.start()
            return
        self._timer.stop()
        if self._phase != STATIC_PHASE:
            self._phase = STATIC_PHASE
            self.ticked.emit(self._phase)

    def advance(self, seconds: float) -> None:
        if not self.is_running():
            return
        delta = max(0.0, min(0.12, float(seconds)))
        self._phase = min(1.0, self._phase + delta / EVENT_DURATION_S)
        self.ticked.emit(self._phase)
        if self._phase >= 1.0:
            self._active = False
            self._timer.stop()
            self._phase = STATIC_PHASE
            self.ticked.emit(self._phase)

    def _on_timeout(self) -> None:
        elapsed = self._elapsed.restart() / 1000.0 if self._elapsed.isValid() else 0.04
        self.advance(elapsed)
        self.sync_motion()


class ImpressionField(QWidget):
    """Mouse-transparent QPainter surface; visibility owns event-clock attendance."""

    def __init__(self, parent: QWidget | None = None, *, clock: ImpressionClock | None = None,
                 variant: str = "canvas") -> None:
        if variant not in VARIANTS:
            raise ValueError(f"unknown impression variant: {variant!r}")
        super().__init__(parent)
        self._variant = variant
        self._watching = False
        self._clock = clock if clock is not None else ImpressionClock(self)
        self._state = self._clock.state()
        self._phase = self._clock.phase()
        self._tokens = theme_tokens(widget_config(self))
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setObjectName(f"assistant-impression-{variant}")
        self._clock.ticked.connect(self._on_tick)
        self._clock.stateChanged.connect(self._on_state)
        self.destroyed.connect(self._clock.detach)

    def clock(self) -> ImpressionClock:
        return self._clock

    def state(self) -> str:
        return self._state

    def phase(self) -> float:
        return self._phase

    def set_clock(self, clock: ImpressionClock) -> None:
        if clock is self._clock:
            return
        self._unwatch()
        self._clock.ticked.disconnect(self._on_tick)
        self._clock.stateChanged.disconnect(self._on_state)
        self.destroyed.disconnect(self._clock.detach)
        self._clock = clock
        self._state = clock.state()
        self._phase = clock.phase()
        self._clock.ticked.connect(self._on_tick)
        self._clock.stateChanged.connect(self._on_state)
        self.destroyed.connect(self._clock.detach)
        if self.isVisible():
            self._watch()
        self.update()

    def _watch(self) -> None:
        if not self._watching:
            self._watching = True
            self._clock.attach()

    def _unwatch(self) -> None:
        if self._watching:
            self._watching = False
            self._clock.detach()

    def _on_tick(self, phase: float) -> None:
        self._phase = phase
        self.update()

    def _on_state(self, state: str) -> None:
        self._state = state
        self.update()

    def showEvent(self, event) -> None:  # noqa: N802 - Qt API
        self._tokens = theme_tokens(widget_config(self))
        super().showEvent(event)
        if self.isVisible():
            self._watch()

    def hideEvent(self, event) -> None:  # noqa: N802 - Qt API
        self._unwatch()
        super().hideEvent(event)

    def event(self, event) -> bool:  # noqa: N802 - Qt API
        if event.type() == event.Type.ShowToParent and self.isVisible():
            self._watch()
        elif event.type() == event.Type.HideToParent:
            self._unwatch()
        elif event.type() in {event.Type.StyleChange, event.Type.ApplicationPaletteChange}:
            self._tokens = theme_tokens(widget_config(self))
        return super().event(event)

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt API
        with QPainter(self) as painter:
            paint_impression(
                painter, QRectF(self.rect()), state=self._state, phase=self._phase,
                variant=self._variant, tokens=self._tokens)


def _alpha(colour: QColor, alpha: int) -> QColor:
    result = QColor(colour)
    result.setAlpha(max(0, min(255, int(alpha))))
    return result


def _wash(painter: QPainter, rect: QRectF, colour: QColor, alpha: int) -> None:
    gradient = QRadialGradient(rect.center(), max(rect.width(), rect.height()) / 2.0)
    gradient.setColorAt(0.0, _alpha(colour, alpha))
    gradient.setColorAt(0.58, _alpha(colour, round(alpha * 0.42)))
    gradient.setColorAt(1.0, _alpha(colour, 0))
    painter.fillRect(rect, gradient)


def _status_mark(painter: QPainter, rect: QRectF, state: str,
                 tokens: dict[str, str]) -> None:
    if state not in {SUCCESS, FAILURE}:
        return
    accent = token_colour("SUCCESS" if state == SUCCESS else "DANGER", tokens)
    centre = QPointF(rect.center().x(), rect.center().y())
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    if state == SUCCESS:
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(accent)
        painter.drawEllipse(centre, 3.0, 3.0)
        return
    painter.setPen(QPen(accent, 1.6, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
    painter.drawLine(centre + QPointF(-4, -4), centre + QPointF(4, 4))
    painter.drawLine(centre + QPointF(-4, 4), centre + QPointF(4, -4))


def paint_impression(painter: QPainter, rect: QRectF, *, state: str,
                     phase: float, variant: str, tokens=None) -> None:
    """Paint one quiet static frame plus the optional local event lift."""
    if state not in STATES or variant not in VARIANTS or rect.isEmpty():
        return
    values = dict(theme.TOKENS if tokens is None else tokens)
    pulse = math.sin(math.pi * max(0.0, min(1.0, phase)))
    painter.save()
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    painter.setClipRect(rect)
    paper = token_colour("PAPER", values)
    water = token_colour("WATER", values)
    gilt = token_colour("GILT", values)
    if variant == "canvas":
        painter.fillRect(rect, paper)
        _wash(painter, QRectF(rect.left() - rect.width() * 0.14,
                              rect.top() - rect.height() * 0.18,
                              rect.width() * 0.62, rect.height() * 0.72), water, 18)
        _wash(painter, QRectF(rect.right() - rect.width() * 0.48,
                              rect.bottom() - rect.height() * 0.52,
                              rect.width() * 0.56, rect.height() * 0.62), gilt, 14)
        grain = token_colour("INK", values)
        painter.setPen(Qt.PenStyle.NoPen)
        for index in range(72):
            x = ((index * 83 + 29) % 997) / 997.0
            y = ((index * 47 + 17) % 991) / 991.0
            painter.setBrush(_alpha(grain, 4 + index % 3))
            painter.drawEllipse(QPointF(rect.left() + x * rect.width(),
                                        rect.top() + y * rect.height()), 0.45, 0.45)
    elif variant == "brand":
        painter.fillRect(rect, token_colour("NAVY", values))
        _wash(painter, QRectF(rect.left() - rect.width() * 0.4,
                              rect.bottom() - rect.height() * 0.56,
                              rect.width() * 1.5, rect.height() * 0.72),
              token_colour("NAVY_MUTED", values), 25)
    elif variant == "banner":
        _wash(painter, QRectF(rect.right() - rect.width() * 0.54, rect.top(),
                              rect.width() * 0.58, rect.height()), water, 15 + 10 * pulse)
    elif variant == "sigil":
        left = rect.left() + rect.width() * 0.08
        top = rect.top() + rect.height() * (0.30 - 0.025 * pulse)
        first = QRectF(left, top, rect.width() * 0.70, rect.height() * 0.36)
        second = QRectF(left + rect.width() * 0.18, top + rect.height() * 0.22,
                        rect.width() * 0.70, rect.height() * 0.36)
        _wash(painter, first, water, 52 + 26 * pulse)
        _wash(painter, second, gilt, 38 + 16 * pulse)
        painter.setPen(QPen(_alpha(water, 100 + 70 * pulse), 1.2,
                            Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        painter.drawLine(QPointF(left + rect.width() * 0.08, rect.center().y()),
                         QPointF(left + rect.width() * (0.46 + 0.10 * pulse), rect.center().y()))
        _status_mark(painter, rect, state, values)
    elif variant == "ribbon":
        centre = rect.center()
        _wash(painter, QRectF(centre.x() - rect.width() * 0.42,
                              centre.y() - rect.height() * 1.8,
                              rect.width() * 0.84, rect.height() * 3.6),
              water if state != FAILURE else token_colour("DANGER", values), 24 + 52 * pulse)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(_alpha(water, 100 + 90 * pulse))
        painter.drawEllipse(centre, 2.0 + pulse, 2.0 + pulse)
    painter.restore()


__all__ = [
    "FAILURE", "FRAME_INTERVAL_MS", "IDLE", "SCHOOL", "SUCCESS", "THINKING", "TOOL",
    "ImpressionClock", "ImpressionField", "paint_impression",
]
