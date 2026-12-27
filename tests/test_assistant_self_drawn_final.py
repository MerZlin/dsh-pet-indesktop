# -*- coding: utf-8 -*-
"""Astra UI 终审 F9/F6 自绘回归：生效令牌、热替换、单一图标写口与焦点对比度。"""
from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

pytest.importorskip("PySide6")

from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtGui import QColor, QImage, QPixmap  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QApplication, QPushButton, QWidget  # noqa: E402

from pet.assistant import chrome, context_ring, harness_session, mode_chip, theme  # noqa: E402
from tests.test_assistant_self_drawn_theme import (  # noqa: E402
    DARK,
    _close_colour,
    _icon_ink,
)

app = QApplication.instance() or QApplication([])


def _cfg(tmp_path, payload=None):
    config = SimpleNamespace(path=tmp_path / "config.json")
    if payload is not None:
        path = theme.user_theme_path(config)
        path.write_text(json.dumps(payload), encoding="utf-8")
    return config


def _write_atomic(path: Path, payload) -> None:
    scratch = path.with_suffix(".tmp")
    scratch.write_text(json.dumps(payload), encoding="utf-8")
    scratch.replace(path)


def _pump() -> None:
    for _ in range(4):
        app.processEvents()


def _render_into(widget: QWidget, background: str) -> QImage:
    image = QImage(widget.size(), QImage.Format.Format_ARGB32)
    image.fill(QColor(background))
    widget.render(image)
    return image


def _border_colours(image: QImage) -> list[str]:
    middle = image.width() // 2
    return [image.pixelColor(x, 0).name().upper()
            for x in range(middle - 4, middle + 5)]


def _ring_host(tmp_path, payload=None):
    config = _cfg(tmp_path, payload)
    host = QWidget()
    host.config = config
    host.resize(160, 60)
    before = QPushButton("before", host)
    before.setGeometry(8, 16, 40, 24)
    ring = context_ring.ContextRingButton(host)
    ring.move(96, 16)
    ring.set_composition(context_ring.ContextComposition(
        system=5000, tools=2000, history=3000, tail=2000,
        estimated=False, measured=12345, window=128000))
    ring.show()
    host.show()
    host.activateWindow()
    _pump()
    before.setFocus(Qt.FocusReason.TabFocusReason)
    _pump()
    return host, ring, before, config


# ---------------------------------------------------------------- F9 主题令牌
def test_theme_tokens_never_serve_stale_same_signature_snapshot(tmp_path):
    config = _cfg(tmp_path)
    path = theme.user_theme_path(config)
    first = json.dumps({"INK_MUTED": "#111111"})
    second = json.dumps({"INK_MUTED": "#222222"})
    assert len(first) == len(second)
    path.write_text(first, encoding="utf-8")
    stamp = path.stat()

    assert chrome.theme_tokens(config)["INK_MUTED"].upper() == "#111111"
    host = QWidget()
    host.config = config
    chevron = chrome.Chevron(16, host)
    chevron.show()
    _pump()
    before = _render_into(chevron, theme.SURFACE)
    assert any(before.pixelColor(x, y).name().upper() == "#111111"
               for y in range(before.height()) for x in range(before.width()))

    path.write_text(second, encoding="utf-8")
    os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    theme.reset_cached_stylesheets()

    tokens = chrome.theme_tokens(config)
    assert tokens["INK_MUTED"].upper() == "#222222"
    assert theme.stylesheet_values(config)["INK_MUTED"].upper() == "#222222"
    assert "#222222" in theme.stylesheet(config)
    after = _render_into(chevron, theme.SURFACE)
    assert any(after.pixelColor(x, y).name().upper() == "#222222"
               for y in range(after.height()) for x in range(after.width()))
    chevron.close()
    chevron.deleteLater()
    host.close()
    host.deleteLater()
    _pump()


# ---------------------------------------------------------------- F9 盾标单一写口
class _ChipHost(mode_chip.ModeChipMixin):
    def __init__(self, config, mode):
        self.config = config
        self._mode = mode
        self.exec_trust_badge = QPushButton()
        self.exec_trust_badge.setObjectName("assistantExecTrustBadge")

    def current_mode(self):
        return self._mode


