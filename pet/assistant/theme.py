# -*- coding: utf-8 -*-
"""助手面板的视觉令牌（Deep-Sea Workbench / 深蓝工作台，第二版收拢）。

**三种语义彩色**：深海军蓝（主色）、暖纸（底）、砖红（失败）。第一版用主题强调色
（默认靛蓝 `#4D63C8`）驱动用户气泡/发送键/开关/焦点环，同屏出现两种蓝，复审 P0-2
要求收拢：现在这四处都是同一个深海军蓝，颜色不再跟随聊天主题。

一份真值落在两处，但**只有一处是源**：

- **控件**的颜色与几何写在 `assistant_styles.qss`，那里全是占位符（`__RAIL_BG__`
  这种），由 :func:`stylesheet` 在打开面板时用本模块的 ``TOKENS`` 替换；
- **自绘零件**（品牌印记、箭头、步骤时间线、状态点、resize 提示）直接读本模块常量。

字体：中文衬线只当**印记与标题**用（H1、品牌「鱼」、抽屉页标题、意图编号），正文
一律系统黑体。衬线族按可用性回退，不下载任何外部字体。

字号下限（复审 P0-6）：中文正文/次文最小 12px，纯装饰 kicker 10.5–11px。次级墨色
按**对比度**选，不是凭手感：:func:`contrast_ratio` 把暖纸底上的比值算出来，
`INK_MUTED` 实测 5.2:1（≥4.5），`INK` 约 13:1。
"""

from __future__ import annotations

import colorsys
import logging
from pathlib import Path

from PySide6.QtGui import QFont, QFontDatabase

log = logging.getLogger(__name__)

# ---------------------------------------------------------------- 语义彩色
#: 主色：深海军蓝。用户气泡、发送键、开关、焦点环**同一支**。
PRIMARY = "#1E3557"
#: 主色按下/悬停（比静息更深一档）。
PRIMARY_DEEP = "#16273F"

# 侧轨（深色一整列）
RAIL_BG = "#132033"
RAIL_TEXT = "#F3F1E8"
RAIL_MUTED = "#93A0B4"
RAIL_LINE = "#28374D"
RAIL_HOVER = "rgba(243, 241, 232, 0.07)"
RAIL_SELECTED = "rgba(243, 241, 232, 0.11)"

# 主区（暖纸）
PAPER = "#F7F5EF"
SURFACE = "#FFFFFF"
INK = "#1B2330"
#: 次级文字：暖纸上 5.2:1（复审要求的 ≥4.5 才有资格承载中文说明/步骤）
INK_MUTED = "#5F6775"
#: 只给**非文字**用（禁用图标、发丝线、装饰），不承载中文。
INK_FAINT = "#8A909C"
HAIRLINE = "#DDD9CE"
HAIRLINE_SOFT = "#EBE7DE"

#: 失败：砖红（暖纸上 6.0:1）。停止不另起一种彩色——用次级墨色 + 文字标记。
FAIL = "#A33A2B"
FAIL_SOFT = "#F4E5E1"

# ---------------------------------------------------------------- 字号（px）
H1_PX = 31
TITLE_PX = 17
BODY_PX = 13
SECONDARY_PX = 12
KICKER_PX = 11

# ---------------------------------------------------------------- 几何
WINDOW_SIZE = (940, 680)
WINDOW_MINIMUM = (860, 580)
RAIL_WIDTH = 220
RAIL_WIDTH_COMPACT = 200
HEADER_HEIGHT = 64
DRAWER_WIDTH = 400
DRAWER_WIDTH_COMPACT = 380
MAIN_MIN_WIDTH = 360
COMPOSER_HEIGHT = 56
USER_MAX_WIDTH = 500
ASSISTANT_MAX_WIDTH = 600

# ---------------------------------------------------------------- 字体
_SERIF_CANDIDATES = (
    "Noto Serif SC",
    "Source Han Serif SC",
    "Songti SC",
    "STSong",
    "SimSun",
    "Microsoft YaHei UI",
)
_SANS_CANDIDATES = (
    "Microsoft YaHei UI",
    "Microsoft YaHei",
    "Noto Sans SC",
    "PingFang SC",
    "Segoe UI",
)
_families: set[str] | None = None


def available_families() -> set[str]:
    """本机可用的字族集合（进程内缓存一次）。"""
    global _families
    if _families is None:
        try:
            _families = set(QFontDatabase.families())
        except Exception:  # noqa: BLE001 - 字体探测失败只影响观感
            log.debug("字体族探测失败（走回退）", exc_info=True)
            _families = set()
    return _families


def _first_available(candidates: tuple[str, ...], fallback: str) -> str:
    families = available_families()
    for name in candidates:
        if name in families:
            return name
    return fallback


def serif_family() -> str:
    """中文衬线族（印记与标题用）：取不到就回退系统 UI 字体，绝不留豆腐。"""
    return _first_available(_SERIF_CANDIDATES, QFont().family() or "Microsoft YaHei UI")


def sans_family() -> str:
    return _first_available(_SANS_CANDIDATES, QFont().family() or "Microsoft YaHei UI")


def serif_font(size: int, weight: QFont.Weight = QFont.Weight.Normal) -> QFont:
    """衬线字号字体（像素号，与 QSS 的 px 同一把尺）。"""
    font = QFont(serif_family())
    font.setPixelSize(int(size))
    font.setWeight(weight)
    return font


