# -*- coding: utf-8 -*-
"""常驻侧栏骨架回接（2026-11-01，本版唯一一刀 UI 结构回退）。

ops5.5 评审的结论是"单列外壳丢了导航"，本版按 10-26 的常驻侧栏骨架回接，但一条新
能力都不许丢：改名/删除/搜索、草稿与滚动/焦点恢复、忙时导航、设置与任务记录页。

**红测试先行的理由**：这里钉的是**导航与几何行为**（宽度、接缝、入口位置、点一条会话
真的换会话、输入区两种状态同一个底部、用户气泡贴右），不是 QSS 字符串。只有行为红过
一次、改完再绿，才能证明"回接骨架"不是一次重新排版。

被本文件取代的旧断言（原文保留在各用例 docstring 里）：A1 的"没有常驻侧栏 / 顶栏三个
入口 / 整页历史"那一组——它们记录的是当时那一版的决定，本版按评审把结构回退。
"""
from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402
from PySide6.QtCore import QPoint, Qt  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QPushButton  # noqa: E402

from pet.assistant import theme  # noqa: E402
from tests.test_assistant_panel import (  # noqa: E402
    _panel,
    _pump_deferred,
    _send,
    app,
)


def _showing(panel, width: int, height: int):
    panel.resize(width, height)
    panel.show()
    app.processEvents()
    return panel


def _top_in_rail(panel, widget) -> int:
    """控件顶端在侧栏坐标系里的 y（几何断言走 Qt 自己的映射，不读布局内部状态）。"""
    return widget.mapTo(panel.sidebar, QPoint(0, 0)).y()


def _composer_top_in_page(panel) -> int:
    return panel.composer.mapTo(panel.conversation_page, QPoint(0, 0)).y()


def _blocks(sheet: str) -> list[tuple[str, dict[str, str]]]:
    """(选择器, {属性: 值})：QSS 没有嵌套块，按 `}` 逐条切即可。"""
    import re

    cleaned = re.sub(r"/\*.*?\*/", "", sheet, flags=re.S)
    out: list[tuple[str, dict[str, str]]] = []
    for chunk in cleaned.split("}"):
        if "{" not in chunk:
            continue
        selector, _, body = chunk.partition("{")
        decls: dict[str, str] = {}
        for part in body.split(";"):
            if ":" not in part:
                continue
            prop, _, value = part.partition(":")
            decls[prop.strip().lower()] = value.strip()
        out.append((" ".join(selector.split()), decls))
    return out


# ============================================================ 一、宽度与接缝
def test_the_sidebar_width_is_208_and_200_on_the_narrow_end():
    """宽度策略是**纯函数**：208，860–1099 收 200，不给第三档。

    为什么上限写在 1099：这一版的三档截图里 860 与 940 都是窄端（200），1100 起才回到
    208；把它写成纯函数，几何测试与 QSS 之外的自绘零件读的是同一处真值。
    """
    from pet.assistant.sidebar import sidebar_width

    assert sidebar_width(1200) == 208
    assert sidebar_width(1100) == 208, "1100 已经越过窄端"
    assert sidebar_width(1099) == 200
    assert sidebar_width(940) == 200, "940 是基准窄窗"
    assert sidebar_width(860) == 200
    assert sidebar_width(800) == 200, "比设计下限还窄也只有 200 这一档"


