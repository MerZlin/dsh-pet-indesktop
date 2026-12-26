# -*- coding: utf-8 -*-
"""UI 专项 C 批次（对话）：侧栏动作、步骤摘要与结果紧贴、顶栏内容限宽与键盘。"""

from __future__ import annotations

import os
import time

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QEvent, QPoint, QPointF, QRectF, Qt  # noqa: E402
from PySide6.QtGui import QInputMethodEvent, QMouseEvent  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from pet.assistant import cards as cards_mod  # noqa: E402
from pet.assistant import chrome as chrome_mod  # noqa: E402
from pet.assistant import context_ring as ring_mod  # noqa: E402
from pet.assistant import harness_session  # noqa: E402
from pet.assistant import session as asst_session  # noqa: E402
from pet.assistant import theme  # noqa: E402
from tests.test_assistant_panel import (  # noqa: E402
    _panel,
    _pump_deferred,
    _seed_sessions,
    _send,
    app,
)
import sys

pytestmark = pytest.mark.filterwarnings("ignore")


def _show(panel, width=940, height=680):
    panel.resize(width, height)
    panel.show()
    _pump_deferred()
    return panel


def _pump(ms=90):
    deadline = time.time() + ms / 1000.0
    while time.time() < deadline:
        app.processEvents()
        time.sleep(0.005)


def _wait_until(predicate, budget=3.0):
    deadline = time.time() + budget
    while time.time() < deadline:
        app.processEvents()
        if predicate():
            return True
        time.sleep(0.005)
    app.processEvents()
    return bool(predicate())


def _move_pointer(viewport, point):
    app.sendEvent(viewport, QMouseEvent(
        QEvent.Type.MouseMove, QPointF(point), QPointF(viewport.mapToGlobal(point)),
        Qt.MouseButton.NoButton, Qt.MouseButton.NoButton,
        Qt.KeyboardModifier.NoModifier))


def _rect_in(widget, root):
    return widget.rect().translated(widget.mapTo(root, QPoint()))


def _slot_colors(view, box):
    image = view.grab().toImage()
    x0 = max(0, int(box.left()) + 2)
    y0 = max(0, int(box.top()) + 2)
    x1 = min(image.width(), int(box.right()) - 1)
    y1 = min(image.height(), int(box.bottom()) - 1)
    return {image.pixelColor(x, y).name() for x in range(x0, x1) for y in range(y0, y1)}


# ------------------------------------------------------------------ 共用判据
def test_rail_actions_show_one_menu_by_default_and_share_the_predicate():
    rect = QRectF(0.0, 0.0, 180.0, 34.0)
    assert chrome_mod.rail_actions_shown() is False
    assert chrome_mod.rail_actions_shown(hovered=True) is True
    assert chrome_mod.rail_actions_shown(selected=True) is True
    assert chrome_mod.rail_actions_shown(focused=True) is True
    assert chrome_mod.rail_action_slots() == (chrome_mod.ACTION_MENU,)
    assert chrome_mod.rail_action_slots(hovered=True) == (
        chrome_mod.ACTION_MENU, chrome_mod.ACTION_DELETE)
    assert chrome_mod.rail_action_slots(selected=True) == (
        chrome_mod.ACTION_MENU, chrome_mod.ACTION_DELETE)
    assert chrome_mod.rail_action_slots(focused=True) == (
        chrome_mod.ACTION_MENU, chrome_mod.ACTION_DELETE)
    assert chrome_mod.rail_action_slots(busy=True) == (
        chrome_mod.ACTION_MENU, chrome_mod.ACTION_RUNNING)

    normal = chrome_mod.rail_visible_actions(rect)
    assert [kind for kind, _box in normal] == [chrome_mod.ACTION_MENU]
    hovered = chrome_mod.rail_visible_actions(rect, hovered=True)
    assert [kind for kind, _box in hovered] == [
        chrome_mod.ACTION_MENU, chrome_mod.ACTION_DELETE]
    busy = chrome_mod.rail_visible_actions(rect, busy=True)
    assert [kind for kind, _box in busy] == [
        chrome_mod.ACTION_MENU, chrome_mod.ACTION_RUNNING]

    # 绘制/命中的几何仍由同一份 rail_row_actions 给出，两个 24px 命中框不重叠。
    boxes = [box for _kind, box in chrome_mod.rail_row_actions(rect, busy=False)]
    assert all(box.width() >= 24 and box.height() >= 24 for box in boxes)
    assert not boxes[0].intersects(boxes[1])

    # 标题预算随可见槽数变化：常态只给更多键让位，比双键多出 26px。
    delegate = chrome_mod.RailItemDelegate()
    try:
        one = delegate.title_rect(rect, action_count=1)
        two = delegate.title_rect(rect, action_count=2)
        assert one.width() - two.width() == (
            chrome_mod.RAIL_ACTION_SIZE + chrome_mod.RAIL_ACTION_GAP)
    finally:
        delegate.deleteLater()


