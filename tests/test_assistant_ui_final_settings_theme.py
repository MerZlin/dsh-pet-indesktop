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


def _open_panel(base: Path, *, connection=None, theme_payload=None):
    from pet.assistant.harness_config import HarnessConfigLink
    from pet.assistant.panel import AssistantPanel
    from pet.config import Config
    from tests.test_assistant_panel import _FakeService

    config = Config(base=base / "cfg")
    config.set("assistant_harness_engine", "off")
    if theme_payload is not None:
        _atomic_write(theme.user_theme_path(config), theme_payload)
    panel = AssistantPanel(config, service=_FakeService())
    conn = connection if connection is not None else _connection()
    panel._config_link = lambda: HarnessConfigLink(lambda: conn)
    panel.resize(940, 680)
    panel.show()
    panel.open_settings()
    app.processEvents()
    return panel, config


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


# ---------------------------------------------------------------- F5 设置宿主与配置根
def test_open_settings_host_uses_its_config_root_on_first_mount(tmp_path):
    panel, config = _open_panel(tmp_path / "root-a", theme_payload=DARK)
    try:
        host = panel.settings_host
        expected = settings_visual.stylesheet(config)
        assert host.styleSheet() == expected, "设置宿主没有用面板自己的 config 根取设置样式"
        assert panel.styleSheet() == theme.stylesheet(config)
        assert DARK["FIELD"].upper() in host.styleSheet()
        host.select("models")
        app.processEvents()
        window = host.ai_window()
        assert _group_background(_first_group(window)) == DARK["SURFACE_PAGE"].upper(), (
            "已挂载的组面仍是默认亮底")
    finally:
        _close_panel(panel)


def test_atomic_theme_replace_hot_updates_open_settings_outer_and_local_qss(tmp_path):
    external = {
        "id": "mem:ext", "scope": "user", "scopeId": "profile:one",
        "kind": "fact", "text": "外部来源的只读记忆", "status": "active",
        "review": "fresh", "revision": 1, "origin": "external_agent",
        "pinned": False, "observedAt": "2026-11-16T08:00:00.000Z",
        "sourceRefs": [{"engine": "harness", "sessionId": "s-1"}],
    }
    connection = _connection(
        models=[{"id": "exact-model-a", "facts": {}}, {"id": "second-model", "facts": {}}],
        extra_memory=[external],
    )
    panel, config = _open_panel(tmp_path, connection=connection)
    try:
        host = panel.settings_host
        host.select("memory")
        app.processEvents()
        assert settings_visual.stylesheet(config) == settings_visual.stylesheet(config)
        assert host.styleSheet() == settings_visual.stylesheet(config)
        assert DARK["FIELD"].upper() not in host.styleSheet()

        path = theme.user_theme_path(config)
        _atomic_write(path, DARK)
        assert _wait_until(
            lambda: panel.styleSheet() == theme.stylesheet(config)
            and host.styleSheet() == settings_visual.stylesheet(config)), (
                "原子替换 theme.json 后外层与设置宿主没有同步到暗色")

        # 外层与设置局部 QSS 同步为同一份暗色令牌。
        assert DARK["FIELD"].upper() in panel.styleSheet()
        assert DARK["FIELD"].upper() in host.styleSheet()
        host.select("models")
        app.processEvents()
        window = host.ai_window()
        group = _first_group(window)
        assert _group_background(group) == DARK["SURFACE_PAGE"].upper(), "暗色对话下设置组底仍是亮色"
        assert group.styleSheet() == ""

        # 子页里的局部 QSS（记忆列表）随热加载换到暗色，并在恢复亮色后可逆。
        host.select("memory")
        app.processEvents()
        assert window.memory_widget.wait_for_idle(5.0), window.memory_widget.pending_text()
        memory = window.memory_widget.rows_list
        assert memory.count() >= 2

        def _memory_dark():
            for row in memory.rows:
                if _label_colour(row.text_label) != DARK["INK"].upper():
                    return False
                if _label_colour(row.meta_label) != DARK["INK_3"].upper():
                    return False
            readonly = next(row.readonly_label for row in memory.rows
                            if row.readonly_label is not None)
            return _label_colour(readonly) == DARK["INK_3"].upper()

        assert _wait_until(_memory_dark), "记忆列表局部 QSS 没有随热加载刷新"
        assert window.model_list.rows
        assert _wait_until(lambda: all(
            _label_colour(row.id_label) == DARK["INK"].upper()
            and _label_colour(row.meta_label) == DARK["INK_3"].upper()
            for row in window.model_list.rows)), "模型列表局部 QSS 没有随热加载刷新"

        _atomic_write(path, "{}")
        assert _wait_until(
            lambda: panel.styleSheet() == theme.stylesheet(config)
            and host.styleSheet() == settings_visual.stylesheet(config)
            and _group_background(group) == theme.PAPER.upper()), "热切回亮色失败"
        assert host.styleSheet() == settings_visual.stylesheet(config)
        assert _label_colour(memory.rows[0].text_label) == theme.INK.upper()
    finally:
        _close_panel(panel)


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