@pytest.mark.parametrize(
    "width,height,expected",
    ((860, 580, 200), (940, 680, 200), (1099, 680, 200),
     (1100, 680, 208), (1200, 800, 208)),
)
def test_the_standing_sidebar_keeps_its_width_and_the_main_area_starts_at_its_edge(
        tmp_path, width, height, expected):
    """侧栏贯穿整窗高度，主区紧贴它的右缘（两列之间只有 1px 接缝，没有空隙）。"""
    panel, _service, _cfg = _panel(tmp_path)
    try:
        _showing(panel, width, height)
        rail = panel.sidebar
        assert rail.isVisible(), "常驻侧栏必须一直在屏上"
        assert rail.objectName() == "assistant-rail"
        assert rail.width() == expected, f"{width} 宽窗下侧栏是 {rail.width()}px"
        assert panel.main_frame.width() > 0
        # 两列是兄弟，同高；主区左缘 = 侧栏右缘 + 1px 接缝
        assert rail.height() == panel.main_frame.height()
        assert panel.main_frame.geometry().left() == rail.geometry().right() + 1
        # 主区仍然在窗口里（没有被侧栏挤出外框）
        assert panel.main_frame.width() >= theme.MAIN_MIN_WIDTH
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_the_sidebar_paints_canvas_and_the_main_area_stays_white(tmp_path):
    """侧栏是 CANVAS、主区是 SURFACE、两者之间 1px BORDER：三种表面各归各位。

    只判**上屏的那一份样式表**（令牌已替换），不判模板文本——所以色值漂了会红。
    """
    panel, _service, _cfg = _panel(tmp_path)
    try:
        sheet = panel.styleSheet()
        blocks = dict(_blocks(sheet))
        rail = blocks.get("QFrame#assistant-rail")
        assert rail is not None, "侧栏没有自己的样式块"
        assert rail.get("background") == theme.CANVAS
        assert rail.get("border-right") == f"1px solid {theme.BORDER}"
        main = blocks.get("QFrame#assistant-main")
        assert main is not None and main.get("background") == theme.SURFACE
    finally:
        panel.deleteLater()
        _pump_deferred()


# ============================================================ 二、侧栏里有什么
def test_the_sidebar_carries_brand_new_chat_search_list_and_the_two_bottom_entries(tmp_path):
    """五块内容按顺序落在侧栏里：品牌 → 新对话 → 搜索 → 会话列表 → 底部两个入口。

    这一条同时钉住"底部"这件事：入口贴着侧栏下沿，而且排在会话列表下面。

    2026-11-11 D3.3 第 7 条改写：底部从三颗变两颗——「旧数据迁移」是一次性维护动作，
    不该与「设置」「任务记录」平级常驻，入口搬进设置页高级一层。旧断言读的
    `rail.migration_button` 现在**不存在**，这是本批要钉的新事实。
    """
    panel, _service, _cfg = _panel(tmp_path)
    try:
        _showing(panel, 940, 680)
        rail = panel.sidebar
        assert rail.wordmark.text() == "肥鱼助手"
        assert rail.brand_mark.objectName() == "assistant-pet-avatar"
        assert rail.brand_mark.width() == theme.AVATAR_BRAND == 36

        assert rail.new_session_button.objectName() == "assistant-new-session"
        assert "新对话" in rail.new_session_button.text()

        assert rail.session_search.objectName() == "assistant-session-search"
        assert rail.session_search.placeholderText() == "搜索会话"
        assert panel.session_search is rail.session_search, "搜索框就是侧栏那一个（不复制第二份）"
        assert panel.session_list is rail.session_list
        assert rail.session_list.objectName() == "assistant-session-list"
        assert rail.sessions_heading.text() == "会话"

        assert rail.settings_button.objectName() == "assistant-rail-settings"
        assert rail.settings_button.text() == "设置"
        assert rail.task_log_button.objectName() == "assistant-rail-tasklog"
        assert rail.task_log_button.text() == "任务记录"
        # D3.3：侧栏不再有迁移入口（搬进设置页高级一层，见 test_assistant_migration_ui）
        assert not hasattr(rail, "migration_button")

        order = [
            _top_in_rail(panel, widget) for widget in (
                rail.brand_mark, rail.new_session_button, rail.session_search,
                rail.sessions_heading, rail.session_list, rail.settings_button,
            )
        ]
        assert order == sorted(order), order
        # 列表吃掉中间所有的空：底部入口贴在侧栏下沿（最后一条是任务记录）
        tail = (rail.task_log_button.mapTo(rail, rail.task_log_button.rect().bottomLeft()).y())
        assert rail.height() - tail <= 16, f"底部入口离下沿 {rail.height() - tail}px"
        assert _top_in_rail(panel, rail.settings_button) < _top_in_rail(
            panel, rail.task_log_button)
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


