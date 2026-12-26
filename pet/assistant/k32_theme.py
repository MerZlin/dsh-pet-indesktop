# -*- coding: utf-8 -*-
"""K3.2 工作台的生产令牌与 QSS 装配。

QSS 模板（`k32_workbench.qss`）只含 ``__TOKEN__`` 占位符；值来自本模块的 K3.2 令牌表，
并叠加生产 `theme.stylesheet_values(config)`（含用户 `theme.json` 白名单覆盖层）。
用户若用 `theme.json` 覆盖 `WATER` 或 `PRIMARY`，K3.2 主蓝随之派生调整，不做第二套视觉真值。
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from PySide6.QtGui import QColor

from . import theme as prod_theme

TEMPLATE_NAME = "k32_workbench.qss"

K32_TOKENS = {
    "K32_BG": "#F4F6FB",
    "K32_WHITE": "#FFFFFF",
    "K32_SURFACE": "#FBF9F4",
    "K32_SIDEBAR": "#F1F5FC",
    "K32_SINK": "#F5F7FC",
    "K32_CARD": "#FFFFFF",
    "K32_CARD_SOFT": "#F7F9FD",
    "K32_CARD_HEAD": "#F1F5FC",
    "K32_INK": "#1F2A46",
    "K32_INK2": "#3B4763",
    "K32_MUTED": "#5B687E",
    "K32_MUTED2": "#64708A",
    "K32_LINE": "#E6EAF2",
    "K32_LINE2": "#CBD3E4",
    "K32_MENU_LINE": "#DCE3EE",
    "K32_ACCENT": "#3F62D8",
    "K32_ACCENT_HOVER": "#2E4DB5",
    "K32_ACCENT_DEEP": "#24409C",
    "K32_ACCENT_SOFT": "#ECF1FF",
    "K32_ACCENT_LINE": "#C6D5FF",
    "K32_SIDE_SOFT_BG": "#F4F7FF",
    "K32_SESSION_HOVER": "#E7ECF4",
    "K32_SOFT_BORDER": "#D8E1F0",
    "K32_FISH_LINE": "#D8E2F0",
    "K32_SIDE_BORDER": "#CBD8F2",
    "K32_BUBBLE_USER": "#EDF2FC",
    "K32_BUBBLE_USER_LINE": "#D8E3F7",
    "K32_GLYPH_LINE": "#D5DFEC",
    "K32_SCROLL_HANDLE": "#CBD5E1",
    "K32_SCROLL_HOVER": "#94A3B8",
    "K32_CHIP_LINE": "#EEF2F7",
    "K32_TRACK_BG": "#E9EEF9",
    "K32_OK": "#247D63",
    "K32_OK_SOFT": "#EAF6F1",
    "K32_OK_LINE": "#BFE5D8",
    "K32_WARN": "#B26A14",
    "K32_WARN_TEXT": "#8A5410",
    "K32_WARN_SOFT": "#FDF5E6",
    "K32_WARN_LINE": "#E5D6B5",
    "K32_WARN_BG": "#FFFDF7",
    "K32_WARN_BADGE_LINE": "#F1DDAE",
    "K32_DANGER": "#B83E3E",
    "K32_DANGER_SOFT": "#FCF0F0",
    "K32_DANGER_LINE": "#F1CFD1",
    "K32_DANGER_DARK": "#6B3030",
    "K32_DISABLED_BG": "#E8EDF5",
    "K32_DISABLED_LINE": "#E3E8F2",
    "K32_COMPOSE_LINE": "#C7D2E2",
    "K32_TIP_BG": "#172033",
    "K32_TIP_BORDER": "#334155",
}


def _blend(hex_color: str, other: str, ratio: float) -> str:
    c1 = QColor(hex_color)
    c2 = QColor(other)
    r = max(0.0, min(1.0, float(ratio)))
    chans = []
    for getter in ("red", "green", "blue"):
        v = round(getattr(c1, getter)() * (1 - r) + getattr(c2, getter)() * r)
        chans.append(max(0, min(255, v)))
    return "#{:02X}{:02X}{:02X}".format(*chans)


def token_values(config=None) -> dict[str, str]:
    values = dict(prod_theme.stylesheet_values(config))
    values.update(K32_TOKENS)
    override = prod_theme.load_user_theme(config)
    user_accent = override.get("WATER") or override.get("PRIMARY")
    if user_accent:
        accent = str(user_accent).strip()
        values["K32_ACCENT"] = accent
        values["K32_ACCENT_HOVER"] = _blend(accent, "#000000", 0.18)
        values["K32_ACCENT_DEEP"] = _blend(accent, "#000000", 0.30)
        values["K32_ACCENT_SOFT"] = _blend(accent, "#FFFFFF", 0.90)
        values["K32_ACCENT_LINE"] = _blend(accent, "#FFFFFF", 0.72)
        values["K32_SIDE_SOFT_BG"] = _blend(accent, "#FFFFFF", 0.955)
    return values


@lru_cache(maxsize=2)
def _template() -> str:
    return (Path(__file__).resolve().parent / TEMPLATE_NAME).read_text(encoding="utf-8")


def stylesheet(config=None) -> str:
    return prod_theme.apply_tokens(_template(), token_values(config))