def letter_spaced_font(
    size: int, spacing: float, weight: QFont.Weight = QFont.Weight.Normal
) -> QFont:
    """大字距小字（kicker）。QSS 没有 letter-spacing，只能在 QFont 上设。"""
    font = QFont(sans_family())
    font.setPixelSize(int(size))
    font.setWeight(weight)
    font.setLetterSpacing(QFont.SpacingType.AbsoluteSpacing, float(spacing))
    return font


# ---------------------------------------------------------------- 对比度
def _parse(value: str) -> tuple[float, float, float]:
    text = str(value or "").strip().lstrip("#")
    if len(text) == 3:
        text = "".join(char * 2 for char in text)
    if len(text) != 6:
        raise ValueError(f"不是 #RRGGBB：{value!r}")
    return tuple(int(text[index:index + 2], 16) / 255.0 for index in (0, 2, 4))  # type: ignore[return-value]


def _luminance(value: str) -> float:
    def channel(raw: float) -> float:
        return raw / 12.92 if raw <= 0.03928 else ((raw + 0.055) / 1.055) ** 2.4

    red, green, blue = (channel(value_) for value_ in _parse(value))
    return 0.2126 * red + 0.7152 * green + 0.0722 * blue


def contrast_ratio(foreground: str, background: str) -> float:
    """WCAG 相对对比度（1..21）。次级文字 ≥4.5、正文 ≥7 是本面板的准入线。"""
    first, second = _luminance(foreground), _luminance(background)
    high, low = max(first, second), min(first, second)
    return (high + 0.05) / (low + 0.05)


# ---------------------------------------------------------------- 色阶推导
def _hex_of(red: float, green: float, blue: float) -> str:
    return "#{:02X}{:02X}{:02X}".format(
        max(0, min(255, round(red * 255))),
        max(0, min(255, round(green * 255))),
        max(0, min(255, round(blue * 255))),
    )


def tint(value: str, *, lightness: float, saturation: float = 1.0) -> str:
    """把颜色推到指定 HLS 明度（保留色相）。"""
    try:
        red, green, blue = _parse(value)
    except ValueError:
        return value
    hue, _light, sat = colorsys.rgb_to_hls(red, green, blue)
    return _hex_of(*colorsys.hls_to_rgb(
        hue, max(0.0, min(1.0, lightness)), max(0.0, min(1.0, sat * saturation))))


def accent_for(config) -> str:
    """面板主色。

    **不再跟随聊天主题**（复审 P0-2）：第一版取 `modern_chat_background` 那套主题
    强调色，同屏会出现两种蓝（气泡靛紫 + 侧轨深蓝）。现在主色固定是深海军蓝，
    `config` 参数只为保持公开接缝（`panel.accent_for`）不破。
    """
    return PRIMARY


def accent_soft(value: str) -> str:
    """主色的极浅底（选中/悬停底色）。"""
    return tint(value, lightness=0.94, saturation=0.86)


def accent_deep(value: str) -> str:
    """主色的按压态。"""
    return tint(value, lightness=0.42, saturation=1.0)


# ---------------------------------------------------------------- 样式模板
TOKENS = {
    "PRIMARY": PRIMARY,
    "PRIMARY_DEEP": PRIMARY_DEEP,
    "RAIL_BG": RAIL_BG,
    "RAIL_TEXT": RAIL_TEXT,
    "RAIL_MUTED": RAIL_MUTED,
    "RAIL_LINE": RAIL_LINE,
    "RAIL_HOVER": RAIL_HOVER,
    "RAIL_SELECTED": RAIL_SELECTED,
    "PAPER": PAPER,
    "SURFACE": SURFACE,
    "INK": INK,
    "INK_MUTED": INK_MUTED,
    "INK_FAINT": INK_FAINT,
    "HAIRLINE": HAIRLINE,
    "HAIRLINE_SOFT": HAIRLINE_SOFT,
    "FAIL": FAIL,
    "FAIL_SOFT": FAIL_SOFT,
}

QSS_NAME = "assistant_styles.qss"


def stylesheet_values(config) -> dict[str, str]:
    """模板替换表：固定令牌 + 由主色推出来的三档（ACCENT* 名字保留给旧调用点）。"""
    primary = accent_for(config)
    values = dict(TOKENS)
    values.update(
        ACCENT=primary,
        ACCENT_SOFT=accent_soft(primary),
        ACCENT_DEEP=accent_deep(primary),
    )
    return values


def apply_tokens(template: str, values: dict[str, str]) -> str:
    """把 ``__NAME__`` 换成色值（长名先换，避免 ``ACCENT`` 吃掉 ``ACCENT_SOFT``）。"""
    text = str(template)
    for key in sorted(values, key=len, reverse=True):
        text = text.replace(f"__{key}__", str(values[key]))
    return text


def stylesheet(config) -> str:
    """读同目录的 QSS 模板并替换令牌（读不到就退化成空样式，不拦面板）。"""
    path = Path(__file__).resolve().parent / QSS_NAME
    try:
        template = path.read_text(encoding="utf-8")
    except OSError:
        log.warning("助手样式文件读取失败（用空样式）：%s", path)
        return ""
    return apply_tokens(template, stylesheet_values(config))