# ============================================================ 三、顶栏与整页历史
def test_the_header_no_longer_carries_new_chat_history_or_more(tmp_path):
    """顶栏只剩会话标题（+ 事实/态标）：三个入口搬走了，页栈里没有历史页。

    被取代的旧断言：`test_a1_the_body_has_no_standing_rail_and_the_header_carries_the_three_entries`
    里的"顶栏三个文字按钮 + 更多菜单里两条 + page_stack.count() == 4"。
    """
    panel, _service, _cfg = _panel(tmp_path)
    try:
        _showing(panel, 940, 680)
        for name in ("history_button", "more_button"):
            assert not hasattr(panel, name), f"顶栏的 {name} 已经撤掉"
        texts = [button.text() for button in panel.header.findChildren(QPushButton)]
        for gone in ("新对话", "历史", "更多"):
            assert gone not in texts, (gone, texts)
        assert panel.page_stack.count() == 4, "对话 + 设置 + 任务记录 + 旧数据迁移"
        names = [panel.page_stack.widget(index).objectName() for index in range(4)]
        assert names == [
            "assistant-page-conversation",
            "assistant-page-settings",
            "assistant-page-task-log",
            "assistant-page-migration",
        ], names
        with pytest.raises(ValueError):
            panel._show_page("history")
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_the_search_entry_stays_alive_without_a_whole_page(tmp_path):
    """`open_history()` 保留为"去搜会话"这一条活路径：不切页，焦点进搜索框。

    旧断言是"切到 history 页 + 「返回对话」把它退回对话页"。侧栏常驻之后搜索一直在
    眼前，切一整页去看一个输入框才是多余的那一步。
    """
    panel, _service, _cfg = _panel(tmp_path)
    try:
        _showing(panel, 940, 680)
        assert panel.current_page() == "conversation"
        panel.open_history()
        app.processEvents()
        assert panel.current_page() == "conversation", "搜索不再切页"
        assert panel.session_search.hasFocus(), "焦点要落到搜索框里"
        assert panel.session_search.isVisible()
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


# ============================================================ 四、导航能力不丢
def test_a_row_click_switches_the_conversation_while_the_sidebar_stands(tmp_path):
    """点侧栏里的一条会话真的切过去，而且切完仍停在对话页。

    侧栏常驻之后"选中一条就回对话页"这条老规矩必须保留：选中动作发生在侧栏里，
    不是发生在历史页里，所以回对话页这一步不能跟着历史页一起消失。
    """
    panel, service, _cfg = _panel(tmp_path)
    try:
        _showing(panel, 940, 680)
        first = panel.current_session_id()
        rid = _send(panel, service, "第一条会话")
        service.finished.emit(rid, "好")
        _pump_deferred()
        assert panel._busy is False
        panel.new_session()
        _pump_deferred()
        second = panel.current_session_id()
        assert first and second and first != second
        rid = _send(panel, service, "第二条会话")
        service.finished.emit(rid, "好")
        _pump_deferred()

        panel.refresh_sessions()
        app.processEvents()
        rows = {
            str(panel.session_list.item(index).data(Qt.ItemDataRole.UserRole)): index
            for index in range(panel.session_list.count())
            if panel.session_list.item(index).data(Qt.ItemDataRole.UserRole)
        }
        assert first in rows, rows
        panel.open_settings()
        app.processEvents()
        panel.session_list.setCurrentRow(rows[first])
        _pump_deferred()
        assert panel.current_session_id() == first
        assert panel.current_page() == "conversation", "选中一条就回对话看它"
        assert panel.rail_visible() is True, "侧栏常驻：会话列表一直在屏上"
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_the_two_bottom_entries_open_pages_and_never_go_grey_while_busy(tmp_path):
    """忙时导航不丢：底部两个入口任何时候都能点，页上「返回对话」与「停止」都在。

    旧断言读的是「更多 › 设置 / 任务记录」两条 action；入口搬进侧栏底部之后，
    "忙时不许置灰"这条判据原样保留。
    """
    panel, service, _cfg = _panel(tmp_path)
    try:
        _showing(panel, 940, 680)
        _send(panel, service, "长任务")
        assert panel._busy is True
        rail = panel.sidebar
        assert rail.settings_button.isEnabled(), "忙时「设置」入口不许置灰"
        assert rail.task_log_button.isEnabled(), "忙时「任务记录」入口不许置灰"
        rail.settings_button.click()
        app.processEvents()
        assert panel.current_page() == "settings"
        assert panel.page_back_button().isEnabled()
        rail.task_log_button.click()
        app.processEvents()
        assert panel.current_page() == "task_log"
        assert panel.page_back_button().isEnabled()
        panel.page_back_button().click()
        app.processEvents()
        assert panel.current_page() == "conversation"
        assert not panel.stop_button.isHidden(), "回到对话页，停止键还在输入区"
    finally:
        panel.close()
        if service.worker is not None:
            service.worker.running = False
        panel.deleteLater()
        _pump_deferred()


