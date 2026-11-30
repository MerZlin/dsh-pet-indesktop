# -*- coding: utf-8 -*-
"""「高级 › 工具管理」这个二级页 + 导航几何（设置页重构 B6，规格 §1.6 / §6.1 / §6.3）。

## 修的是哪一个缺陷

`pet/assistant/panel.py::AssistantPanel._build_header` 把高级页那颗「管理…」接到 `settings_host.open_category("skills")`；原来
`skills` 是一个并列分类，`select()` 把 `_current` 写成 `skills`，而 `_sync_nav` 只认 4 个
按钮 ⇒ **左列一个都不高亮**，页头却写着「工具管理」。用户没法回答"我现在在哪"。

规格 §1.6 的裁决：`skills` 变成「高级」的二级页。本文件钉住四件事：

1. 从高级页点「管理…」进来：左列高亮**「高级」**（且只有它）、页标题含「工具管理」、
   页头有一枚「返回高级」，点它回到高级页；
2. `open_category("skills")` 从外部进来等价（"左列无高亮"那个缺陷不许回来）；
3. 导航宽 == `theme.SETTINGS_NAV_WIDTH`（176）、宿主边距 == `theme.SETTINGS_PAGE_PAD`（24）；
4. 1440 / 940 / 860 三档设置区**都没有横向滚动条**，1440 档内容列真的拿到 720；
5. 能力与工具页**不再有 `QTableWidget`**（全页扫类型），技能 / 外部工具两张仍在。
"""
from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402

pytest.importorskip("PySide6")

from PySide6.QtWidgets import QAbstractButton, QTableWidget, QWidget  # noqa: E402

from pet.assistant import agent_pages, settings_copy, theme  # noqa: E402
from pet.assistant.settings_host import CATEGORY_DRAWER, CATEGORY_SKILLS  # noqa: E402
from tests.test_assistant_settings_simplified import app  # noqa: E402
from tests import test_assistant_settings_simplified  # noqa: E402

panel = test_assistant_settings_simplified.panel


def _nav_items(host):
    return host.nav.findChildren(QAbstractButton, "assistant-settings-nav-item")


def _checked_keys(host):
    return [button.category_key for button in _nav_items(host) if button.isChecked()]


def _current_items(host):
    return [button for button in _nav_items(host) if button.property("active") is True]


# ---------------------------------------------------------------------------
# 1. 从高级页点「管理…」进二级页
# ---------------------------------------------------------------------------


def test_the_tools_page_is_a_subpage_of_advanced_and_the_nav_stays_on_advanced(panel):
    host = panel.settings_host
    host.select(CATEGORY_DRAWER)
    app.processEvents()

    panel.settings_drawer._manage_btn.click()
    app.processEvents()

    assert host.subpage() == CATEGORY_SKILLS
    assert host.current_category() == CATEGORY_DRAWER, (
        "`_current` 被写成了 skills —— 那正是「左列无高亮」的成因")
    # 左列：高亮的是「高级」，而且只有它（不是 0 个，也不是 2 个）
    assert _checked_keys(host) == [CATEGORY_DRAWER], _checked_keys(host)
    assert [button.category_key for button in _current_items(host)] == [CATEGORY_DRAWER]
    advanced = _current_items(host)[0]
    assert advanced.accessibleName() == f"{settings_copy.PAGE_ADVANCED}（当前）"

    # 页内的二级页面包屑 `高级 · 工具管理` + 左侧那枚「返回高级」
    # （页标题本身是面板页头的「助手设置」，不归本宿主——见模块 docstring「页头与页标题
    # 不归本模块」）。
    assert host._subpage_crumb.text() == settings_copy.ADVANCED_SUBPAGE_TOOLS
    assert "工具管理" in host._subpage_crumb.text()
    assert host._subpage_crumb.isVisibleTo(host)
    assert host._back.isVisibleTo(host)
    assert host._back.text() == settings_copy.ADVANCED_BACK
    # 屏上真的换成「能力与工具」那一页（技能 / MCP 两张都在）
    window = host.ai_window()
    assert window.tabs.currentWidget() is window.capabilities_widget.widget

    host._back.click()
    app.processEvents()
    assert host.subpage() == "", "点「返回高级」没有回到一级页"
    assert host.current_category() == CATEGORY_DRAWER
    assert not host._subpage_crumb.isVisibleTo(host), (
        "一级页不该还挂着二级页的面包屑（那行「模型」出现两次就是这么来的）")
    assert host._subpage_crumb.text() == ""
    assert not host._back.isVisibleTo(host), "一级页的页头不该还挂着「返回高级」"
    assert _checked_keys(host) == [CATEGORY_DRAWER]
    assert panel.settings_drawer.isVisibleTo(host), "回到高级页时抽屉正文没有回来"


def test_open_category_from_outside_lands_on_the_same_subpage(panel):
    """`panel.py` 那一行 `open_category("skills")` 仍然合法：翻成「高级 + 二级页」。"""
    host = panel.settings_host
    host.open_category(CATEGORY_SKILLS)
    app.processEvents()

    assert host.current_category() == CATEGORY_DRAWER
    assert host.subpage() == CATEGORY_SKILLS
    assert _checked_keys(host) == [CATEGORY_DRAWER], (
        f"左列没有高亮（这就是那个旧缺陷）：{[b.category_key for b in _nav_items(host)]}")
    assert host._subpage_crumb.text() == settings_copy.ADVANCED_SUBPAGE_TOOLS
    assert host._back.isVisibleTo(host)


