# -*- coding: utf-8 -*-
"""C1/P 自绘主题残留：chrome / sidebar / panel 的命名色改读当前生效令牌。

覆盖三件事：默认暖主题外观不变；暗色用户主题下自绘文字/图标满足对比门槛；
theme.json 热替换后按钮图标、侧栏条目与状态图形随屏刷新。
"""
from __future__ import annotations

import ast
import json
import time
from collections import Counter
from pathlib import Path
from types import SimpleNamespace

import pytest

pytest.importorskip("PySide6")

from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtGui import QColor, QImage, QPalette, QPixmap  # noqa: E402
from PySide6.QtWidgets import QApplication, QFrame, QListWidget, QListWidgetItem  # noqa: E402

from pet.assistant import chrome, sidebar, theme  # noqa: E402
from pet.assistant import panel as panel_mod  # noqa: E402
from tests.test_assistant_panel import _panel, _pump_deferred  # noqa: E402

app = QApplication.instance() or QApplication([])

DARK = dict(
    SURFACE="#191E29", SURFACE_PAGE="#191E29", CANVAS="#1B212D", SINK="#1B212D",
    FIELD="#151B26", SURFACE_HOVER="#202534", SURFACE_SELECTED="#293345",
    PRIMARY_SOFT="#313F59", PRIMARY="#738AC8", PRIMARY_DEEP="#788FCA",
    INK="#FAFAFC", INK_2="#DEE2ED", INK_3="#BFCBE2", INK_MUTED="#BFCBE2",
    INLINE_META="#BFCBE2", INLINE_INK="#FAFAFC", INLINE_MUTED="#BFCBE2",
    INLINE_FAILURE="#FFAEA8", SUCCESS="#89DCB1", FAIL_TEXT="#FFAEA8",
    WARN_TEXT="#FFD58C", WARN_BG="#493923", BORDER="#505A6B",
    BORDER_STRONG="#74859A", LINE="#505A6B", LINE_STRONG="#74859A",
    HOVER="rgba(177, 199, 255, 0.08)",
)


def _cfg(tmp_path, payload=None):
    config = SimpleNamespace(path=tmp_path / "config.json")
    if payload is not None:
        theme.user_theme_path(config).write_text(
            json.dumps(payload), encoding="utf-8")
    return config


def _close_colour(first: str, second: str, tolerance: int = 2) -> bool:
    left = [int(first[index:index + 2], 16) for index in (1, 3, 5)]
    right = [int(second[index:index + 2], 16) for index in (1, 3, 5)]
    return all(abs(a - b) <= tolerance for a, b in zip(left, right))


def _icon_ink(icon, size):
    image = icon.pixmap(size, size).toImage()
    peak = 0
    counts: Counter = Counter()
    for y in range(image.height()):
        for x in range(image.width()):
            color = image.pixelColor(x, y)
            alpha = color.alpha()
            if alpha <= 0:
                continue
            key = color.name().upper()
            if alpha > peak:
                peak, counts = alpha, Counter({key: 1})
            elif alpha == peak:
                counts[key] += 1
    assert counts, "图标没有画出任何像素"
    return counts.most_common(1)[0][0]


def _write_theme_atomically(path: Path, payload) -> None:
    scratch = path.with_suffix(".tmp")
    scratch.write_text(payload if isinstance(payload, str) else json.dumps(payload),
                       encoding="utf-8")
    for attempt in range(50):
        try:
            scratch.replace(path)
            return
        except PermissionError:
            if attempt == 49:
                raise
            time.sleep(0.02)


def _wait_until(predicate, budget=5.0):
    deadline = time.time() + budget
    while time.time() < deadline:
        app.processEvents()
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


def _show_sidebar(tmp_path, payload=None):
    config = _cfg(tmp_path, payload)
    rail = sidebar.AssistantSidebar(config=config)
    rail.setStyleSheet(theme.stylesheet(config))
    rail.resize(ideal_width := rail.width(), 420)
    rail.show()
    app.processEvents()
    assert ideal_width == sidebar.SIDEBAR_WIDTH == 64
    return rail, config


