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
from tests.test_assistant_panel import _pump_deferred, _seed_sessions, _send, app  # noqa: E402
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
