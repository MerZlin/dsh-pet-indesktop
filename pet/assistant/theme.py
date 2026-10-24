# -*- coding: utf-8 -*-
"""助手面板的视觉令牌（Deep-Sea Workbench / 深蓝工作台）。

一份真值落在两处，但**只有一处是源**：

- **控件**的颜色与几何写在 `assistant_styles.qss`，那里全是占位符（`__RAIL_BG__`
  这种），由 :func:`stylesheet` 在打开面板时用本模块的 ``TOKENS`` 替换；
- **自绘零件**（品牌印记、意图行箭头、步骤时间线、状态点、装饰场）直接读本模块的
  常量。

QSS 没法 import Python，所以模板替换是让两边不分叉的唯一办法：改一个色值只改本模块，
QSS 里出现的是名字，不是第二份色号。

强调色仍然跟着既有主题走（`accent_for`，与聊天窗同一个取色源）；浅色系与深色系
（accent-soft / accent-deep）按 HLS 从强调色推出来——换主题时整块面板跟着位移，
而不是只换一根按钮。

字体：中文衬线只当**印记与标题**用（H1、品牌「鱼」、抽屉页标题、意图编号），正文
一律系统黑体。衬线族按可用性回退，不下载任何外部字体（打包环境里没有就是没有，
回退到雅黑仍然是同一个观感层级，不会出豆腐）。
"""

from __future__ import annotations

import colorsys
import logging
from pathlib import Path

from PySide6.QtGui import QFont, QFontDatabase

log = logging.getLogger(__name__)

#: 取不到主题色时的默认强调色（深蓝工作台的锚点色）。
DEFAULT_ACCENT = "#4D63C8"

# ---------------------------------------------------------------- 色板
# 侧轨（深色一整列）
RAIL_BG = "#132033"
RAIL_BG_DEEP = "#0E1928"
RAIL_TEXT = "#F3F1E8"
RAIL_MUTED = "#93A0B4"
RAIL_LINE = "#28374D"
#: 侧轨上的悬浮/选中色（半透明，铺在深蓝上仍然读得出层次）。
RAIL_HOVER = "rgba(243, 241, 232, 0.07)"
RAIL_SELECTED = "rgba(243, 241, 232, 0.11)"

# 主区（暖纸）
PAPER = "#F7F5EF"
SURFACE = "#FFFFFF"
INK = "#1B2330"
INK_MUTED = "#6E7787"
INK_FAINT = "#98A0AD"
HAIRLINE = "#DDD9CE"
HAIRLINE_SOFT = "#EBE7DE"

# 语义色（低饱和，不大面积铺色）
FAIL = "#A84A3D"
FAIL_SOFT = "#F2E3E0"
STOP = "#9A6A28"
STOP_SOFT = "#F3E9D8"

# ---------------------------------------------------------------- 几何
#: 窗口：默认 940×680，最小 860×580（抽屉打开时侧轨自动收起，主区不低于 360）。
WINDOW_SIZE = (940, 680)
WINDOW_MINIMUM = (860, 580)
#: 深色侧轨宽度。
RAIL_WIDTH = 220
#: 主区细头（当前会话标题 + 模型名 + 状态点）。
HEADER_HEIGHT = 64
#: 抽屉宽度（设置 / 任务记录）。
DRAWER_WIDTH = 400
#: 主区的最小宽度：抽屉打开且侧轨收起时，主区仍然是一块能读的纸。
MAIN_MIN_WIDTH = 360
#: 输入区（工作台命令行）外壳高度。
COMPOSER_HEIGHT = 56
#: 消息宽度上限。
USER_MAX_WIDTH = 500
ASSISTANT_MAX_WIDTH = 620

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


# ---------------------------------------------------------------- 强调色
def _hex_of(red: float, green: float, blue: float) -> str:
    return "#{:02X}{:02X}{:02X}".format(
        max(0, min(255, round(red * 255))),
        max(0, min(255, round(green * 255))),
        max(0, min(255, round(blue * 255))),
    )


def _parse(value: str) -> tuple[float, float, float]:
    text = str(value or "").strip().lstrip("#")
    if len(text) == 3:
        text = "".join(char * 2 for char in text)
    if len(text) != 6:
        raise ValueError(f"不是 #RRGGBB：{value!r}")
    return tuple(int(text[index:index + 2], 16) / 255.0 for index in (0, 2, 4))  # type: ignore[return-value]


def tint(value: str, *, lightness: float, saturation: float = 1.0) -> str:
    """把颜色推到指定 HLS 明度（保留色相）：用来从强调色推出浅色系。

    直接按比例掺白会把蓝调掺没（红绿蓝三通道被同一份白拉平），推明度才能既变浅
    又留住色相——accent-soft 是「这一块属于强调色」的底，不是一块灰。
    """
    try:
        red, green, blue = _parse(value)
    except ValueError:
        return value
    hue, light, sat = colorsys.rgb_to_hls(red, green, blue)
    light = max(0.0, min(1.0, lightness))
    sat = max(0.0, min(1.0, sat * saturation))
    return _hex_of(*colorsys.hls_to_rgb(hue, light, sat))


def accent_for(config) -> str:
    """沿用现有主题的强调色：`modern_chat_background=builtin:<theme>` 命中主题就取它。"""
    try:
        from ..chat.themes import get_theme

        value = str(config.get("modern_chat_background", "") or "").strip()
        if value.startswith("builtin:"):
            theme = get_theme(value[8:])
            if theme and theme.get("accent"):
                return str(theme["accent"])
    except Exception:  # noqa: BLE001 - 取色失败只影响观感
        log.debug("助手取主题色失败（用默认）", exc_info=True)
    return DEFAULT_ACCENT


def accent_soft(accent: str) -> str:
    """强调色的浅底（选中条、accent 竖线、chip 底）。"""
    return tint(accent, lightness=0.94, saturation=0.86)


def accent_deep(accent: str) -> str:
    """强调色的按压态（悬停/按下比静息更深一点，而不是另一个颜色）。"""
    return tint(accent, lightness=0.42, saturation=1.0)


# ---------------------------------------------------------------- 样式模板
#: QSS 模板里的占位符与色值（QSS 只写名字，不抄色号）。
TOKENS = {
    "RAIL_BG": RAIL_BG,
    "RAIL_BG_DEEP": RAIL_BG_DEEP,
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
    "STOP": STOP,
    "STOP_SOFT": STOP_SOFT,
}

QSS_NAME = "assistant_styles.qss"


def stylesheet_values(config) -> dict[str, str]:
    """模板替换表：固定令牌 + 由强调色推出来的三档。"""
    accent = accent_for(config)
    values = dict(TOKENS)
    values.update(
        ACCENT=accent,
        ACCENT_SOFT=accent_soft(accent),
        ACCENT_DEEP=accent_deep(accent),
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