def _rail_image(tmp_path, payload=None):
    config = _cfg(tmp_path, payload)
    view = QListWidget()
    view.setObjectName("assistant-session-list")
    view.setItemDelegate(chrome.RailItemDelegate(view, config=config))
    view.setStyleSheet(theme.stylesheet(config))
    view.resize(240, 160)
    header = QListWidgetItem("今天")
    header.setData(chrome.GROUP_ROLE, "今天")
    header.setFlags(Qt.ItemFlag.NoItemFlags)
    view.addItem(header)
    first = QListWidgetItem("第一条会话")
    view.addItem(first)
    second = QListWidgetItem("第二条会话")
    view.addItem(second)
    view.show()
    app.processEvents()
    view.setCurrentItem(second)
    app.processEvents()
    image = view.viewport().grab().toImage()
    colors = {image.pixelColor(x, y).name().upper()
              for x in range(image.width()) for y in range(image.height())}
    view.close()
    view.deleteLater()
    app.processEvents()
    return colors, config


@pytest.mark.parametrize("label,payload,new_expected,entry_expected", [
    ("default", None, theme.PRIMARY_DEEP.upper(), theme.INK_MUTED.upper()),
    ("dark", DARK, DARK["PRIMARY_DEEP"].upper(), DARK["INK_MUTED"].upper()),
])
def test_sidebar_icons_read_current_tokens_and_keep_contrast(
        tmp_path, label, payload, new_expected, entry_expected):
    rail, config = _show_sidebar(tmp_path, payload)
    try:
        tokens = chrome.theme_tokens(config)
        new_ink = _icon_ink(rail.new_session_button.icon(), 14)
        entry_inks = [_icon_ink(rail.settings_button.icon(), sidebar.ENTRY_ICON),
                      _icon_ink(rail.task_log_button.icon(), sidebar.ENTRY_ICON)]
        search_ink = _icon_ink(rail.session_search.actions()[0].icon(), 14)
        assert _close_colour(new_ink, new_expected), (label, new_ink)
        for ink in entry_inks:
            assert _close_colour(ink, entry_expected), (label, ink)
        assert _close_colour(search_ink, entry_expected), (label, search_ink)
        assert theme.contrast_ratio(
            new_ink, chrome.token_hex("SURFACE_PAGE", tokens)) >= 4.5
        for ink in entry_inks:
            assert theme.contrast_ratio(
                ink, chrome.token_hex("CANVAS", tokens)) >= 4.5
        assert theme.contrast_ratio(
            search_ink, chrome.token_hex("SURFACE", tokens)) >= 4.5
        if label == "dark":
            assert theme.INK_MUTED.upper() not in {
                new_ink, search_ink, *entry_inks}
    finally:
        rail.close()
        rail.deleteLater()
        app.processEvents()


@pytest.mark.parametrize("label,payload", [("default", None), ("dark", DARK)])
def test_rail_rows_and_group_headers_paint_readable_effective_colours(
        tmp_path, label, payload):
    colors, config = _rail_image(tmp_path, payload)
    tokens = chrome.theme_tokens(config)
    canvas = chrome.token_colour("CANVAS", tokens)
    selected_bg = chrome.blend_colour(chrome.token_colour("PRIMARY_SOFT", tokens), canvas)
    row_ink = chrome.readable_hex(
        "INK_MUTED", canvas, tokens=tokens, minimum=4.5,
        fallbacks=("INK_3", "INK_2", "INK"))
    selected_ink = chrome.readable_hex(
        "PRIMARY_DEEP", selected_bg, tokens=tokens, minimum=4.5,
        fallbacks=("INK", "INK_2", "INK_3"))
    assert row_ink in colors, (label, row_ink)
    assert selected_ink in colors, (label, selected_ink)
    assert chrome.token_hex("PRIMARY_SOFT", tokens) in colors, label
    assert theme.contrast_ratio(row_ink, canvas.name()) >= 4.5
    assert theme.contrast_ratio(selected_ink, selected_bg.name()) >= 4.5
    if label == "default":
        assert selected_ink == theme.PRIMARY_DEEP.upper()
        assert row_ink == theme.INK_MUTED.upper()
    else:
        assert theme.INK_MUTED.upper() not in colors, "暗色侧栏仍残留亮色常量"
        assert selected_ink != DARK["PRIMARY_DEEP"].upper(), (
            "暗色选中行 PRIMARY_DEEP 对 PRIMARY_SOFT 仅 3.31:1，应换可读令牌")