@pytest.mark.parametrize("selected", [False, True])
def test_sidebar_title_uses_space_up_to_visible_actions(selected):
    from PySide6.QtGui import QFontMetrics
    from PySide6.QtWidgets import QListWidget

    view = QListWidget()
    delegate = chrome_mod.RailItemDelegate(view)
    view.setItemDelegate(delegate)
    title = "下周活动准备清单"
    view.addItems([title, "其他"])
    view.setCurrentRow(0 if selected else 1)
    metrics = QFontMetrics(delegate.title_font(view.font()))
    actions = chrome_mod.rail_visible_actions(QRectF(0, 0, 0, 32), selected=selected)
    reserve = -min(box.left() for _, box in actions)
    width = metrics.horizontalAdvance(title) + theme.SPACE_8 + theme.SPACE_4 + int(reserve)
    view.resize(width + 2 * view.frameWidth(), 150)
    view.show()
    try:
        app.processEvents()
        assert delegate.row_title_text(view, 0) == title
        area = delegate.title_rect(view.visualItemRect(view.item(0)), action_count=len(actions))
        assert area.width() >= metrics.horizontalAdvance(title)
        assert area.right() <= view.viewport().width() - reserve
    finally:
        view.close()
        view.deleteLater()


def test_sidebar_paints_one_more_icon_and_reveals_delete_on_hover(tmp_path):
    panel, _service, cfg = _panel(tmp_path)
    try:
        ids = _seed_sessions(cfg, [("第一条", "第一条消息"), ("第二条", "第二条消息"),
                                   ("第三条", "第三条消息")])
        _show(panel, 940, 680)
        panel.refresh_sessions()
        panel.sessions_button.click()
        _pump_deferred()
        lst = panel.session_list
        panel._track_rail_hover(None)
        lst.setCurrentRow(panel._row_of_session(ids[0]))
        panel.session_search.setFocus()
        _pump_deferred()
        viewport = lst.viewport()
        rows = [_row for _row in range(lst.count())
                if not lst.item(_row).data(chrome_mod.GROUP_ROLE)]
        other = next(row for row in rows if row != lst.currentRow())
        other_id = str(lst.item(other).data(Qt.ItemDataRole.UserRole))
        item_rect = QRectF(lst.visualItemRect(lst.item(other)))
        menu_box = [box for kind, box in chrome_mod.rail_row_actions(item_rect)
                    if kind == chrome_mod.ACTION_MENU][0]
        delete_box = [box for kind, box in chrome_mod.rail_row_actions(item_rect)
                      if kind == chrome_mod.ACTION_DELETE][0]
        assert len(_slot_colors(viewport, menu_box)) > 1, "常态的更多键应该在屏上"
        assert len(_slot_colors(viewport, delete_box)) <= 1, "常态不该画删除键"
        assert panel.rail_hover_row() == -1

        # 常态点更多键：不靠悬停也命中该行，且不改选中行。
        before_current = lst.currentRow()
        opened: list[str] = []
        original = panel._open_session_menu
        panel._open_session_menu = lambda sid, _pos: opened.append(sid)
        try:
            QTest.mouseClick(viewport, Qt.MouseButton.LeftButton,
                             pos=menu_box.center().toPoint())
            _pump_deferred()
            assert opened == [other_id]
            assert lst.currentRow() == before_current
            assert panel.session_delete_confirm.isVisible() is False

            # 常态点删除键的位置：藏起来的删除不接命中，只按普通行点击处理。
            QTest.mouseClick(viewport, Qt.MouseButton.LeftButton,
                             pos=delete_box.center().toPoint())
            _pump_deferred()
            assert panel.session_delete_confirm.isVisible() is False
        finally:
            panel._open_session_menu = original

        # 悬停：删除出现，点击走页内二次确认，确认前一个字节都不删。
        _move_pointer(viewport, item_rect.center().toPoint())
        _pump_deferred()
        assert panel.rail_hover_row() == other
        assert len(_slot_colors(viewport, delete_box)) > 1
        QTest.mouseClick(viewport, Qt.MouseButton.LeftButton,
                         pos=delete_box.center().toPoint())
        _pump_deferred()
        assert panel.session_delete_confirm.isVisible() is True
        assert asst_session.has_session_file(cfg, other_id)
        panel.session_delete_confirm.cancel_button.click()
        _pump_deferred()
        assert asst_session.has_session_file(cfg, other_id)
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_running_row_replaces_delete_with_the_activity_marker(tmp_path):
    panel, service, cfg = _panel(tmp_path)
    try:
        _show(panel, 940, 680)
        panel.set_input_text("长任务")
        panel.send_message()
        rid = service.sent[-1][2]
        service.started.emit(rid)
        _pump_deferred()
        lst = panel.session_list
        row = panel._row_of_session(panel.current_session_id())
        item = lst.item(row)
        assert bool(item.data(chrome_mod.BUSY_ROLE)) is True
        item_rect = QRectF(lst.visualItemRect(item))
        kinds = [kind for kind, _box in chrome_mod.rail_visible_actions(
            item_rect, busy=True, selected=True)]
        assert kinds == [chrome_mod.ACTION_MENU, chrome_mod.ACTION_RUNNING]
        assert chrome_mod.ACTION_DELETE not in kinds
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


