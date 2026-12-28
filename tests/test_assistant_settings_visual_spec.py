import re

import pytest
from PySide6.QtCore import QPoint, Qt
from PySide6.QtGui import QColor, QFont, QFontMetrics, QPalette
from PySide6.QtTest import QSignalSpy, QTest
from PySide6.QtWidgets import (
    QAbstractButton, QAbstractScrollArea, QComboBox, QDoubleSpinBox, QFrame, QHBoxLayout, QLabel,
    QLineEdit, QScrollArea, QStyle, QStyleOptionComboBox, QStyleOptionSpinBox, QWidget,
)

from pet.assistant import settings_copy, settings_visual, theme
from pet.assistant.chrome import Chevron
from pet.assistant.settings_host import CATEGORY_SKILLS
from pet.assistant.settings_rows import SETTINGS_SCROLL_SLOT, SettingsGroup
from pet.assistant.theme import FAIL_TEXT
from tests.test_assistant_settings_simplified import app
from tests import test_assistant_settings_simplified
import sys

def _settings_rule(fragment: str) -> dict[str, str]:
    """`settings_visual.stylesheet()` 里选择器含 `fragment` 那一条的声明表（B7 起规则只住 qss）。"""
    text = "\n".join(line.split("/*")[0] for line in settings_visual.stylesheet().splitlines())
    for chunk in text.split("}"):
        if "{" not in chunk:
            continue
        selector, _, body = chunk.partition("{")
        if fragment not in " ".join(selector.split()):
            continue
        decls = {}
        for part in body.split(";"):
            if ":" in part:
                prop, _, value = part.partition(":")
                decls[prop.strip().lower()] = value.strip()
        return decls
    raise AssertionError(f"qss 里没有选择器含 {fragment!r} 的规则")


def _rect(widget, root):
    return widget.rect().translated(widget.mapTo(root, QPoint()))


def _models(panel):
    host = panel.settings_host
    window = host.ai_window()
    return host, window


# ------------------------------------------------ 页脚钉在底部（B7b 修的那处可用性缺陷）
#: 用户在真实使用里就是好几个模型：七个模型时模型页比滚动区视口高出一大截（实测页高
#: 1063 / 滚动视口 614），页脚还在页面里时那枚「保存」落在滚动区底部之外
#: （原话「现在还没法保存」）。
PINNED_FOOTER_EXTRA_MODELS = 6


# ---------------------------------------------------------------- 高级页两枚控件的原生箭头
def _dark_pixels(image, rect):
    """`rect`（控件内坐标）里的深色像素数：原生箭头画上去就一定会留下它，自绘折角藏起来
    之后这里应当只剩背景。"""
    return sum(1 for y in range(rect.top(), rect.bottom() + 1)
               for x in range(rect.left(), rect.right() + 1)
               if image.pixelColor(x, y).lightness() < 200)


# ---------------------------------------------------------------- 四页同一条横轴（B7c）
#: 四页：模型 / 对话偏好 / 记忆 / 高级。它们各自是一个 `SettingsPage`，各自住在一个
#: `settings_rows.settings_scroll` 里。
AXIS_CATEGORIES = ("models", "exec", "memory", "drawer")


def _x_edges(widget, root):
    """控件在 `root` 坐标系里的左右缘（右缘是"最后一个像素的右边"，即 left + width）。"""
    left = widget.mapTo(root, QPoint(0, 0)).x()
    return left, left + widget.width()


def _header_band(host, category):
    """切到这一页，量出（页头那一行的左右缘，当前页组面的左右缘）。

    页头那一行 = `ContentAxis` 布局里那块控件（标题 / 返回 / 回执都住在它里面），量的是
    真控件而不是"按公式算出来的边"，所以滚动条、边距、轴长任一处漂了都会红。
    """
    host.select(category)
    app.processEvents()
    header = host.header.layout().itemAt(0).widget()
    page = host._axis_page()
    assert page is not None, category
    outer_band = page.findChild(QWidget, "modelProviderWorkspace")
    if outer_band is not None:
        band = _x_edges(outer_band, host)
        return _x_edges(header, host), band, page
    faces = [group for group in page.groups if group.isVisible()]
    assert faces, (category, "这一页没有可见组面，无法判页头对齐")
    band_left = min(_x_edges(group, host)[0] for group in faces)
    band_right = max(_x_edges(group, host)[1] for group in faces)
    return _x_edges(header, host), (band_left, band_right), page


# ---------------------------------------------------------------- 内容列在可用区域的中线（B7d）
#: 四档窗口宽：1440 有富余（块居中）、960 / 940 刚好放下 720 的块、860 撑不住
#: （块撑满可用区域、偏移 0）。
COLUMN_TIERS = ((1440, 900), (960, 680), (940, 680), (860, 680))