def test_status_dot_chevron_and_grip_use_effective_tokens(tmp_path):
    host = QFrame()
    config = _cfg(tmp_path, DARK)
    host.config = config
    dot = chrome.StatusDot(host)
    chevron = chrome.Chevron(16, host)
    grip = chrome.ResizeGrip(host)
    avatar = chrome.PetAvatar(16, host, config=config, source=QPixmap())
    host.resize(40, 40)
    host.show()
    app.processEvents()
    try:
        dot.set_kind("failed")
        assert dot.color() == DARK["FAIL_TEXT"].upper()
        assert theme.contrast_ratio(dot.color(), DARK["SURFACE"]) >= 3
        dot.set_kind("busy")
        assert dot.color() == DARK["PRIMARY"].upper()
        dot.set_kind("stopped")
        assert dot.color() == DARK["INK_MUTED"].upper()

        canvas = QColor(DARK["CANVAS"])
        for widget in (chevron, grip, avatar):
            image = QImage(widget.size(), QImage.Format.Format_ARGB32)
            image.fill(canvas)
            widget.render(image)
            pixels = {image.pixelColor(x, y).name().upper()
                      for x in range(image.width()) for y in range(image.height())}
            if widget is chevron:
                assert DARK["INK_MUTED"].upper() in pixels, pixels
                assert theme.INK_MUTED.upper() not in pixels
            elif widget is grip:
                assert max(theme.contrast_ratio(color, canvas.name())
                           for color in pixels) >= 3
            else:
                assert DARK["PRIMARY_SOFT"].upper() in pixels, pixels
    finally:
        for widget in (dot, chevron, grip, avatar, host):
            widget.close()
            widget.deleteLater()
        app.processEvents()


