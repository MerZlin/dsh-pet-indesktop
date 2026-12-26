"""T — 助手共享色、真实焦点像素和动效中断。"""
from __future__ import annotations

import json
import re
from pathlib import Path
from types import SimpleNamespace

import pytest

pytest.importorskip("PySide6")
from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtGui import QColor  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import (  # noqa: E402
    QApplication, QFrame, QLabel, QLineEdit, QPushButton, QVBoxLayout,
)

from pet.assistant import motion, theme  # noqa: E402
from pet.assistant.status_glyph import STATE_WORDS, StatusGlyph  # noqa: E402

app = QApplication.instance() or QApplication([])


@pytest.fixture
def config(tmp_path):
    return SimpleNamespace(path=tmp_path / 'config.json')


@pytest.fixture
def host(config):
    surface = QFrame()
    surface.setObjectName('assistant-composer')
    surface.setStyleSheet(theme.stylesheet(config))
    QVBoxLayout(surface)
    yield surface
    surface.close()
    surface.deleteLater()


def test_templates_use_tokens_even_for_disabled_and_inverse_ink(config):
    template = Path(theme.__file__).with_name(theme.QSS_NAME).read_text(encoding='utf-8')
    body = re.sub(r'/\*.*?\*/', '', template, flags=re.S)
    assert not re.findall(r'#[a-f\d]{3,8}\b|rgba?\(|\b(?:white|black)\b', body, re.I)
    assert not re.findall(r'__\w+?__', theme.stylesheet(config))


def test_only_real_colour_slots_are_writable(config, caplog):
    payload = dict(INK='rgb(256, 0, 0)', PRIMARY='#abc', FIELD='#120011',
                   RADIUS_FIELD='#222222', TAG_RADIUS='#222222', INK_2='red; } QWidget {')
    theme.user_theme_path(config).write_text(json.dumps(payload), encoding='utf-8')
    assert theme.load_user_theme(config) == {'FIELD': '#120011'}
    assert all(name in caplog.text for name in payload if name != 'FIELD')
    assert all('RADIUS' not in name for name in theme.writable_tokens())


@pytest.mark.parametrize('name', ['rail-empty', 'inline-meta', 'empty-hint', 'rewind-notice',
                                  'activity-head-meta', 'subtask-state', 'background-state'])
def test_required_hints_and_counts_are_legible(host, name):
    label = QLabel('完成 2/3', host)
    label.setObjectName(f'assistant-{name}')
    label.ensurePolished()
    color = label.palette().windowText().color().name()
    for surface in (theme.PAPER, theme.SINK, theme.FIELD, theme.PRIMARY_SOFT):
        assert theme.contrast_ratio(color, surface) >= 4.5, (name, color, surface)


