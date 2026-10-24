# -*- coding: utf-8 -*-
"""助手面板的视觉令牌（蓝白工作台 / 带桌宠本人，第三版）。

方向：**清爽蓝白**。画布是极浅的冰蓝，侧栏与表面是白，主色是一支明快的蓝，深一档
只用于"要按下去"的地方（用户气泡、发送键按下），失败是一支低饱和的红。**只有两种
蓝 + 一种红**，不再有海军蓝侧轨、暖纸底、宋体标题、编号导语与弧线装饰。

一份真值落在两处，但只有一处是源：控件颜色写在 `assistant_styles.qss` 的 `__TOKEN__`
占位符里，由 :func:`stylesheet` 在打开面板时用本模块的 ``TOKENS`` 替换；自绘零件
（桌宠缩略图、意图卡图标、步骤时间线、状态点）直接读本模块常量。

字体：**全部系统黑体**，禁止中文衬线（上一版的衬线大字导语被用户否掉了）。
字号下限 12px（正文 13、辅助 12、标题 15、页面标题 20、H1 28）。

对比度：`INK_MUTED` 在画布上 4.7:1、在白上 5.0:1，`INK` 13.4:1；用户气泡用深一档的
`PRIMARY_DEEP`（白字 5.6:1）而不是主色（3.7:1，只够图形不够正文）。
"""

from __future__ import annotations

import logging
from pathlib import Path

from PySide6.QtGui import QFont, QFontDatabase

log = logging.getLogger(__name__)

# ---------------------------------------------------------------- 色板
#: 画布（主区的冰蓝底）
CANVAS = "#F4F8FF"
#: 侧栏 / 表面
SIDEBAR = "#FFFFFF"
SIDEBAR_SOFT = "#F8FBFF"
SURFACE = "#FFFFFF"
#: 主色（发送键、新对话、开关、焦点环）与深一档（用户气泡、按下）
PRIMARY = "#4F7BFF"
PRIMARY_DEEP = "#335FD6"
#: 浅主蓝（选中底、图标色块、光环、时间线）
PRIMARY_SOFT = "#E8EFFF"
#: 正文 / 次级
INK = "#202A44"
INK_MUTED = "#64708A"

# ---------------------------------------------------------------- 描边（只有一族）
#: 全屏描边只用 #DDE4F0 这一族，外加两级变体：
#: - ``BORDER``：卡片/浮层/输入框的**外轮廓**（默认那一档）
#: - ``BORDER_SOFT``：同族的更浅变体，只用在内部分隔线（不构成外轮廓）
#: - ``BORDER_STRONG``：同族的更深变体，只用在需要更硬一点的内部线（时间线、聚焦前态）
BORDER = "#DDE4F0"
BORDER_SOFT = "#EBF0F8"
BORDER_STRONG = "#C9D5E9"
#: 内部分隔线与卡片描边沿用同一族（旧名字保留，值已统一）
LINE = BORDER_SOFT
CARD_BORDER = BORDER
#: 失败（唯一的红）：淡底 + 主色
FAIL = "#D2554E"
FAIL_BG = "#FDECEA"
#: 时间线竖线与圆点（同族深一档，不再是另一种蓝）
TIMELINE = BORDER_STRONG
#: 代码块（整块底色 + 1px 边）
CODE_BG = "#EEF2F8"
CODE_BORDER = BORDER
#: 琥珀（"中风险"标签；用户主动拒绝的执行也用它，不当故障色）
WARN = "#9A6A28"
WARN_BG = "#FCF2DF"

# ---------------------------------------------------------------- 字号（px）
H1_PX = 28
PAGE_TITLE_PX = 20
HEADER_TITLE_PX = 15
BRAND_PX = 16
BODY_PX = 13
AUX_PX = 12
#: 下限：任何中文正文不得小于这个值
MIN_TEXT_PX = 12

# ---------------------------------------------------------------- 圆角规范
#: 统一的圆角刻度（复审："大面积纯白直角贴边"是最刺眼的一处）：
#: - 卡片（意图卡 / 设置分组 / 任务记录行 / 消息气泡）：12
#: - 抽屉（浮层）：16
#: - 对话框（执行确认）：14
#: - 输入框 / 代码块这类"字段级"表面：8
#: 任何新表面先归到这四个刻度之一，不要再出现 14/16/18 混用的散值。
RADIUS_CARD = 12
RADIUS_DRAWER = 16
RADIUS_DIALOG = 14
RADIUS_FIELD = 8
#: 抽屉浮起来之后四边留的呼吸间隙（右侧也不贴窗口边）
DRAWER_INSET = 10

