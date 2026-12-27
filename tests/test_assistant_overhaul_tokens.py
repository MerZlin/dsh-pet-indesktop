# -*- coding: utf-8 -*-
"""T 批（2026-12-16）：统一主题与设计令牌、单一导航/状态来源。"""
from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace

import pytest

pytest.importorskip("PySide6")

from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtGui import QColor, QFont, QPainter, QPixmap  # noqa: E402
from PySide6.QtWidgets import QApplication, QWidget  # noqa: E402

from pet.assistant import chrome, inline_surface, settings_visual, theme  # noqa: E402
from pet.assistant.settings_rows import SettingsGroup, SettingsRow  # noqa: E402
from pet.assistant.settings_visual import SettingsLineEdit, SettingsToggle  # noqa: E402
from pet.assistant.status_glyph import STATE_STOPPED, STATE_WORDS, StatusGlyph  # noqa: E402

app = QApplication.instance() or QApplication([])
ROOT = Path(__file__).resolve().parents[1]
COMMENT = re.compile(r"/\*.*?\*/", re.S)


def _blocks(path: Path) -> list[tuple[list[str], dict[str, str]]]:
    text = COMMENT.sub("", path.read_text(encoding="utf-8"))
    out = []
    for chunk in text.split("}"):
        if "{" not in chunk:
            continue
        selector, _, body = chunk.partition("{")
        decls = {}
        for part in body.split(";"):
            if ":" in part:
                key, _, value = part.partition(":")
                decls[key.strip().lower()] = value.strip()
        out.append(([" ".join(s.split()) for s in selector.split(",") if s.strip()], decls))
    return out


def _rendered(path: Path) -> list[tuple[list[str], dict[str, str]]]:
    text = COMMENT.sub("", path.read_text(encoding="utf-8"))
    text = theme.apply_tokens(text, theme.stylesheet_values(None))
    out = []
    for chunk in text.split("}"):
        if "{" not in chunk:
            continue
        selector, _, body = chunk.partition("{")
        decls = {}
        for part in body.split(";"):
            if ":" in part:
                key, _, value = part.partition(":")
                decls[key.strip().lower()] = value.strip()
        out.append(([" ".join(s.split()) for s in selector.split(",") if s.strip()], decls))
    return out


def _selector_blocks(path: Path, selector: str):
    return [(sels, decls) for sels, decls in _blocks(path) if selector in sels]


def test_palette_and_contrast_targets():
    assert (theme.PAPER, theme.SINK, theme.INK, theme.INK_3, theme.WATER) == (
        "#FBFAF7", "#F3F0EA", "#293247", "#64635F", "#315F9F")
    for surface in (theme.PAPER, theme.SINK, theme.FIELD):
        assert theme.contrast_ratio(theme.INK, surface) >= 7.0
        assert theme.contrast_ratio(theme.INK_3, surface) >= 4.5
        assert theme.contrast_ratio(theme.WATER, surface) >= 3.0
    for wash in (theme.SURFACE_HOVER, theme.SURFACE_SELECTED, theme.WATER_SOFT):
        assert theme.contrast_ratio(theme.INK, wash) >= 7.0
        assert theme.contrast_ratio(theme.INK_3, wash) >= 4.5
    assert theme.contrast_ratio(theme.FIELD, theme.WATER) >= 4.5
    assert theme.contrast_ratio(theme.FIELD, theme.PRIMARY_DEEP) >= 4.5
    assert theme.contrast_ratio(theme.WATER, theme.PAPER) >= 3.0