def test_the_settings_entry_reports_an_unsaved_draft(tmp_path):
    """未保存标记挂在**侧栏那颗设置入口**上（入口搬了，标记跟着搬，不许多一个）。"""
    panel, _service, _cfg = _panel(tmp_path)
    try:
        _showing(panel, 940, 680)
        rail = panel.sidebar
        assert rail.settings_button.text() == "设置"
        panel._on_settings_unsaved(True)
        assert "未保存" in rail.settings_button.text()
        assert "未保存" in rail.settings_button.toolTip()
        panel._on_settings_unsaved(False)
        assert rail.settings_button.text() == "设置"
        assert panel.windowTitle() == "肥鱼助手"
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


# ============================================================ 五、输入区固定在底部
@pytest.mark.parametrize("width,height", ((860, 580), (940, 680), (1200, 800)))
def test_the_composer_sits_at_the_bottom_in_both_states(tmp_path, width, height):
    """输入框在**所有状态**都贴底：空态与有消息时同一个位置，一位都不许跳。

    被取代的旧断言：`test_the_same_composer_lifts_under_the_start_block_and_comes_back_down`
    里"空态输入区顶端进到页高 80% 以内、上下留白相等、空态与消息态相差 40px 以内"。
    新判据更严：两种状态下**顶端 y 完全相等**（同一个底部），空态只是欢迎块留在上面。
    """
    panel, service, _cfg = _panel(tmp_path)
    try:
        _showing(panel, width, height)
        assert panel.empty_state_visible()
        page = panel.conversation_page
        empty_top = _composer_top_in_page(panel)
        assert 100.0 * empty_top / page.height() > 82.0, (
            f"{width}×{height}：空态输入区没贴底（{empty_top}/{page.height()}）")
        assert page.height() - (empty_top + panel.composer.parent().height()) <= 48

        rid = _send(panel, service, "把下载文件夹的截图归档一下")
        app.processEvents()
        assert not panel.empty_state_visible()
        message_top = _composer_top_in_page(panel)
        assert message_top == empty_top, (
            f"{width}×{height}：输入区从 {empty_top} 跳到了 {message_top}")

        service.finished.emit(rid, "归档完了。")
        _pump_deferred()
        panel.new_session()
        _pump_deferred()
        assert panel.empty_state_visible()
        assert _composer_top_in_page(panel) == empty_top, "回到空态仍是同一个底部"
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