def test_permission_badge_fallback_uses_effective_dark_tokens(tmp_path):
    config = _cfg(tmp_path, DARK)
    host = _ChipHost(config, harness_session.EXEC_TIER_WORKSPACE)
    try:
        host.refresh_mode_chip()
        badge = host.exec_trust_badge
        assert badge.property("wide") is False
        tokens = chrome.theme_tokens(config)
        expected = chrome.readable_hex(
            "INK_MUTED", chrome.token_colour("SURFACE", tokens), tokens=tokens,
            minimum=4.5, fallbacks=chrome.MUTED_FALLBACKS)
        ink = _icon_ink(badge.icon(), theme.BADGE_ICON)
        assert _close_colour(ink, expected), (ink, expected)
        assert not _close_colour(ink, theme.INK_MUTED), "暗色仍写亮色常量"
        assert theme.contrast_ratio(ink, DARK["SURFACE"]) >= 4.5
    finally:
        host.exec_trust_badge.deleteLater()
        _pump()

    wide_host = _ChipHost(config, harness_session.EXEC_TIER_HOST_AUTO)
    try:
        wide_host.refresh_mode_chip()
        badge = wide_host.exec_trust_badge
        assert badge.property("wide") is True
        tokens = chrome.theme_tokens(config)
        expected = chrome.readable_hex(
            "WARN_TEXT", chrome.token_colour("WARN_BG", tokens), tokens=tokens,
            minimum=4.5, fallbacks=("WARN", "INK"))
        ink = _icon_ink(badge.icon(), theme.BADGE_ICON)
        assert _close_colour(ink, expected), (ink, expected)
        assert not _close_colour(ink, theme.WARN_TEXT), "暗色宽档仍写亮色常量"
        assert theme.contrast_ratio(ink, DARK["WARN_BG"]) >= 4.5
    finally:
        wide_host.exec_trust_badge.deleteLater()
        _pump()


def test_panel_permission_refresh_writes_badge_icon_once(tmp_path):
    from tests.test_assistant_panel import _panel, _pump_deferred

    panel, _service, cfg = _panel(tmp_path)
    panel.resize(940, 680)
    panel.show()
    _pump_deferred()
    try:
        theme_path = theme.user_theme_path(cfg)
        _write_atomic(theme_path, DARK)
        theme.reset_cached_stylesheets()
        panel._style()
        _pump()
        badge = panel.exec_trust_badge
        calls: list[str] = []
        original = badge.setIcon

        def record(icon):
            calls.append(_icon_ink(icon, theme.BADGE_ICON))
            original(icon)

        badge.setIcon = record
        try:
            panel.refresh_mode_chip()
            _pump()
        finally:
            badge.setIcon = original

        assert len(calls) == 1, f"盾标图标被写了 {len(calls)} 次：{calls}"
        tokens = chrome.theme_tokens(cfg)
        wide = bool(badge.property("wide"))
        if wide:
            expected = chrome.readable_hex(
                "WARN_TEXT", chrome.token_colour("WARN_BG", tokens), tokens=tokens,
                minimum=4.5, fallbacks=("WARN", "INK"))
        else:
            expected = chrome.readable_hex(
                "INK_MUTED", chrome.token_colour("SURFACE", tokens), tokens=tokens,
                minimum=4.5, fallbacks=chrome.MUTED_FALLBACKS)
        assert _close_colour(calls[0], expected), (calls[0], expected)
        assert _close_colour(_icon_ink(badge.icon(), theme.BADGE_ICON), expected)
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


