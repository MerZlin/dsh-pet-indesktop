# -*- coding: utf-8 -*-
"""印象工作台：事件驱动的局部光影、暖白画布与可执行空态。"""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402

pytest.importorskip("PySide6")

from PySide6.QtWidgets import QApplication  # noqa: E402

from pet.assistant import theme  # noqa: E402
from pet.assistant.impression import (  # noqa: E402
    IDLE,
    SUCCESS,
    TOOL,
    ImpressionClock,
    ImpressionField,
)
from tests.test_assistant_panel import _pump_deferred  # noqa: E402

app = QApplication.instance() or QApplication([])


def _pump(count: int = 4) -> None:
    for _ in range(count):
        app.processEvents()


def test_idle_has_no_ambient_clock_and_an_event_settles_automatically(monkeypatch):
    monkeypatch.setattr(theme, "system_animations_enabled", lambda: True)
    clock = ImpressionClock()
    field = ImpressionField(clock=clock, variant="canvas")
    try:
        field.show()
        _pump()
        assert clock.state() == IDLE
        assert not clock.is_running()
        clock.set_state(TOOL)
        assert clock.is_running()
        for _ in range(20):
            clock.advance(0.06)
        assert not clock.is_running()
        assert clock.phase() == clock.static_phase()
        assert field.state() == TOOL
    finally:
        field.deleteLater()
        clock.deleteLater()
        _pump()


def test_reduced_motion_keeps_the_new_state_without_animating(monkeypatch):
    monkeypatch.setattr(theme, "system_animations_enabled", lambda: False)
    clock = ImpressionClock()
    field = ImpressionField(clock=clock, variant="ribbon")
    try:
        field.show()
        clock.set_state(SUCCESS)
        _pump()
        assert clock.state() == SUCCESS
        assert field.state() == SUCCESS
        assert not clock.is_running()
        assert clock.phase() == clock.static_phase()
    finally:
        field.deleteLater()
        clock.deleteLater()
        _pump()