def test_unified_design_scale_tokens():
    assert (theme.PAGE_TITLE_PX, theme.BODY_PX, theme.GROUP_TITLE_PX,
            theme.LIST_TITLE_PX, theme.AUX_PX) == (18, 16, 16, 14, 13)
    assert theme.TITLE_WEIGHT == QFont.Weight.Medium
    assert theme.BODY_WEIGHT == QFont.Weight.Normal
    assert (theme.SPACE_4, theme.SPACE_8, theme.SPACE_12,
            theme.SPACE_16, theme.SPACE_24) == (4, 8, 12, 16, 24)
    assert (theme.RADIUS_FIELD, theme.RADIUS_CARD,
            theme.RADIUS_ACTIVITY, theme.RADIUS_COMPOSER) == (8, 12, 14, 18)
    assert (theme.ACTION_ROW_HEIGHT, theme.CONTROL_HEIGHT,
            theme.SESSION_ROW_HEIGHT, theme.SETTINGS_ROW_MIN_H) == (28, 32, 38, 56)
    assert chrome.RAIL_ROW_HEIGHT == theme.SESSION_ROW_HEIGHT
    assert inline_surface.DECISION_BUTTON_HEIGHT == theme.CONTROL_HEIGHT
    assert settings_visual.CARD_GAP == theme.SPACE_16


def test_settings_rows_use_the_unified_scale():
    from pet.assistant import settings_rows as rows_mod

    assert rows_mod.ROW_TITLE_GAP == theme.SPACE_4
    assert rows_mod.GROUP_TITLE_GAP == rows_mod.DETAIL_GAP == theme.SPACE_8
    assert rows_mod.ROW_COLUMN_GAP == rows_mod.ROW_SEPARATOR_INSET == theme.SPACE_16
    assert rows_mod.GROUP_PAD_Y == theme.SPACE_12

    host = QWidget()
    host.setObjectName("assistant-settings-host")
    host.setStyleSheet(theme.stylesheet(None) + "\n" + settings_visual.stylesheet(None))
    row = SettingsRow("接口地址", "说明文字保留一整行，超出由布局换行。", SettingsLineEdit())
    group = SettingsGroup("连接", [row])
    group.setParent(host)
    host.resize(720, 300)
    host.show()
    for _ in range(4):
        app.processEvents()
    try:
        assert row.minimumHeight() == 56
        assert group.title_label.font().pixelSize() == 16
        assert group.title_label.font().weight() == QFont.Weight.Medium
        assert row.title_label.font().pixelSize() == 14
        assert row.title_label.font().weight() == QFont.Weight.Medium
        assert row.desc_label.font().pixelSize() == 13
        assert row.desc_label.font().weight() == QFont.Weight.Normal
        assert SettingsToggle().height() == 32
    finally:
        host.close()
        host.deleteLater()


def test_navigation_has_one_source_and_uses_field_radius():
    assistant = ROOT / "pet/assistant/assistant_styles.qss"
    settings = ROOT / "pet/assistant/settings_visual.qss"
    for selector in (
        "QPushButton#assistant-settings-nav-item:hover",
        "QPushButton#assistant-settings-nav-item:focus",
        "QPushButton#assistant-settings-nav-item:checked",
        'QPushButton#assistant-settings-nav-item[active="true"]',
    ):
        assert not _selector_blocks(assistant, selector), selector
    fallback = _selector_blocks(assistant, "QPushButton#assistant-settings-nav-item")
    assert fallback and not ({"border-radius", "font-weight", "padding"} & set(fallback[0][1]))
    base = _selector_blocks(
        settings,
        "QWidget#assistant-settings-host QPushButton#assistant-settings-nav-item")
    assert len(base) == 1, base
    assert base[0][1].get("border-radius") == "__RADIUS_FIELD__px"
    hover = _selector_blocks(
        settings,
        "QWidget#assistant-settings-host QPushButton#assistant-settings-nav-item:hover")
    assert hover and hover[0][1].get("background") == "__SURFACE_HOVER__"
    checked = _selector_blocks(
        settings,
        'QWidget#assistant-settings-host QPushButton#assistant-settings-nav-item[active="true"]')
    assert checked and checked[0][1].get("background") == "__WATER_SOFT__"
    assert checked[0][1].get("font-weight") == "500"
    # 所有 navigation/控件圆角在设置页都走字段令牌，不再有 6px 散值
    body = COMMENT.sub("", settings.read_text(encoding="utf-8"))
    assert "border-radius: 6px" not in body
    assert "QWidget#assistant-settings-host QLabel#assistant-settings-nav-group" in body