def _top(widget, y=0):
    image = widget.parentWidget().grab(widget.geometry()).toImage()
    # 避开小按钮居中的文字笔画和圆角，取边线/内侧的主色。
    from collections import Counter

    row = round(y * image.devicePixelRatio())
    colors = Counter(image.pixelColor(x, row).name()
                     for x in range(image.width() // 4, 3 * image.width() // 4))
    return colors.most_common(1)[0][0]


@pytest.mark.parametrize('name', ['session-search', 'send', 'migrate-preview', 'need-confirm-jump',
                                  'rewind', 'approval-view-changes', 'reconcile-confirm'])
def test_focused_control_under_pointer_has_distinct_edge(host, name):
    first = QPushButton('返回')
    button = QLineEdit() if name == 'session-search' else QPushButton('继续')
    button.setObjectName(f'assistant-{name}')
    host.layout().addWidget(first)
    host.layout().addWidget(button)
    host.show()
    host.activateWindow()
    first.setFocus()
    app.processEvents()
    QTest.mouseMove(button, button.rect().center())
    app.processEvents()
    before = button.geometry()
    QTest.keyClick(first, Qt.Key.Key_Tab)
    app.processEvents()
    assert button.hasFocus() and button.geometry() == before
    assert theme.contrast_ratio(_top(button), _top(button, 4)) >= 3, name


def test_hover_focus_and_current_are_separate(host):
    first = QPushButton('返回')
    button = QPushButton('记录')
    button.setObjectName('assistant-rail-tasklog')
    host.layout().addWidget(first)
    host.layout().addWidget(button)
    host.show()
    host.activateWindow()
    first.setFocus()
    app.processEvents()
    QTest.mouseMove(button, button.rect().center())
    app.processEvents()
    assert _top(button, 4) == theme.SURFACE_HOVER.lower()
    button.setProperty('active', True)
    button.style().unpolish(button)
    button.style().polish(button)
    QTest.keyClick(first, Qt.Key.Key_Tab)
    assert _top(button, 4) != theme.SURFACE_HOVER.lower()
    assert theme.contrast_ratio(_top(button), _top(button, 4)) >= 3
    QTest.keyClick(button, Qt.Key.Key_Backtab)
    assert first.hasFocus()
    assert _top(button, 4) == theme.PRIMARY_SOFT.lower()


def test_status_tracks_scoped_theme_and_state_changes(host, config):
    glyph = StatusGlyph('running', host)
    other = StatusGlyph('running')
    host.layout().addWidget(glyph)
    host.show()
    colors = dict(PRIMARY='#B2C6FF', SUCCESS='#82DEB0', INLINE_FAILURE='#FF9A91',
                  FIELD='#222736', INK_3='#C4CCDC')
    theme.user_theme_path(config).write_text(json.dumps(colors), encoding='utf-8')
    host.setStyleSheet(theme.stylesheet(config))
    for state, key in [('running', 'PRIMARY'), ('done', 'SUCCESS'), ('failed', 'INLINE_FAILURE'),
                       ('stopped', 'INK_3'), ('pending', 'INK_3')]:
        glyph.set_state(state)
        assert glyph.accessibleName() == STATE_WORDS[state]
        assert QColor(glyph.color()) == QColor(colors[key])
        assert theme.contrast_ratio(glyph.color(), colors['FIELD']) >= 3
        image = glyph.grab().toImage()
        assert any(image.pixelColor(x, y) == QColor(colors[key])
                   for x in range(image.width()) for y in range(image.height()))
    assert other.color() == theme.PRIMARY


@pytest.mark.parametrize('state', STATE_WORDS)
def test_glyph_ink_is_visible_on_washes(state):
    glyph = StatusGlyph(state)
    for surface in (theme.PAPER, theme.FIELD, theme.SINK, theme.PRIMARY_SOFT):
        assert theme.contrast_ratio(glyph.color(), surface) >= 3


@pytest.mark.parametrize('pulse', [0.0, 0.5, 1.0])
def test_running_outer_ring_survives_the_entire_pulse(host, pulse):
    glyph = StatusGlyph('running', host)
    host.layout().addWidget(glyph)
    glyph.set_pulse(pulse)
    host.show()
    image = glyph.grab().toImage()
    center = image.width() // 2
    assert max(theme.contrast_ratio(image.pixelColor(center, y).name(), theme.FIELD)
               for y in range(round(4 * image.devicePixelRatio()))) >= 3


@pytest.mark.parametrize('interrupt', ['reduce', 'hide', 'zero'])
def test_interrupted_fade_settles_immediately(host, monkeypatch, interrupt):
    monkeypatch.setattr(theme, 'system_animations_enabled', lambda: True)
    host.show()
    animation = motion.fade_in(host)
    assert animation and host.graphicsEffect() is not None
    if interrupt == 'hide':
        host.hide()
    if interrupt == 'reduce':
        monkeypatch.setattr(theme, 'system_animations_enabled', lambda: False)
    assert motion.fade_in(host, default_ms=0 if interrupt == 'zero' else None) is None
    assert host.graphicsEffect() is None
    assert host._motion_fade is None
    assert animation.state() == animation.State.Stopped
