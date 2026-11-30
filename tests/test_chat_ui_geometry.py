# -*- coding: utf-8 -*-
"""UI-1 几何与阅读契约（先红用例）。

设计：``docs/ASSISTANT-UI-DESIGN-2026-10-26.md`` §4.1 / §4.2 / §5.1 / §5.4。

本文件钉的是**排版几何**这一层的公开行为，改前不成立：

- 正文列有上限（720px，65–75ch 量级），窗口继续变宽时**居中**而不是无限拉长；
- 消息区与输入区**共享同一条内容轴**（左右边距相等），不再一个 76 一个 20；
- 窄窗退到最小侧边距，紧凑布局用更小的边距但同样共享轴；
- 用户气泡有最大宽度（500px），视觉重量低于肥鱼回合。

不测视觉细节（字号/颜色/字体）：那些由 QSS 承载，属截图自审范围，不拿
``font-size`` 字符串冒充验收。
"""

from __future__ import annotations

import pytest
from PySide6.QtWidgets import QApplication

from pet.chat import widgets as chat_widgets


def _window(tmp_path, width: int, height: int = 700):
    from pet.chat.widgets import ChatWindow
    from pet.config import Config

    app = QApplication.instance() or QApplication([])
    window = ChatWindow(Config(tmp_path), "shenshen")
    window.resize(width, height)
    window.show()
    app.processEvents()
    return app, window


def _settle(app, window) -> None:
    app.processEvents()
    window.resizeEvent(None) if False else None
    app.processEvents()


def test_content_column_is_capped_on_wide_windows(tmp_path):
    """宽窗（1460）：助手气泡不再跟着窗口无限变宽，上限就是内容列。"""
    cap = chat_widgets.CONTENT_MAX_WIDTH
    app, window = _window(tmp_path, 1460)
    try:
        bubble = window._add("assistant", "很长的回复" * 40)
        app.processEvents()
        assert bubble.width() <= cap + 4, f"{bubble.width()} > {cap}"
        assert bubble.width() >= cap - 40, f"内容列没吃满上限：{bubble.width()}"
    finally:
        window.close()
        app.processEvents()


def test_wide_window_centers_the_content_column(tmp_path):
    """宽窗：左右边距相等且大于最小侧轴（居中，不是靠左顶死）。"""
    app, window = _window(tmp_path, 1460)
    try:
        margins = window.message_host_layout.contentsMargins()
        assert margins.left() == margins.right(), margins
        assert margins.left() > chat_widgets.CONTENT_SIDE_MARGIN, (
            "窗口比内容列宽时，多出来的宽度必须变成两侧留白")
    finally:
        window.close()
        app.processEvents()


def test_narrow_window_falls_back_to_the_minimum_axis(tmp_path):
    """窄窗（刚过紧凑阈值）：不再有 76px 的奢侈边距，退到最小内容轴。"""
    app, window = _window(tmp_path, chat_widgets.COMPACT_BREAKPOINT + 40)
    try:
        assert window._compact_layout is False
        margins = window.message_host_layout.contentsMargins()
        assert margins.left() == chat_widgets.CONTENT_SIDE_MARGIN, margins
        assert margins.right() == chat_widgets.CONTENT_SIDE_MARGIN, margins
    finally:
        window.close()
        app.processEvents()


def test_composer_shares_the_axis_with_messages(tmp_path):
    """输入区与消息区共享同一条内容轴：左边距逐像素相等。"""
    app, window = _window(tmp_path, 1460)
    try:
        message_left = window.message_host_layout.contentsMargins().left()
        composer_left = window.composer_card_layout.contentsMargins().left()
        assert composer_left == message_left, (composer_left, message_left)
    finally:
        window.close()
        app.processEvents()


def test_compact_layout_shares_one_axis_too(tmp_path):
    """紧凑布局：空间不够时退到小边距，但消息与输入仍然同轴（现状是 22 对 20）。"""
    app, window = _window(tmp_path, chat_widgets.COMPACT_BREAKPOINT - 120)
    try:
        assert window._compact_layout is True
        message_left = window.message_host_layout.contentsMargins().left()
        composer_left = window.composer_card_layout.contentsMargins().left()
        assert message_left == chat_widgets.COMPACT_SIDE_MARGIN, message_left
        assert composer_left == message_left, (composer_left, message_left)
    finally:
        window.close()
        app.processEvents()


def test_compact_layout_still_respects_the_content_cap(tmp_path):
    """紧凑但装得下：860px 窗口的正文列不许超过上限（不许因为侧栏收抽屉就放宽）。"""
    app, window = _window(tmp_path, chat_widgets.COMPACT_BREAKPOINT - 20)
    try:
        assert window._compact_layout is True
        bubble = window._add("assistant", "正文" * 200)
        app.processEvents()
        assert bubble.width() <= chat_widgets.CONTENT_MAX_WIDTH + 4, bubble.width()
        margins = window.message_host_layout.contentsMargins()
        assert margins.left() > chat_widgets.COMPACT_SIDE_MARGIN, margins
    finally:
        window.close()
        app.processEvents()


def test_user_bubble_is_capped_below_the_assistant_column(tmp_path):
    """用户气泡有独立上限（500px），不会和助手正文一样宽。"""
    cap = chat_widgets.USER_BUBBLE_MAX_WIDTH
    app, window = _window(tmp_path, 1460)
    try:
        bubble = window._add("user", "用户说的话" * 80)
        app.processEvents()
        assert bubble.width() <= cap + 2, f"{bubble.width()} > {cap}"
        assert bubble.width() < window._bubbles[0].maximumWidth() + 1
    finally:
        window.close()
        app.processEvents()


def test_header_title_shares_the_axis(tmp_path):
    """顶栏标题落在同一条内容轴上（改前固定 20px，与正文差 93px）。"""
    app, window = _window(tmp_path, 1460)
    try:
        title_left = window.title_layout.contentsMargins().left()
        assert title_left == window.message_host_layout.contentsMargins().left(), title_left
    finally:
        window.close()
        app.processEvents()


def test_user_bubble_does_not_collapse_into_fragments(tmp_path):
    """短消息不碎行：宽度至少 220px（改前 1200px 窗口下被压到 141px、折成 5 行）。"""
    app, window = _window(tmp_path, 1200)
    try:
        bubble = window._add("user", "帮我看看这个音色配置")
        app.processEvents()
        assert bubble.width() >= 220, bubble.width()
        assert bubble.width() <= chat_widgets.USER_BUBBLE_MAX_WIDTH + 2
    finally:
        window.close()
        app.processEvents()


def test_long_user_message_stops_at_the_cap(tmp_path):
    """长消息撞上限而不是无限拉宽：显式折叠的长文本停在 500px。"""
    cap = chat_widgets.USER_BUBBLE_MAX_WIDTH
    app, window = _window(tmp_path, 1460)
    try:
        bubble = window._add("user", "这是一段足够长的用户消息" * 12)
        app.processEvents()
        assert bubble.width() <= cap + 2, bubble.width()
    finally:
        window.close()
        app.processEvents()


@pytest.mark.parametrize("width", [900, 1100, 1460])
def test_content_column_never_exceeds_the_cap(tmp_path, width):
    """90…1460 全区间：内容列恒 ≤ 上限（宽度变化不得让正文越过上限）。"""
    app, window = _window(tmp_path, width)
    try:
        bubble = window._add("assistant", "正文" * 200)
        app.processEvents()
        assert bubble.width() <= chat_widgets.CONTENT_MAX_WIDTH + 4
    finally:
        window.close()
        app.processEvents()