def test_group_surface_has_a_single_rule():
    settings = ROOT / "pet/assistant/settings_visual.qss"
    blocks = _blocks(settings)
    count = sum(1 for sels, _ in blocks
                if "QWidget#assistant-settings-host QFrame#settings-group" in sels)
    assert count == 1, count
    combined = [decls for sels, decls in blocks
                if "QWidget#assistant-settings-host QFrame#settings-group" in sels]
    assert combined[0].get("border-radius") == "0px"
    assert combined[0].get("background") == "transparent"
    assert combined[0].get("border-bottom") == "1px solid __SURFACE_RULE__"


def test_status_and_meta_styles_are_merged_into_single_rules():
    assistant = ROOT / "pet/assistant/assistant_styles.qss"
    for selector in (
        "QLabel#assistant-rail-heading",
        "QLabel#assistant-rail-label",
        "QLabel#assistant-rail-empty",
        "QLabel#assistant-empty-hint",
        "QLabel#assistant-step-text",
        'QLabel#assistant-step-text[kind="failed"]',
        "QLabel#assistant-inline-title",
        "QLabel#assistant-wordmark",
    ):
        assert len(_selector_blocks(assistant, selector)) == 1, selector
    # 模板仍然零字面色，渲染后无残余占位符
    for path in (assistant, ROOT / "pet/assistant/settings_visual.qss"):
        template = COMMENT.sub("", path.read_text(encoding="utf-8"))
        assert not re.findall(r"#[0-9a-fA-F]{3,8}\b|rgba?\(", template), path.name
        rendered = theme.apply_tokens(template, theme.stylesheet_values(None))
        assert "__" not in rendered, path.name


def test_disabled_text_stays_readable():
    settings = ROOT / "pet/assistant/settings_visual.qss"
    blocks = _blocks(settings)
    seen = False
    for sels, decls in blocks:
        if any("disabled" in s for s in sels):
            color = decls.get("color")
            if color:
                seen = True
                resolved = theme.TOKENS.get(color.strip("_"), color)
                assert theme.contrast_ratio(resolved, theme.FIELD) >= 4.5, (sels, color)
    assert seen
    body = COMMENT.sub("", settings.read_text(encoding="utf-8"))
    assert "__INK_4__" not in body


def test_focused_toggle_draws_a_visible_outline():
    # 关态轨道的对比度只有 1.69；焦点必须有独立可读的 ≥3 轮廓，不能只靠浅色洗环。
    canvas = QPixmap(36, 28)
    canvas.fill(QColor(theme.FIELD))
    painter = QPainter(canvas)
    settings_visual.paint_switch(painter, False, True, y=4)
    painter.end()
    image = canvas.toImage()
    best = 1.0
    for y in range(image.height()):
        for x in range(image.width()):
            colour = image.pixelColor(x, y).name()
            best = max(best, theme.contrast_ratio(colour, theme.FIELD))
    assert best >= 3.0, best


def test_status_glyph_states_have_one_qss_mapping():
    assistant = ROOT / "pet/assistant/assistant_styles.qss"
    rendered = _rendered(assistant)
    decls_by_selector = {}
    for sels, decls in rendered:
        for sel in sels:
            decls_by_selector[sel] = decls
    base = decls_by_selector["QWidget#assistant-activity-status"]
    assert base["color"].upper() == theme.INK_3.upper()
    assert decls_by_selector[
        'QWidget#assistant-activity-status[glyphState="running"]'
    ]["color"].upper() == theme.PRIMARY.upper()
    assert decls_by_selector[
        'QWidget#assistant-activity-status[glyphState="done"]'
    ]["color"].upper() == theme.SUCCESS.upper()
    assert decls_by_selector[
        'QWidget#assistant-activity-status[glyphState="failed"]'
    ]["color"].upper() == theme.INLINE_FAILURE.upper()
    for state in STATE_WORDS:
        glyph = StatusGlyph(state)
        assert glyph.color() in {theme.INK_3, theme.PRIMARY, theme.SUCCESS,
                                 theme.INLINE_FAILURE}
        glyph.deleteLater()