# ============================================================ 六、用户气泡
def test_a_user_message_is_a_right_aligned_soft_bubble(tmp_path):
    """用户消息右对齐软气泡（PRIMARY_SOFT 底 + 四角 12），助手仍然无卡。

    被取代的旧断言：A3 的"用户是左引文（左对齐 + 左侧 3px 竖线 + 只有右侧两个角圆）"。
    判据分两半：几何（气泡右缘贴内容轴右缘、行内先弹性后气泡）+ 上屏样式（软底、
    不再有那条 border-left、四角同一档圆角）。
    """
    panel, service, _cfg = _panel(tmp_path)
    try:
        _showing(panel, 940, 680)
        rid = _send(panel, service, "帮我看看下载文件夹")
        service.finished.emit(rid, "看完了")
        _pump_deferred()
        user, assistant = panel._bubbles[0], panel._bubbles[1]

        assert user.alignment() == "right"
        assert assistant.alignment() == "left"
        assert user._row.itemAt(0).spacerItem() is not None, "弹性在前 = 右对齐"
        assert user._row.itemAt(1).widget() is user.surface
        assert assistant._row.itemAt(0).widget() is assistant.avatar
        assert assistant._row.itemAt(1).widget() is assistant.surface

        viewport = panel.conversation.viewport()
        margins = panel.conversation_layout.contentsMargins()
        left = user.surface.mapTo(viewport, QPoint(0, 0)).x()
        right = left + user.surface.width()
        assert abs(right - (viewport.width() - margins.right())) <= 4, (
            f"气泡右缘 {right} 没有贴住内容轴右缘 {viewport.width() - margins.right()}")

        blocks = dict(_blocks(panel.styleSheet()))
        bubble = blocks['QFrame#assistant-bubble[role="user"]']
        # 用户气泡的浅底走令牌（2026-11-21 清账：`SINK`），不再抄字面色
        assert bubble.get("background").upper() == theme.SINK.upper(), bubble.get("background")
        assert "border-left" not in bubble, "软气泡不再用左侧竖线"
        assert bubble.get("border-radius") == "10px", "四个角同一档"
        assistant_rule = blocks['QFrame#assistant-bubble[role="assistant"]']
        assert assistant_rule.get("border") == "none", "助手仍然无卡"
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


# ============================================================ 七、ops5.5 复审尾巴
def _pixel_diff(first, second) -> int:
    """两张抓图之间**不同的像素个数**（同一控件、同一尺寸；只比画面）。"""
    a, b = first.toImage(), second.toImage()
    if (a.width(), a.height()) != (b.width(), b.height()):
        return max(a.width() * a.height(), b.width() * b.height())
    return sum(
        1
        for y in range(a.height())
        for x in range(a.width())
        if a.pixel(x, y) != b.pixel(x, y)
    )


def _near(hex_color: str, pixel: str, tolerance: int = 10) -> bool:
    """`pixel`（`#RRGGBB`）在 `hex_color` 的容差内（描边有抗锯齿，不要求逐位相等）。"""
    return all(
        abs(int(hex_color[index:index + 2], 16) - int(pixel[index:index + 2], 16))
        <= tolerance
        for index in (1, 3, 5)
    )