def test_hot_reload_refreshes_icons_paints_and_status_dot(tmp_path):
    panel, _service, cfg = _panel(tmp_path)
    panel.resize(940, 680)
    panel.show()
    app.processEvents()
    try:
        theme_path = theme.user_theme_path(cfg)
        assert _close_colour(_icon_ink(panel.sidebar.new_session_button.icon(), 14),
                             theme.PRIMARY_DEEP.upper())
        assert _close_colour(_icon_ink(panel.sidebar.settings_button.icon(),
                                       sidebar.ENTRY_ICON), theme.INK_MUTED.upper())
        panel.status_dot.set_kind("failed")
        assert panel.status_dot.color() == theme.FAIL.upper()

        _write_theme_atomically(theme_path, DARK)
        assert _wait_until(
            lambda: panel.styleSheet() == theme.stylesheet(cfg)
            and _close_colour(_icon_ink(panel.sidebar.new_session_button.icon(), 14),
                              DARK["PRIMARY_DEEP"].upper()))
        assert _close_colour(_icon_ink(panel.sidebar.settings_button.icon(),
                                       sidebar.ENTRY_ICON), DARK["INK_MUTED"].upper())
        assert _close_colour(_icon_ink(panel.sidebar.session_search.actions()[0].icon(),
                                       14), DARK["INK_MUTED"].upper())
        assert panel.status_dot.color() == DARK["FAIL_TEXT"].upper()
        icon_checks = [
            (panel.sidebar.new_session_button.icon(), 14, "SURFACE_PAGE"),
            (panel.sidebar.settings_button.icon(), sidebar.ENTRY_ICON, "CANVAS"),
            (panel.sidebar.task_log_button.icon(), sidebar.ENTRY_ICON, "CANVAS"),
            (panel.sidebar.session_search.actions()[0].icon(), 14, "SURFACE"),
            (panel.minimize_button.icon(), 14, "SURFACE"),
            (panel.close_button.icon(), 14, "SURFACE"),
            (panel.attach_button.icon(), 16, "FIELD"),
            (panel.send_button.icon(), 16, "PRIMARY"),
            (panel.stop_button.icon(), 16, "SURFACE"),
        ]
        for icon, size, surface in icon_checks:
            ink = _icon_ink(icon, size)
            assert theme.contrast_ratio(ink, DARK[surface]) >= 4.5, (surface, ink)

        # 主面板侧栏的条目也按新令牌绘制（同一份解析路径）。
        panel.session_list.clear()
        item = QListWidgetItem("核对交接文档")
        panel.session_list.addItem(item)
        panel.session_list.setCurrentItem(item)
        app.processEvents()
        rail_image = panel.session_list.viewport().grab().toImage()
        rail_colors = {rail_image.pixelColor(x, y).name().upper()
                       for x in range(rail_image.width())
                       for y in range(rail_image.height())}
        assert DARK["INK"].upper() in rail_colors, "暗色选中行文字未刷新到当前令牌"
        assert theme.INK_MUTED.upper() not in rail_colors

        _write_theme_atomically(theme_path, "{}")
        assert _wait_until(
            lambda: panel.styleSheet() == theme.stylesheet(cfg)
            and _close_colour(_icon_ink(panel.sidebar.new_session_button.icon(), 14),
                              theme.PRIMARY_DEEP.upper()))
        assert _close_colour(_icon_ink(panel.sidebar.settings_button.icon(),
                                       sidebar.ENTRY_ICON), theme.INK_MUTED.upper())
        assert panel.status_dot.color() == theme.FAIL.upper()
        panel.session_list.clear()
        item = QListWidgetItem("核对交接文档")
        panel.session_list.addItem(item)
        panel.session_list.setCurrentItem(item)
        app.processEvents()
        restored = panel.session_list.viewport().grab().toImage()
        restored_colors = {restored.pixelColor(x, y).name().upper()
                          for x in range(restored.width()) for y in range(restored.height())}
        assert theme.PRIMARY_DEEP.upper() in restored_colors, "恢复默认后选中行没有回到深主色"
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_rail_active_entry_keeps_readable_contrast_in_default_and_dark(tmp_path):
    panel, _service, cfg = _panel(tmp_path)
    panel.resize(940, 680)
    panel.show()
    _pump_deferred()
    try:
        panel.open_task_log()
        _pump_deferred()
        button = panel.sidebar.task_log_button
        assert button.property("active") is True and button.isVisibleTo(panel)

        def _colours():
            button.style().unpolish(button)
            button.style().polish(button)
            _pump_deferred()
            palette = button.palette()
            return (palette.color(QPalette.ColorRole.ButtonText).name().upper(),
                    palette.color(QPalette.ColorRole.Button).name().upper())

        foreground, background = _colours()
        assert background == theme.PRIMARY_SOFT.upper()
        assert theme.contrast_ratio(foreground, background) >= 4.5

        _write_theme_atomically(theme.user_theme_path(cfg), DARK)
        assert _wait_until(lambda: panel.styleSheet() == theme.stylesheet(cfg))
        foreground, background = _colours()
        assert background == DARK["PRIMARY_SOFT"].upper()
        assert foreground != DARK["PRIMARY_DEEP"].upper(), (
            "暗色当前页仍用 PRIMARY_DEEP 压 PRIMARY_SOFT（仅 3.31:1），应换可读令牌")
        assert theme.contrast_ratio(foreground, background) >= 4.5, (
            foreground, background, theme.contrast_ratio(foreground, background))
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_self_drawn_modules_do_not_read_light_theme_colour_constants():
    names = {
        "PAPER", "SINK", "FIELD", "LINE", "LINE_STRONG", "INK", "INK_2", "INK_3",
        "INK_4", "SURFACE", "SURFACE_PAGE", "SURFACE_HOVER", "SURFACE_SELECTED",
        "SURFACE_RULE", "WATER", "WATER_SOFT", "DANGER", "DANGER_SOFT", "WARN",
        "WARN_BG", "WARN_TEXT", "WARN_EDGE", "GILT", "CANVAS", "SIDEBAR",
        "SIDEBAR_SOFT", "PRIMARY", "PRIMARY_DEEP", "PRIMARY_SOFT", "INK_MUTED",
        "BORDER", "BORDER_SOFT", "BORDER_STRONG", "CARD_BORDER", "FAIL", "FAIL_BG",
        "FAIL_TEXT", "FAIL_EDGE", "SUCCESS", "SUCCESS_SOFT", "SUCCESS_EDGE",
        "SUCCESS_BG", "CODE_BG", "CODE_BORDER", "INLINE_ACTIVE",
        "INLINE_SUCCESS", "INLINE_FAILURE", "INLINE_WARNING", "INLINE_INK",
        "INLINE_MUTED", "INLINE_META", "INLINE_RULE", "INLINE_HOVER",
    }
    base = Path(panel_mod.__file__).parent
    offenders = []
    for filename in ("chrome.py", "sidebar.py", "panel.py"):
        tree = ast.parse((base / filename).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if (isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name)
                    and node.value.id == "theme" and node.attr in names):
                offenders.append(f"{filename}:{node.lineno} theme.{node.attr}")
    assert not offenders, offenders