def test_two_mounted_settings_panels_keep_their_theme_roots_isolated(tmp_path):
    dark_a = dict(DARK, FIELD="#101418", SURFACE_PAGE="#101418")
    panel_a, cfg_a = _open_panel(tmp_path / "a", theme_payload=dark_a)
    panel_b, cfg_b = _open_panel(tmp_path / "b", theme_payload={})
    try:
        host_a, host_b = panel_a.settings_host, panel_b.settings_host
        assert host_a.styleSheet() == settings_visual.stylesheet(cfg_a)
        assert host_b.styleSheet() == settings_visual.stylesheet(cfg_b)
        assert "#101418" in host_a.styleSheet()
        assert "#101418" not in host_b.styleSheet()

        _atomic_write(theme.user_theme_path(cfg_b), DARK)
        assert _wait_until(lambda: host_b.styleSheet() == settings_visual.stylesheet(cfg_b))
        assert DARK["FIELD"].upper() in host_b.styleSheet()
        assert host_a.styleSheet() == settings_visual.stylesheet(cfg_a)
        assert "#101418" in host_a.styleSheet() and "#151B26" not in host_a.styleSheet()
    finally:
        _close_panel(panel_b)
        _close_panel(panel_a)


# ---------------------------------------------------------------- F6 Memory/Model/活动卡/设置自绘
def test_memory_list_body_meta_and_readonly_follow_theme_with_dark_contrast(tmp_path):
    external = {
        "id": "mem:ext", "scope": "user", "scopeId": "profile:one",
        "kind": "fact", "text": "外部来源的只读记忆", "status": "active",
        "review": "fresh", "revision": 1, "origin": "external_agent",
        "pinned": False, "observedAt": "2026-11-16T08:00:00.000Z",
        "sourceRefs": [{"engine": "harness", "sessionId": "s-1"}],
    }
    panel, config = _open_panel(tmp_path, connection=_connection(extra_memory=[external]))
    try:
        host = panel.settings_host
        host.select("memory")
        app.processEvents()
        assert host.ai_window().memory_widget.wait_for_idle(5.0), (
            host.ai_window().memory_widget.pending_text())
        memory = host.ai_window().memory_widget.rows_list
        readonly_row = next(row for row in memory.rows if row.readonly_label is not None)
        editable_row = next(row for row in memory.rows if row.action_button is not None)

        # 默认亮色外观不回归。
        assert _label_colour(editable_row.text_label) == theme.INK.upper()
        assert _label_colour(editable_row.meta_label) == theme.INK_3.upper()
        assert _label_colour(readonly_row.readonly_label) == theme.INK_3.upper()

        _atomic_write(theme.user_theme_path(config), DARK)
        assert _wait_until(
            lambda: panel.styleSheet() == theme.stylesheet(config)
            and host.styleSheet() == settings_visual.stylesheet(config)
            and _label_colour(editable_row.text_label) == DARK["INK"].upper()
            and _label_colour(readonly_row.readonly_label) == DARK["INK_3"].upper()), (
                "暗色记忆行正文/次行/只读色未更新")

        body = _label_colour(editable_row.text_label)
        meta = _label_colour(editable_row.meta_label)
        readonly = _label_colour(readonly_row.readonly_label)
        group_bg = _group_background(host.ai_window().memory_widget.list_group)
        assert group_bg == DARK["SURFACE_PAGE"].upper()
        for label, colour in (("正文", body), ("次行", meta), ("只读", readonly)):
            ratio = theme.contrast_ratio(colour, DARK["FIELD"])
            assert ratio >= 4.5, f"暗色{label}对比度不足：{colour} on {DARK['FIELD']} = {ratio}"
        assert _button_colour(editable_row.action_button) == DARK["INK_MUTED"].upper()
        assert theme.contrast_ratio(_button_colour(editable_row.action_button),
                                    DARK["FIELD"]) >= 4.5

        _atomic_write(theme.user_theme_path(config), "{}")
        assert _wait_until(
            lambda: _label_colour(editable_row.text_label) == theme.INK.upper()
            and _label_colour(editable_row.meta_label) == theme.INK_3.upper()
            and _label_colour(readonly_row.readonly_label) == theme.INK_3.upper()), (
                "记忆行没有随主题热切回亮色")
    finally:
        _close_panel(panel)