# ------------------------------------------------------------------ Shift+F10
@pytest.mark.skipif(sys.platform == "darwin", reason="macOS offscreen 菜单/弹窗焦点语义与 Windows 不同")
def test_shift_f10_opens_the_session_menu_esc_restores_focus_and_delete_confirms(tmp_path):
    panel, _service, cfg = _panel(tmp_path)
    try:
        ids = _seed_sessions(cfg, [("第一条", "第一条消息"), ("第二条", "第二条消息")])
        _show(panel, 940, 680)
        panel.refresh_sessions()
        panel.sessions_button.click()
        _pump_deferred()
        lst = panel.session_list
        lst.setCurrentRow(panel._row_of_session(ids[0]))
        lst.setFocus(Qt.FocusReason.TabFocusReason)
        _pump_deferred()
        assert lst.hasFocus()

        opened: list[str] = []
        menu_actions: list[str] = []

        def close_popup():
            popup = QApplication.activePopupWidget()
            if popup is not None:
                menu_actions.extend(action.text() for action in popup.actions())
                QTest.keyClick(popup, Qt.Key.Key_Escape)

        original = panel._open_session_menu

        def record_and_open(session_id, pos):
            opened.append(session_id)
            original(session_id, pos)

        panel._open_session_menu = record_and_open
        try:
            from PySide6.QtCore import QTimer
            QTimer.singleShot(80, close_popup)
            QTest.keyClick(lst, Qt.Key.Key_F10, Qt.KeyboardModifier.ShiftModifier)
            _pump(140)
            assert opened == [ids[0]]
            assert "删除会话" in menu_actions, menu_actions
            assert "重命名" in menu_actions
            assert lst.hasFocus(), "菜单关闭后焦点必须回到会话列表"
            assert QApplication.activePopupWidget() is None
        finally:
            panel._open_session_menu = original

        # 菜单里的删除仍先走页内确认，再真的删。
        menu = panel.build_session_menu(ids[0])
        try:
            delete_action = next(a for a in menu.actions() if a.text() == "删除会话")
            delete_action.trigger()
            _pump_deferred()
            assert panel.session_delete_confirm.isVisible() is True
            assert asst_session.has_session_file(cfg, ids[0])
            panel.session_delete_confirm.confirm_button.click()
            _pump_deferred()
            assert not asst_session.has_session_file(cfg, ids[0])
        finally:
            menu.deleteLater()
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_session_list_arrow_and_enter_keyboard_path_keeps_selection_identity(tmp_path):
    panel, _service, cfg = _panel(tmp_path)
    try:
        ids = _seed_sessions(cfg, [("第一条", "第一条消息"), ("第二条", "第二条消息")])
        _show(panel, 940, 680)
        panel.refresh_sessions()
        panel.sessions_button.click()
        _pump_deferred()
        lst = panel.session_list
        lst.setFocus(Qt.FocusReason.TabFocusReason)
        lst.setCurrentRow(panel._row_of_session(ids[0]))
        _pump_deferred()
        QTest.keyClick(lst, Qt.Key.Key_Down)
        _pump_deferred()
        assert panel.session_library.isVisibleTo(panel), "方向键浏览不应收起会话库"
        current_row = lst.currentRow()
        expected_id = str(lst.item(current_row).data(Qt.ItemDataRole.UserRole))
        assert expected_id != ids[0] or current_row != 0
        QTest.keyClick(lst, Qt.Key.Key_Return)
        _pump_deferred()
        assert panel.current_session_id() == expected_id
        assert panel.session_library.isHidden(), "Enter 激活会话后收起会话库"
        panel.sessions_button.click()
        _pump_deferred()
        # Tab 从搜索框进入列表，Shift+Tab 回到搜索框，焦点路径不回退到不可见控件。
        panel.session_search.setFocus(Qt.FocusReason.TabFocusReason)
        _pump_deferred()
        QTest.keyClick(panel.session_search, Qt.Key.Key_Tab)
        _pump_deferred()
        assert app.focusWidget() is lst
        QTest.keyClick(lst, Qt.Key.Key_Tab, Qt.KeyboardModifier.ShiftModifier)
        _pump_deferred()
        assert app.focusWidget() is panel.session_search
        lst.setFocus(Qt.FocusReason.TabFocusReason)
        _pump_deferred()
        # 选中/焦点行露出删除，说明键盘焦点和悬停/选中共用同一条判据。
        item_rect = QRectF(lst.visualItemRect(lst.item(current_row)))
        kinds = [kind for kind, _box in chrome_mod.rail_visible_actions(
            item_rect, selected=lst.hasFocus() and current_row == lst.currentRow(),
            focused=lst.hasFocus() and current_row == lst.currentRow())]
        assert kinds == [chrome_mod.ACTION_MENU, chrome_mod.ACTION_DELETE]
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