# ---------------------------------------------------------------- F9 停止图标语义
def test_stop_icon_ink_is_neutral_at_rest_and_danger_on_failure(tmp_path):
    config = _cfg(tmp_path)
    rest = chrome.stop_icon_ink(config=config)
    failed = chrome.stop_icon_ink(config=config, failed=True)
    assert rest.upper() == theme.INK_MUTED.upper()
    assert rest.upper() != theme.FAIL.upper()
    assert failed.upper() == theme.FAIL.upper()
    assert theme.contrast_ratio(rest, theme.SURFACE) >= 4.5
    assert theme.contrast_ratio(failed, theme.SURFACE) >= 4.5

    theme.user_theme_path(config).write_text(json.dumps(DARK), encoding="utf-8")
    theme.reset_cached_stylesheets()
    dark_rest = chrome.stop_icon_ink(config=config)
    dark_failed = chrome.stop_icon_ink(config=config, failed=True)
    assert _close_colour(dark_rest, DARK["INK_MUTED"])
    assert _close_colour(dark_failed, DARK["FAIL_TEXT"])
    assert theme.contrast_ratio(dark_rest, DARK["SURFACE"]) >= 4.5


# ---------------------------------------------------------------- F6 圆环焦点/主题
def test_context_ring_focus_uses_effective_primary_and_meets_three_to_one(tmp_path):
    theme_path = theme.user_theme_path(_cfg(tmp_path))
    host, ring, before, _config = _ring_host(tmp_path)
    try:
        QTest.keyClick(before, Qt.Key.Key_Tab)
        _pump()
        assert ring.hasFocus(), "键盘 Tab 没有把焦点交给上下文环"

        default_focus = ring.focus_ring_color()
        assert _close_colour(default_focus, theme.PRIMARY.upper())
        assert theme.contrast_ratio(default_focus, theme.SURFACE) >= 3.0
        focused = _render_into(ring, theme.SURFACE)
        focused_border = _border_colours(focused)
        assert any(theme.contrast_ratio(color, theme.SURFACE) >= 3.0
                   for color in focused_border), focused_border

        ring.clearFocus()
        _pump()
        assert not ring.hasFocus()
        unfocused = _render_into(ring, theme.SURFACE)
        assert _border_colours(unfocused) != focused_border
        ring.setFocus(Qt.FocusReason.TabFocusReason)
        _pump()
        assert ring.hasFocus()

        _write_atomic(theme_path, DARK)
        theme.reset_cached_stylesheets()
        ring.update()
        _pump()
        dark_focus = ring.focus_ring_color()
        assert _close_colour(dark_focus, DARK["PRIMARY"]), dark_focus
        assert theme.contrast_ratio(dark_focus, DARK["SURFACE"]) >= 3.0
        dark_image = _render_into(ring, DARK["SURFACE"])
        dark_border = _border_colours(dark_image)
        assert dark_border != focused_border
        assert any(theme.contrast_ratio(color, DARK["SURFACE"]) >= 3.0
                   for color in dark_border), dark_border

        _write_atomic(theme_path, {})
        theme.reset_cached_stylesheets()
        ring.update()
        _pump()
        assert _close_colour(ring.focus_ring_color(), theme.PRIMARY.upper())
    finally:
        ring.close()
        before.close()
        host.close()
        host.deleteLater()
        _pump()


def test_context_ring_arc_track_and_marker_follow_effective_tokens(tmp_path):
    config = _cfg(tmp_path, DARK)
    host = QWidget()
    host.config = config
    ring = context_ring.ContextRingButton(host)
    try:
        measured = context_ring.ContextComposition(
            system=5000, tools=2000, history=3000, tail=2000,
            estimated=False, measured=12345, window=128000)
        ring.set_composition(measured)
        assert _close_colour(ring.arc_color(), DARK["PRIMARY"]), ring.arc_color()
        assert _close_colour(ring.track_color(), DARK["LINE"]), ring.track_color()
        ring.set_composition(context_ring.ContextComposition(
            system=5000, tools=2000, history=3000, tail=2000,
            estimated=True, window=128000))
        assert _close_colour(ring.arc_color(), DARK["INK_3"]), ring.arc_color()
        overflow = context_ring.ContextComposition(
            system=5000, tools=2000, history=130000, tail=2000,
            estimated=False, measured=141000, window=128000)
        ring.set_composition(overflow)
        assert _close_colour(ring.marker_color(), DARK["WARN_TEXT"]), ring.marker_color()
        assert theme.contrast_ratio(ring.marker_color(), DARK["SURFACE"]) >= 3.0
    finally:
        ring.deleteLater()
        host.deleteLater()
        _pump()
