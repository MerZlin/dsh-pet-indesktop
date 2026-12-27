# -*- coding: utf-8 -*-
"""输入区尺寸：按真实文本布局自然增高，到上限后在框内滚动，且不遮消息。

高度量的是 `QTextDocument` 在**当前文本宽度**下的实际布局高度（与输入框内部
`QPlainTextEdit` 用同一套换行/行距），相对设计基准 `theme.COMPOSER_HEIGHT`
只增加多出来的行高；旧实现用 `QFontMetrics.boundingRect` 估算，中文自动换行
的行高偏低，最后一行被视口下沿裁掉。上限取窗口高度的 35% 与主题上限的较小值：
到顶（或被窄窗布局压回）时打开输入框自己的垂直滚动条，正文消息区继续保留
`decision_dock.MIN_MESSAGE_AREA` 的最小高度。
"""
from __future__ import annotations

import math

from PySide6.QtCore import Qt
from PySide6.QtGui import QTextDocument

from . import theme

#: 高度只量前这么多字符：超过上限反正就是上限，粘贴全文折叠后只算它那一行。
MEASURE_CHARS = 4000

#: 量高度时视口至少按这个宽度折行（窗口极窄时不让文本宽度变成 0）。
MIN_TEXT_WIDTH = 80


def _measure_text_height(text: str, font, option, width: float) -> float:
    doc = QTextDocument()
    doc.setDocumentMargin(0.0)
    doc.setDefaultFont(font)
    doc.setDefaultTextOption(option)
    doc.setTextWidth(max(1.0, float(width)))
    doc.setPlainText(text)
    return float(doc.documentLayout().documentSize().height())


def _text_of(input_widget) -> str:
    display = getattr(input_widget, "display_text", None)
    text = display() if callable(display) else input_widget.toPlainText()
    return str(text or "")[:MEASURE_CHARS] or " "


def _layout_width(input_widget) -> float:
    viewport = input_widget.viewport()
    doc_margin = float(input_widget.document().documentMargin())
    return max(MIN_TEXT_WIDTH, viewport.width() - 2.0 * doc_margin)


def _text_height(input_widget) -> float:
    return _measure_text_height(
        _text_of(input_widget), input_widget.font(),
        input_widget.document().defaultTextOption(), _layout_width(input_widget))


def _unclamped_height(input_widget) -> int:
    """相对单行基准 `COMPOSER_HEIGHT`，按多出来的真实行高增长（未夹上限）。"""
    text_height = math.ceil(_text_height(input_widget))
    single = _measure_text_height(
        " ", input_widget.font(), input_widget.document().defaultTextOption(),
        _layout_width(input_widget))
    extra = text_height - single
    if extra <= 0:
        return theme.COMPOSER_HEIGHT
    # 多行时 QPlainTextEdit 的滚动内容比「行高总和」多留 1px 光标余量。
    return theme.COMPOSER_HEIGHT + math.ceil(extra) + 1


def _bounded_height(composer, requested: int) -> int:
    limit = theme.COMPOSER_MAX_HEIGHT
    if composer is not None:
        limit = min(limit, int(composer.window().height() * .35))
    return max(theme.COMPOSER_HEIGHT, min(limit, requested))


def desired_height(composer, input_widget) -> int:
    """按当前文本与宽度算出输入区外壳应有的高度（夹在上下限之间）。"""
    return _bounded_height(composer, _unclamped_height(input_widget))


def sync_composer_height(composer, input_widget) -> int:
    """应用高度上限；装不下时打开内部滚动条，装得下时不显示幽灵滚动条。"""
    if composer is None or input_widget is None:
        return 0
    unclamped = _unclamped_height(input_widget)
    height = _bounded_height(composer, unclamped)
    if composer.minimumHeight() != height or composer.maximumHeight() != height:
        # 固定成量出来的高度：决策坞/预算变化时布局不能把输入区压到更低。
        composer.setFixedHeight(height)
        layout = composer.parentWidget().layout() if composer.parentWidget() is not None else None
        if layout is not None:
            layout.activate()
        if input_widget.textCursor().atEnd():
            input_widget.ensureCursorVisible()
    overflowing = unclamped > composer.height()
    policy = (Qt.ScrollBarPolicy.ScrollBarAsNeeded if overflowing
              else Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
    if input_widget.verticalScrollBarPolicy() != policy:
        input_widget.setVerticalScrollBarPolicy(policy)
    return height


__all__ = ["MEASURE_CHARS", "MIN_TEXT_WIDTH", "desired_height", "sync_composer_height"]