# ------------------------------------------------------------------ 步骤与结果
def test_step_summary_names_action_object_count_with_adjacent_arrow_and_whole_row_hit(
        tmp_path):
    panel, service, _cfg = _panel(tmp_path)
    try:
        _show(panel, 940, 680)
        rid = _send(panel, service, "读一下项目笔记")
        bubble = panel._bubbles[-1]
        bubble.upsert_tool(dict(turn_id="t1", operation_id="op1", tool_name="fs.read",
                                state="committed", outcome="succeeded",
                                text="读取 项目笔记.md", summary="正文内容"))
        service.finished.emit(rid, "读完了。")
        assert _wait_until(lambda: not panel._busy)
        _pump_deferred()
        steps = bubble.steps
        toggle = steps.toggle
        assert toggle.isVisible() and toggle.height() == theme.ACTION_ROW_HEIGHT
        text = toggle.text()
        assert "读取" in text and "项目笔记.md" in text and "1 步" in text, text
        advance = toggle.fontMetrics().horizontalAdvance(text)
        assert 0 <= steps.toggle_arrow.x() - advance <= 12
        assert toggle.width() == bubble.body.width() - 2 * cards_mod.STEP_SUMMARY_PAD_X
        assert toggle.accessibleDescription().startswith("读取 项目笔记.md")
        # 整行可点：点最右缘也展开摘要，摘要按钮位置不动。
        anchor = toggle.mapTo(bubble, QPoint())
        QTest.mouseClick(toggle, Qt.MouseButton.LeftButton,
                         pos=QPoint(toggle.width() - 2, toggle.height() // 2))
        assert _wait_until(lambda: steps._rows_host.isVisible() and steps.height() > 40)
        assert toggle.mapTo(bubble, QPoint()) == anchor
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_short_reply_keeps_the_work_summary_tight_after_the_result():
    bubble = cards_mod.AssistantBubble(cards_mod.ROLE_ASSISTANT, "")
    try:
        bubble.setStyleSheet(theme.stylesheet(None))
        bubble.upsert_tool(dict(turn_id="t", operation_id="op", tool_name="fs.read",
                                state="committed", outcome="succeeded",
                                text="读取 项目笔记.md", summary="完成"))
        bubble.finish("读完了。")
        bubble.resize(720, 260)
        bubble.show()
        _pump()
        steps_rect = _rect_in(bubble.steps, bubble)
        body_rect = _rect_in(bubble.body, bubble)
        gap = steps_rect.top() - body_rect.bottom() - 1
        assert 0 <= gap <= cards_mod.BUBBLE_TIGHT_SPACING, (gap, steps_rect, body_rect)
        assert bubble._layout.spacing() == cards_mod.BUBBLE_TIGHT_SPACING
        header_rect = _rect_in(bubble.turn_header, bubble)
        assert header_rect.bottom() <= body_rect.top()
        assert bubble.avatar.isVisibleTo(bubble.turn_header)
        assert body_rect.bottom() <= bubble.height()
        assert bubble.surface.height() >= steps_rect.bottom()
    finally:
        bubble.hide()
        bubble.deleteLater()


# ------------------------------------------------------------------ 顶栏
def test_header_model_pill_fits_content_and_controls_stay_stable(tmp_path):
    panel, service, cfg = _panel(tmp_path)
    try:
        cfg.set(harness_session.ENGINE_ENV, "off")
        settings = cfg.chat_settings()
        settings.active_config.model = "gpt-4o"
        cfg.set_chat_settings(settings)
        _show(panel, 940, 680)
        rid = _send(panel, service, "整理本周工作区笔记")
        service.finished.emit(rid, "好")
        assert _wait_until(lambda: not panel._busy)
        panel.session.custom_title = "整理本周工作区笔记与交接清单"
        panel._sync_header_title()
        panel.refresh_status()
        _pump_deferred()
        model = panel.status_label
        assert model.text() == "gpt-4o"
        assert model.width() < 200, "短模型不该撑满 200px"
        assert model.width() >= model.fontMetrics().horizontalAdvance("gpt-4o")
        short_title = panel.title_label.width()
        assert panel.title_label.text() and panel.title_label.accessibleName() == "整理本周工作区笔记与交接清单"
        # 标题与工作区作为顶栏左侧的上下文锚点，顺序稳定且都在窗内。
        title_left = panel.title_label.mapTo(panel, QPoint()).x()
        workspace_left = panel.workspace_button.mapTo(panel, QPoint()).x()
        assert 0 < title_left < workspace_left < panel.width()

        long_model = "deepseek-production-" * 6 + "v4-pro"
        settings = cfg.chat_settings()
        settings.active_config.model = long_model
        cfg.set_chat_settings(settings)
        panel.refresh_status()
        _pump_deferred()
        assert model.width() <= 200
        assert model.text().endswith("v4-pro") and "…" in model.text()
        assert long_model in model.accessibleName()
        assert panel.title_label.width() == short_title

        # 权限徽标、上下文环与窗控稳定：不重叠、不出窗、权限可读全名。
        ring = panel.context_ring
        ring.set_composition(ring_mod.ContextComposition(
            window=128000, system=1000, tools=0, history=0, tail=0, measured=1000))
        _pump_deferred()
        assert ring.isVisible()
        badge = panel.exec_trust_badge
        assert badge.width() >= badge.sizeHint().width()
        assert badge.focusPolicy() & Qt.FocusPolicy.StrongFocus
        assert ring.parentWidget() is model.parentWidget() is panel.composer
        assert ring.geometry().right() < model.x()
        controls = [panel.title_label, panel.workspace_button, badge]
        boxes = sorted((_rect_in(widget, panel) for widget in controls),
                       key=lambda rect: rect.left())
        for left, right in zip(boxes, boxes[1:]):
            assert left.right() < right.left(), ("顶栏控件重叠", left, right)
        assert badge.mapTo(panel, badge.rect().topRight()).x() < panel.minimize_button.mapTo(
            panel, QPoint()).x()
        assert panel.minimize_button.mapTo(panel, QPoint()).x() > 0
        for size in ((860, 580), (940, 680), (1440, 900)):
            panel.resize(*size)
            panel.refresh_status()
            _pump_deferred()
            assert panel.status_label.width() <= 200
            assert panel.exec_trust_badge.mapTo(panel, panel.exec_trust_badge.rect().topRight()).x() \
                < panel.minimize_button.mapTo(panel, QPoint()).x()
            assert panel.title_label.width() >= panel.title_label.fontMetrics().horizontalAdvance(
                "会话…")
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


# ------------------------------------------------------------------ 输入与焦点
def test_chinese_ime_preedit_enter_does_not_send_and_committed_enter_sends(tmp_path):
    panel, service, _cfg = _panel(tmp_path)
    try:
        _show(panel, 940, 680)
        panel.input.setFocus(Qt.FocusReason.TabFocusReason)
        _pump_deferred()
        sent_before = len(service.sent)
        preedit = QInputMethodEvent("zhengli", [])
        app.sendEvent(panel.input, preedit)
        QTest.keyClick(panel.input, Qt.Key.Key_Return)
        _pump_deferred()
        assert len(service.sent) == sent_before, "组合态 Enter 不能发送"
        panel.set_input_text("")
        commit = QInputMethodEvent("", [])
        commit.setCommitString("整理本周验收记录", 0, 0)
        app.sendEvent(panel.input, commit)
        _pump_deferred()
        assert panel.input_text() == "整理本周验收记录"
        sent_before = len(service.sent)
        QTest.keyClick(panel.input, Qt.Key.Key_Return)
        _pump_deferred()
        assert len(service.sent) == sent_before + 1
        sent_message = service.sent[-1][0][-1]
        content = (sent_message.get("content") if isinstance(sent_message, dict)
                   else getattr(sent_message, "content", ""))
        assert "整理本周验收记录" in str(content)
        rid = service.sent[-1][2]
        service.finished.emit(rid, "好")
        assert _wait_until(lambda: not panel._busy)
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()