# ---------------------------------------------------------------- 几何
WINDOW_SIZE = (940, 680)
WINDOW_MINIMUM = (860, 580)
RAIL_WIDTH = 220
RAIL_WIDTH_COMPACT = 200
HEADER_HEIGHT = 56
DRAWER_WIDTH = 400
DRAWER_WIDTH_COMPACT = 380
COMPOSER_HEIGHT = 52
MAIN_MIN_WIDTH = 360
USER_MAX_WIDTH = 500
ASSISTANT_MAX_WIDTH = 600
#: 代码块排版：12.5px 等宽、行高 1.5、内边距 10/12（复审 P0-3 的指定值）
CODE_PX = 12.5
CODE_LINE_HEIGHT = 1.5
CODE_PAD_X = 12
CODE_PAD_Y = 10

#: 桌宠缩略图尺寸：侧栏品牌 36、消息里 28、空态 88
AVATAR_BRAND = 36
AVATAR_MESSAGE = 28
AVATAR_HERO = 88

# ---------------------------------------------------------------- 字体
_SANS_CANDIDATES = (
    "Microsoft YaHei UI",
    "Microsoft YaHei",
    "PingFang SC",
    "Noto Sans SC",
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


def sans_family() -> str:
    families = available_families()
    for name in _SANS_CANDIDATES:
        if name in families:
            return name
    return QFont().family() or "Microsoft YaHei UI"


def mono_family() -> str:
    """等宽族（代码块用；与聊天窗执行卡同一支）。"""
    families = available_families()
    for name in ("Consolas", "Cascadia Mono", "Courier New", "Menlo", "DejaVu Sans Mono"):
        if name in families:
            return name
    font = QFont()
    font.setStyleHint(QFont.StyleHint.Monospace)
    return font.family() or "Consolas"


def mono_font() -> QFont:
    font = QFont(mono_family())
    font.setPixelSize(CODE_PX)
    return font


def sans_font(size: int, weight: QFont.Weight = QFont.Weight.Normal) -> QFont:
    """系统黑体（像素号，与 QSS 的 px 同一把尺）。"""
    font = QFont(sans_family())
    font.setPixelSize(int(size))
    font.setWeight(weight)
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


# ---------------------------------------------------------------- 主色取用
def accent_for(config) -> str:
    """面板主色（固定为蓝白工作台的主蓝）。

    第二版把主题强调色从面板里摘掉了（同屏两种蓝），第三版进一步固定成这一支：
    面板的蓝不再跟随聊天主题，`config` 参数只为保持公开接缝不破。
    """
    return PRIMARY


# ---------------------------------------------------------------- 样式模板
TOKENS = {
    "CANVAS": CANVAS,
    "SIDEBAR": SIDEBAR,
    "SIDEBAR_SOFT": SIDEBAR_SOFT,
    "SURFACE": SURFACE,
    "PRIMARY": PRIMARY,
    "PRIMARY_DEEP": PRIMARY_DEEP,
    "PRIMARY_SOFT": PRIMARY_SOFT,
    "INK": INK,
    "INK_MUTED": INK_MUTED,
    "LINE": LINE,
    "CARD_BORDER": CARD_BORDER,
    "FAIL": FAIL,
    "FAIL_BG": FAIL_BG,
    "TIMELINE": TIMELINE,
    "BORDER": BORDER,
    "BORDER_SOFT": BORDER_SOFT,
    "BORDER_STRONG": BORDER_STRONG,
    "RADIUS_CARD": str(RADIUS_CARD),
    "RADIUS_DRAWER": str(RADIUS_DRAWER),
    "RADIUS_DIALOG": str(RADIUS_DIALOG),
    "RADIUS_FIELD": str(RADIUS_FIELD),
    "CODE_BG": CODE_BG,
    "CODE_BORDER": CODE_BORDER,
    "WARN": WARN,
    "WARN_BG": WARN_BG,
    "HOVER": "rgba(79, 123, 255, 0.08)",
    "PRESSED": "rgba(79, 123, 255, 0.14)",
    "HALO": "rgba(79, 123, 255, 0.16)",
}

QSS_NAME = "assistant_styles.qss"


def stylesheet_values(config) -> dict[str, str]:
    values = dict(TOKENS)
    values.update(ACCENT=PRIMARY, ACCENT_SOFT=PRIMARY_SOFT, ACCENT_DEEP=PRIMARY_DEEP)
    return values


def apply_tokens(template: str, values: dict[str, str]) -> str:
    """把 ``__NAME__`` 换成色值（长名先换，避免 ``PRIMARY`` 吃掉 ``PRIMARY_SOFT``）。"""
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