def _faces(page, root):
    """这一页可见组面的左右缘（多个组取并集：四页里有的组会收起/隐藏）。

    用 `findChildren(SettingsGroup)` 而不是 `page.groups`：二级页（高级 › 工具管理）
    给回来的那一块不是 `SettingsPage`，但它下面同样是组面。
    """
    outer_band = page.findChild(QWidget, "modelProviderWorkspace")
    if outer_band is not None:
        return _x_edges(outer_band, root)
    faces = [group for group in page.findChildren(SettingsGroup) if group.isVisible()]
    assert faces, "这一页没有可见组面，量不到内容列"
    return (min(_x_edges(group, root)[0] for group in faces),
            max(_x_edges(group, root)[1] for group in faces))


def _scroll_around(widget):
    """`widget` 所住的那层滚动区（记忆页与三页各住一个 `settings_scroll`）。"""
    node = widget.parentWidget()
    while node is not None:
        if isinstance(node, QAbstractScrollArea):
            return node
        node = node.parentWidget()
    return None


# ------------------------- 2026-11-22 UI 收敛批（设计 §2 的机器判据）
def _luminance(colour: str) -> float:
    """相对亮度（WCAG 口径），用来判"读得出"而不是靠眼睛。"""
    def channel(value: float) -> float:
        value = value / 255.0
        return value / 12.92 if value <= 0.03928 else ((value + 0.055) / 1.055) ** 2.4

    colour = QColor(colour)
    return (0.2126 * channel(colour.red()) + 0.7152 * channel(colour.green())
            + 0.0722 * channel(colour.blue()))


def _contrast(first: str, second: str) -> float:
    a, b = sorted((_luminance(first), _luminance(second)), reverse=True)
    return (a + 0.05) / (b + 0.05)


def test_the_twelve_px_settings_copy_is_readable_on_white():
    """12px 说明 / 状态 / 页脚文字用 `INK_3`，不用 `INK_4`（设计 §2 / 验收第 5 条）。

    白底上 `INK_4 #8A9099` 只有 3.22:1，`INK_3 #5F6775` 是 4.97:1。改前这两处（以及
    `assistant-settings-help` 那一族）全是 `INK_4`——"说明"是**要读的一句话**，不是元信息。
    """
    for selector in ("QLabel#settingHint", "QLabel#settingDetail",
                     "QLabel#settings-page-footer", "QLabel#assistant-settings-help"):
        rule = _settings_rule(selector)
        assert rule["color"].upper() == theme.INK_3.upper(), (selector, rule)
        assert _contrast(rule["color"], theme.FIELD) >= 4.5, (selector, rule)
    assert _contrast(theme.INK_3, theme.FIELD) >= 4.5
    assert _contrast(theme.INK_4, theme.FIELD) >= 4.5


def test_the_switch_off_state_reads_as_off_and_not_as_disabled():
    """关态开关**看得出是关**（设计 §2 / 验收第 5 条）。

    改前轨道是 `theme.LINE`(#E3E0D9 on #FFFFFF ≈1.16:1)、滑块是纯白：整枚开关在白底上
    只剩一点影子，读起来与被禁用是同一个意思。现在轨道 `LINE_STRONG`、滑块一圈 `INK_4`
    描边——判据是"轨道与滑块各自与白底有可分辨的差"。
    """
    from PySide6.QtGui import QPainter, QPixmap

    for checked in (False, True):
        canvas = QPixmap(36, 28)
        canvas.fill(QColor(theme.FIELD))
        painter = QPainter(canvas)
        settings_visual.paint_switch(painter, checked, False, y=4)
        painter.end()
        image = canvas.toImage()
        # 滑块站在另一头：取轨道**露出来**的那一半
        track = QColor(image.pixelColor(6 if checked else 30, 14)).name()
        if checked:
            assert track.upper() == theme.PRIMARY.upper(), track
            continue
        assert track.upper() == theme.LINE_STRONG.upper(), track
        assert _contrast(track, theme.FIELD) >= 1.3, track
        # 滑块那一圈（`INK_4`）必须在白底上读得出来：取滑块那一格里最暗的像素，
        # 抗锯齿会把它画成几个中间色，所以判"最暗的那一点足够深"，不判某个精确像素
        darkest = min(
            (QColor(image.pixelColor(x, y)).name()
             for x in range(2, 19) for y in range(6, 23)),
            key=_luminance,
        )
        assert _contrast(darkest, theme.FIELD) >= 2.5, darkest
        assert _contrast(darkest, theme.INK_4) <= 1.6, darkest
