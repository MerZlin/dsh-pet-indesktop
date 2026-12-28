# -*- coding: utf-8 -*-
"""UI 终审 F5/F6 回归：设置宿主热加载、配置根隔离与静态取色。

F5：已打开的 SettingsHost 与子页必须用同一 config 根和当前生效令牌；外层 QSS 与
设置局部 QSS 同步；无参样式表不得缓存跨配置根串色。
F6：MemoryList 正文/次行/只读、ModelList、活动卡自绘色与设置开关/下拉折角必须读
当前生效令牌；默认亮色外观不回归，暗色下文字对比度 >= 4.5。
"""
from __future__ import annotations

import ast
import json
import os
import time
from pathlib import Path
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402

pytest.importorskip("PySide6")

from PySide6.QtCore import QPoint, Qt  # noqa: E402
from PySide6.QtGui import QColor, QImage, QPalette  # noqa: E402
from PySide6.QtWidgets import QApplication, QFrame, QLabel, QWidget  # noqa: E402

from pet.assistant import memory_list, model_list, settings_visual, theme  # noqa: E402
from pet.assistant.activity_dock import ActivityHeader  # noqa: E402
from pet.assistant.settings_visual import SettingsToggle  # noqa: E402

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


def _atomic_write(path: Path, payload) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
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


def _wait_until(predicate, budget: float = 5.0) -> bool:
    deadline = time.time() + budget
    while time.time() < deadline:
        app.processEvents()
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


def _connection(models=None, extra_memory=None):
    from tests.test_assistant_ai_window_entry import FakeConnection

    base = FakeConnection()

    def handler(method, params):
        if (models is not None and method == "config.get"
                and params.get("namespace") == "harness.connections"):
            reply = base._default(method, params)
            reply["document"]["connections"][0]["models"] = [dict(item) for item in models]
            return reply
        if extra_memory and method == "memory.query":
            reply = base._default(method, params)
            scope = params.get("scope")
            reply["entries"] = list(reply.get("entries", [])) + [
                dict(entry) for entry in extra_memory if entry["scope"] == scope]
            return reply
        return base._default(method, params)

    return FakeConnection(handler)


def _close_panel(panel) -> None:
    panel.close()
    panel.deleteLater()
    for _ in range(3):
        app.processEvents()


def _label_colour(widget: QLabel) -> str:
    widget.ensurePolished()
    return widget.palette().color(QPalette.ColorRole.WindowText).name().upper()


def _button_colour(widget) -> str:
    widget.ensurePolished()
    return widget.palette().color(QPalette.ColorRole.ButtonText).name().upper()


def _group_background(group: QFrame) -> str:
    group.ensurePolished()
    window = group.window()
    origin = group.mapTo(window, QPoint(2, 2))
    return window.grab().toImage().pixelColor(origin).name().upper()


def _first_group(window):
    return next(group for group in window.model_page.groups if group.isVisible())


def _header_group(panel):
    host = panel.settings_host
    host.select("models")
    app.processEvents()
    return host, host.ai_window(), _first_group(host.ai_window())


def test_stylesheet_has_no_cache_that_bleeds_across_config_roots(tmp_path, monkeypatch):
    default_path = tmp_path / "default" / "theme.json"
    root_a = tmp_path / "a"
    root_b = tmp_path / "b"
    _atomic_write(default_path, {"FIELD": "#010203"})
    _atomic_write(root_a / "theme.json", {"FIELD": "#111111"})
    _atomic_write(root_b / "theme.json", {"FIELD": "#222222"})

    def fake_path(config=None):
        if config is None:
            return default_path
        return Path(config.path).parent / theme.USER_THEME_NAME

    monkeypatch.setattr(theme, "user_theme_path", fake_path)
    cfg_a = SimpleNamespace(path=root_a / "config.json")
    cfg_b = SimpleNamespace(path=root_b / "config.json")

    sheet_a = settings_visual.stylesheet(cfg_a)
    sheet_b = settings_visual.stylesheet(cfg_b)
    sheet_default = settings_visual.stylesheet()
    assert "#111111" in sheet_a and "#222222" not in sheet_a
    assert "#222222" in sheet_b and "#111111" not in sheet_b
    assert "#010203" in sheet_default
    assert "#111111" not in sheet_default and "#222222" not in sheet_default
    assert settings_visual.stylesheet(cfg_a) == sheet_a, "无参缓存把别的配置根串进来了"