def test_model_list_dynamic_theme_contrast_and_default_appearance(tmp_path):
    connection = _connection(
        models=[{"id": "exact-model-a", "facts": {}}, {"id": "second-model", "facts": {}}])
    panel, config = _open_panel(tmp_path, connection=connection)
    try:
        host = panel.settings_host
        host.select("models")
        app.processEvents()
        window = host.ai_window()
        rows = window.model_list.rows
        assert len(rows) >= 2
        used = next(row for row in rows if row.badge is not None)
        other = next(row for row in rows if row.delete_button is not None)

        # 默认亮色：与既有令牌逐值一致。
        assert _label_colour(used.meta_label) == theme.INK_3.upper()
        assert _label_colour(used.badge) == theme.PRIMARY_DEEP.upper()
        assert _button_colour(other.delete_button) == theme.FAIL_TEXT.upper()
        assert _button_colour(other.default_button) == theme.INK_2.upper()

        _atomic_write(theme.user_theme_path(config), DARK)
        assert _wait_until(
            lambda: panel.styleSheet() == theme.stylesheet(config)
            and host.styleSheet() == settings_visual.stylesheet(config)
            and _label_colour(used.meta_label) == DARK["INK_3"].upper()
            and _button_colour(other.delete_button) == DARK["FAIL_TEXT"].upper()), (
                "暗色模型列表局部 QSS 未刷新")

        assert _label_colour(used.id_label) == DARK["INK"].upper()
        assert _label_colour(used.meta_label) == DARK["INK_3"].upper()
        badge_ink = _label_colour(used.badge)
        assert theme.contrast_ratio(badge_ink, DARK["PRIMARY_SOFT"]) >= 4.5, (
            f"暗色「在用」徽标对比度不足：{badge_ink} on {DARK['PRIMARY_SOFT']}")
        for colour in (DARK["INK"], DARK["INK_3"], DARK["FAIL_TEXT"]):
            assert theme.contrast_ratio(colour, DARK["FIELD"]) >= 4.5
        assert _button_colour(other.default_button) == DARK["INK_2"].upper()
        assert theme.contrast_ratio(DARK["INK_2"], DARK["FIELD"]) >= 4.5

        _atomic_write(theme.user_theme_path(config), "{}")
        assert _wait_until(
            lambda: _label_colour(used.meta_label) == theme.INK_3.upper()
            and _label_colour(used.badge) == theme.PRIMARY_DEEP.upper()
            and _button_colour(other.delete_button) == theme.FAIL_TEXT.upper()), (
                "模型列表没有随主题热切回亮色")
    finally:
        _close_panel(panel)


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