def test_the_new_session_button_shows_its_keyboard_focus(tmp_path):
    """P1（ops5.5 复审尾巴）：键盘焦点落在「新对话」上时，屏上必须看见一圈描边。

    复审的实测是"真实聚焦前后 **0 像素**不同"：这条规则当时只写在设置/任务记录那两颗
    入口上，`#assistant-new-session` 只有 hover / pressed / disabled 三种态，默认态又是
    `border: 1px solid transparent`，于是 `:focus` 在屏上等于什么都没画——Tab 走到这一行，
    用户看不出自己走到了哪里。

    判据分两半：① 焦点**真的**落在按钮上（否则这条测的是空气）；② 抓图逐像素比，
    差异必须够多，且按钮外沿出现主题主蓝（描边是主蓝，不是随便换个底色）。
    """
    panel, _service, _cfg = _panel(tmp_path)
    try:
        _showing(panel, 940, 680)
        panel.activateWindow()
        app.processEvents()
        button = panel.sidebar.new_session_button

        panel.input.setFocus(Qt.FocusReason.OtherFocusReason)
        app.processEvents()
        assert button.hasFocus() is False
        plain = button.grab()

        button.setFocus(Qt.FocusReason.TabFocusReason)
        app.processEvents()
        assert button.hasFocus() is True, "焦点没有落在「新对话」上，后半段无从谈起"
        focused = button.grab()

        diff = _pixel_diff(plain, focused)
        assert diff > 100, f"聚焦前后只有 {diff} 个像素不同：焦点描边在屏上不存在"

        image = focused.toImage()
        primary_pixels = sum(
            1
            for y in range(image.height())
            for x in range(image.width())
            if _near(theme.PRIMARY, "#%06X" % (image.pixel(x, y) & 0xFFFFFF), 24)
        )
        assert primary_pixels > 100, (
            f"聚焦态里只找到 {primary_pixels} 个主蓝像素：描边不是主蓝")

        # 失焦回到原样（描边不是"一旦画上就擦不掉"的残留）
        panel.input.setFocus(Qt.FocusReason.OtherFocusReason)
        app.processEvents()
        assert _pixel_diff(plain, button.grab()) == 0
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_the_session_search_does_not_double_pad_its_left_side(tmp_path):
    """P2（ops5.5 复审尾巴）：放大镜已经由 `addAction(LeadingPosition)` 画在框内，
    QSS 再留 26px 左内边距就是**第二份留白**——实测图标画到 23px，文字却从 50px 起。

    判据用 Qt 自己算出来的文字起点（`cursorRect(0).x()`），不是读 QSS 文本：
    有没有重复留白，屏上量一次就够。窗口 1px 描边 + 8px 内边距 + 14px 图标 ⇒
    文字起点落在 8–34px 之间；26px 那份重复留白会把它推到 50px。
    """
    panel, _service, _cfg = _panel(tmp_path)
    try:
        _showing(panel, 940, 680)
        search = panel.sidebar.session_search
        search.setText("截图")
        search.setCursorPosition(0)
        app.processEvents()
        inset = search.cursorRect().x()
        assert 8 <= inset <= 34, (
            f"搜索文字从 {inset}px 起：图标之外还有第二份左留白（图标 + 8px 内边距 ≈ 23px）")
        # 光标跟着文字走：删到空串时起点不许漂（同一份布局）
        search.clear()
        search.setCursorPosition(0)
        app.processEvents()
        assert abs(search.cursorRect().x() - inset) <= 1, "空/非空两种状态文字起点必须一致"
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_the_new_session_fill_and_the_selected_row_fill_are_different(tmp_path):
    """P2（ops5.5 复审尾巴）：新对话与选中会话原来**同一个底色**（都是 PRIMARY_SOFT）。

    一个是"做个新会话"的动作，一个是"正在看这一条"的状态；同色之下用户读不出差别
    （复审截图里两者像两行一样的东西）。判据取两处真实像素：按钮右侧内边距里的一格、
    选中行左端圆角内的一格——不能相同，且选中行仍用全应用同一档的选中浅底。
    """
    panel, service, _cfg = _panel(tmp_path)
    try:
        _showing(panel, 940, 680)
        rid = _send(panel, service, "第一条会话")
        service.finished.emit(rid, "好")
        _pump_deferred()
        panel.refresh_sessions()
        app.processEvents()
        assert panel.session_list.count() >= 1

        item = panel.session_list.item(0)
        panel.session_list.setCurrentItem(item)
        app.processEvents()
        assert item.isSelected(), "选中态是这条用例的前提"

        button = panel.sidebar.new_session_button
        button_image = button.grab().toImage()
        button_fill = "#%06X" % (
            button_image.pixel(button_image.width() - 6, button_image.height() // 2) & 0xFFFFFF)

        row = panel.session_list.visualItemRect(item)
        viewport_image = panel.session_list.viewport().grab().toImage()
        row_fill = "#%06X" % (
            viewport_image.pixel(row.left() + 6, row.center().y()) & 0xFFFFFF)

        delta = sum(
            abs(int(button_fill[index:index + 2], 16) - int(row_fill[index:index + 2], 16))
            for index in (1, 3, 5)
        )
        assert delta >= 12, f"新对话 {button_fill} 与选中会话 {row_fill} 几乎同色"
        assert _near(theme.PRIMARY_SOFT, row_fill, 12), (
            f"选中行不再用选中浅底：{row_fill}")
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()