def test_switching_to_another_category_clears_the_subpage(panel):
    host = panel.settings_host
    host.open_category(CATEGORY_SKILLS)
    app.processEvents()
    host.select("memory")
    app.processEvents()
    assert host.subpage() == ""
    assert host.current_category() == "memory"
    assert _checked_keys(host) == ["memory"]
    assert not host._back.isVisibleTo(host)


# ---------------------------------------------------------------------------
# 2. 几何：导航 176、边距 24
# ---------------------------------------------------------------------------


def test_the_nav_width_and_the_host_padding_come_from_the_theme_tokens(panel):
    """导航定宽 176、页边距只由**页面自己**给一次（B7：宿主不再叠第二圈 24）。

    改前宿主与每一页各加一圈 `SETTINGS_PAGE_PAD`，940 窗口下横向白丢 48px；现在宿主的横向
    内距是 0，那一圈留白只有 `SettingsPage` 一个出处。判据因此从"宿主边距等于令牌"改成
    "宿主横向 0 + 页面外距等于令牌"——令牌仍是唯一来源，只是不再算两遍。
    """
    host = panel.settings_host
    assert theme.SETTINGS_NAV_WIDTH == 176
    # 2026-11-21 设置批：左列宽 = **常驻侧栏实宽**（设置页站在侧栏那条带子上，
    # 所以正文左缘才与对话正文对齐）；主题里的 176 是下限，不再是绝对值。
    assert host.nav.width() == theme.SETTINGS_NAV_WIDTH, (
        host.nav.width(), host._rail.width())
    assert (host.nav.minimumWidth() == host.nav.maximumWidth()
            == theme.SETTINGS_NAV_WIDTH), (
        "导航是定宽的：只设 width 会被布局拉伸，那 220 → 176 就白改了")
    margins = host._body.widget().layout().contentsMargins()
    assert theme.SETTINGS_PAGE_PAD == 24
    assert (margins.left(), margins.right()) == (0, 0), margins
    host.select(CATEGORY_DRAWER)
    app.processEvents()
    page_margins = panel.settings_drawer.outer.contentsMargins()
    assert (page_margins.left(), page_margins.right()) == (
        theme.SETTINGS_PAGE_PAD, theme.SETTINGS_PAGE_PAD), page_margins


@pytest.mark.parametrize("width", [1440, 940, 860])
def test_the_settings_area_never_scrolls_sideways(panel, width):
    """三档窗口下设置区都没有横向滚动条；内容列跟着可用宽度走、绝不超过 720。

    B6 之前 940 档内容列被挤到约 656（会话栏还占着 200）；B7 让设置页整页占满主区之后，
    940 档正好拿到 720 的上限、860 档才真的比上限窄——所以判据是"≤ 720 且窄端真的收缩"，
    横轴那条 `maximum() == 0` 一个字没松。
    """
    panel.resize(width, 900)
    app.processEvents()
    host = panel.settings_host
    for category in ("models", "exec", "memory", CATEGORY_DRAWER, CATEGORY_SKILLS):
        host.select(category)
        app.processEvents()
        bar = host._body.horizontalScrollBar()
        assert bar.maximum() == 0, (width, category, bar.maximum())
        # 同一个横轴也要量一眼：内容列真的跟着窗口收缩，而不是被撑在 720 上硬顶出去
        column = host._content.parentWidget()
        assert column.width() <= 720, (width, category, column.width())
        if width == 860:
            assert column.width() < 720, (width, category, column.width())


def test_the_content_column_reaches_the_full_width_at_1440(panel):
    panel.resize(1440, 900)
    app.processEvents()
    host = panel.settings_host
    host.select(CATEGORY_DRAWER)
    app.processEvents()
    column = host._content.parentWidget()
    assert column.width() == 720, (
        f"1440 档内容列只拿到 {column.width()}（导航收窄之后应该是 720）")
    # 二级页也在同一列里（换页不换轴）
    host.open_category(CATEGORY_SKILLS)
    app.processEvents()
    assert column.width() == 720


# ---------------------------------------------------------------------------
# 3. 能力与工具页：没有表格了，两张还在
# ---------------------------------------------------------------------------


def test_the_capabilities_page_has_no_table_left_and_keeps_both_lists(panel):
    host = panel.settings_host
    host.open_category(CATEGORY_SKILLS)
    app.processEvents()
    window = host.ai_window()
    page = window.capabilities_widget

    # 两张卡仍在（技能 + 外部工具）——`ToolTimingSettings` 那张已经迁到高级页
    assert [title for title, _ in page.pages] == [
        agent_pages.SKILLS_TAB_TITLE, agent_pages.MCP_TAB_TITLE]
    cards = [card for card in page.widget.findChildren(QWidget, "assistant-settings-card")
             if card.isVisible()]
    assert len(cards) == 2, len(cards)
    assert not hasattr(page, "timing"), "单回合最长 / 外部工具超时不许在这一页留第二个入口"

    # 全页扫类型：这一页（含两张列表本身）一个 `QTableWidget` 都没有
    assert page.widget.findChildren(QTableWidget) == []
    assert window.skills_widget.widget.findChildren(QTableWidget) == []
    assert window.mcp_widget.widget.findChildren(QTableWidget) == []
    # 行结构是真的：两页各有一份同一种列表
    assert window.skills_widget.list_rows.widget.objectName() == "assistant-capability-list"
    assert window.mcp_widget.list_rows.widget.objectName() == "assistant-capability-list"