def test_settings_switch_and_chevron_follow_current_tokens(tmp_path):
    config = SimpleNamespace(path=tmp_path / "config.json")
    _atomic_write(theme.user_theme_path(config), DARK)
    host = QFrame()
    host.config = config
    host.setStyleSheet(theme.stylesheet(config))
    toggle = SettingsToggle(host)
    toggle.setChecked(True)
    chevron = settings_visual.settings_chevron(host)
    host.resize(80, 60)
    host.show()
    app.processEvents()
    try:
        image = toggle.grab().toImage()
        assert image.pixelColor(6, 14).name().upper() == DARK["PRIMARY"].upper()
        toggle.setChecked(False)
        app.processEvents()
        image = toggle.grab().toImage()
        assert image.pixelColor(30, 14).name().upper() == DARK["LINE_STRONG"].upper()

        canvas = QImage(chevron.size(), QImage.Format.Format_ARGB32)
        canvas.fill(QColor(DARK["FIELD"]))
        chevron.render(canvas)
        pixels = {canvas.pixelColor(x, y).name().upper()
                  for x in range(canvas.width()) for y in range(canvas.height())}
        assert DARK["INK_MUTED"].upper() in pixels, pixels
        assert theme.INK_3.upper() not in pixels, "暗色下拉折角仍用亮色常量"

        tokens = theme.stylesheet_values(config)
        ring = settings_visual._focus_ring_color(tokens)
        assert ring.name().upper() == DARK["PRIMARY"].upper() and ring.alpha() == 31
    finally:
        host.close()
        host.deleteLater()
        app.processEvents()


def test_activity_dock_painters_follow_tokens_and_restore(tmp_path):
    config = SimpleNamespace(path=tmp_path / "config.json")
    _atomic_write(theme.user_theme_path(config), DARK)
    host = QFrame()
    host.config = config
    host.setStyleSheet(theme.stylesheet(config))
    header = ActivityHeader("运行中", host)
    header.set_current("正在核对设置")
    header.resize(320, 24)
    host.resize(340, 60)
    host.show()
    app.processEvents()
    try:
        # 当前项：暗色 INK_2，不再画亮色 INK_2。
        current = header.current_label
        canvas = QImage(current.size(), QImage.Format.Format_ARGB32)
        canvas.fill(QColor(DARK["FIELD"]))
        current.render(canvas)
        pixels = {canvas.pixelColor(x, y).name().upper()
                  for x in range(canvas.width()) for y in range(canvas.height())}
        assert DARK["INK_2"].upper() in pixels, pixels
        assert theme.INK_2.upper() not in pixels

        # 展开折角：暗色 INK_3。
        canvas = QImage(header.size(), QImage.Format.Format_ARGB32)
        canvas.fill(QColor(DARK["FIELD"]))
        header.render(canvas)
        right = {canvas.pixelColor(x, y).name().upper()
                 for x in range(max(0, canvas.width() - 20), canvas.width())
                 for y in range(canvas.height())}
        assert DARK["INK_3"].upper() in right, right
        assert theme.INK_3.upper() not in right

        _atomic_write(theme.user_theme_path(config), "{}")
        host.setStyleSheet(theme.stylesheet(config))
        app.processEvents()
        current.update()
        canvas = QImage(current.size(), QImage.Format.Format_ARGB32)
        canvas.fill(QColor(theme.FIELD))
        current.render(canvas)
        light_pixels = {canvas.pixelColor(x, y).name().upper()
                        for x in range(canvas.width()) for y in range(canvas.height())}
        assert theme.INK_2.upper() in light_pixels, light_pixels
        assert DARK["INK_2"].upper() not in light_pixels
    finally:
        host.close()
        host.deleteLater()
        app.processEvents()


def test_settings_and_static_painters_do_not_read_light_colour_constants():
    colour_names = {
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
    base = Path(settings_visual.__file__).parent
    offenders = []
    for filename in ("settings_host.py", "settings_visual.py", "memory_list.py",
                     "model_list.py", "activity_dock.py"):
        tree = ast.parse((base / filename).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if (isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name)
                    and node.value.id == "theme" and node.attr in colour_names):
                offenders.append(f"{filename}:{node.lineno} theme.{node.attr}")
    assert not offenders, offenders
