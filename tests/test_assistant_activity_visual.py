# -*- coding: utf-8 -*-
"""ActivityDock visual structure: flat running ledger, real counts and bounded evidence.

标题在上、列表在标题下；每行只有统一状态图形 + 正文；真实数量/运行数不写成长句；
命令在屏上只出现一次。正文消息流与活动账簿都不套企业后台卡片。

这份文件钉的是**能机器判**的那几条，不评价好看不好看：

1. 活动账簿用分隔线；composer 与决策面保留各自圆角；展开明细使用次级软底；
2. 卡与 composer 同轴同宽、卡在输入框上方；
3. 标题在上、计数真实；行内**没有**文字状态列（`✓ 完成 ·` 那种）；
4. 子任务标题不枚举名字、行内不重复「子任务(...)」、动作只有一个词「停止」；
5. 后台服务的命令在屏上只出现一次；
6. 展开的明细是**次级软底**表面（`ActivitySection`），日志仍有界；
7. 屏上不出现任何自绘替代掉的字符（`▸▾✓✕●○⌄⌃`）——它们在 offscreen 字体里是豆腐块；
8. 860×580 窄窗不裁切、不撑破窗口。
"""

from __future__ import annotations

import os
import re
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402

pytest.importorskip("PySide6")

from PySide6.QtCore import QPoint  # noqa: E402
from PySide6.QtWidgets import (  # noqa: E402
    QApplication,
    QFrame,
    QGraphicsDropShadowEffect,
    QLabel,
    QPlainTextEdit,
    QWidget,
)

from pet.assistant import theme  # noqa: E402
from pet.assistant.activity_dock import (  # noqa: E402
    ActivityHeader,
    ActivitySection,
    StatusGlyph,
)
from pet.harness_client import SessionIdentity  # noqa: E402
from tests.test_assistant_background_view import _FakeClient, _service_wire  # noqa: E402
from tests.test_assistant_panel import (  # noqa: E402
    _FakeService,
    _panel,
    _pump_until,
)
from pet.assistant.panel import AssistantPanel  # noqa: E402
from pet.config import Config  # noqa: E402

app = QApplication.instance() or QApplication([])

#: 自绘图形取代掉的那些字符：屏上出现任何一个，就说明"用字符画图标"又回来了。
PAINTED_AWAY = "▸▾✓✕●○◐⌃⌄→"
THREE = (
    {"text": "读一遍项目笔记里的三条待办", "status": "done"},
    {"text": "补齐验收清单", "status": "in_progress"},
    {"text": "约一次复盘", "status": "pending"},
)


# ------------------------------------------------------------------ 夹具
def _shell(tmp_path, width=1440, height=900):
    panel, service, config = _panel(tmp_path)
    panel.resize(width, height)
    panel.show()
    app.processEvents()
    return panel, service, config


def _identity():
    return SessionIdentity(profile_id="profile:p", backend_id="backend:b",
                           session_id="session:s", branch_id="branch:main")


def _lane(panel, client=None):
    from pet.assistant import harness_lane as lane_mod

    lane = lane_mod.HarnessLane(panel)
    identity = _identity()
    lane.assistant = (lambda: None) if client is None else (
        lambda: SimpleNamespace(client=lambda: client, identity=lambda _s: identity))
    return lane


def _subtask_rows(lane, panel, count=2):
    """用真实 lane 的 `_sync_task_tree` 把 child 挂进坞（与产品同一条路径）。"""
    turn_id = "turn:visual"
    lane.turn = SimpleNamespace(identity=_identity(), turn_id=turn_id)
    tools = [
        dict(tool_name="task.spawn", outcome="succeeded", turn_id=turn_id,
             operation_id=f"op-spawn-{index}",
             target=("整理三条待办", "检查待办截止时间")[(index - 1) % 2],
             summary=f"child task:7-000{index} is spawned (3 request(s) reserved, "
                     "600000 ms wall clock, 300000 ms tool time)")
        for index in range(1, count + 1)
    ]
    lane._sync_task_tree(SimpleNamespace(tools=tools, turn_id=turn_id))
    lane.turn = None
    return lane._task_tree


def _background_rows(panel):
    lane = _lane(panel, _FakeClient(services=[_service_wire()]))
    lane.refresh_background_services()
    assert _pump_until(lambda: lane._background_panel is not None, 5), "没有后台服务一栏"
    return lane, lane._background_panel


def _visible_text(root):
    """(控件, 文字) 列表：只取**可见**的 QLabel / QPlainTextEdit，空串一并滤掉。"""
    found = []
    for widget in root.findChildren(QWidget):
        if not widget.isVisible():
            continue
        if isinstance(widget, QLabel):
            text = widget.text()
        elif isinstance(widget, QPlainTextEdit):
            text = widget.toPlainText()
        else:
            continue
        if text:
            found.append((widget, text))
    return found


def _sheet_blocks():
    """渲染后的样式表 → {选择器: {属性: 值}}（与 `test_assistant_visual_tokens` 同一口径）。"""
    from tests.test_assistant_visual_tokens import _blocks, _rendered_sheet

    table: dict[str, dict[str, str]] = {}
    for selector, decls in _blocks(_rendered_sheet()):
        table.setdefault(selector, {}).update(decls)
    return table


# ------------------------------------------------------- 1. 表面与圆角令牌
def test_activity_is_a_flat_ledger_while_composer_and_decisions_keep_their_shapes():
    assert theme.RADIUS_ACTIVITY == 14
    assert theme.RADIUS_COMPOSER == 18
    assert theme.RADIUS_SECTION == 8
    for name in ("RADIUS_ACTIVITY", "RADIUS_COMPOSER", "RADIUS_SECTION"):
        assert theme.TOKENS[name] == str(getattr(theme, name)), f"{name} 没进 TOKENS"
    blocks = _sheet_blocks()
    dock = blocks["QFrame#assistant-activity-dock"]
    assert dock["border-radius"] == "0px", dock
    assert dock["background"] == "transparent", dock
    assert dock["border-top"] == f"1px solid {theme.LINE_STRONG}", dock
    assert dock["border-bottom"] == f"1px solid {theme.LINE_STRONG}", dock
    composer = blocks["QFrame#assistant-composer"]
    assert composer["border-radius"] == "18px", composer
    approval = blocks["QFrame#assistant-approval-card"]
    assert approval["border-radius"] == "14px", approval
    section = blocks["QFrame#assistant-activity-section"]
    assert section["border-radius"] == "8px" and section["background"].upper() == theme.SINK.upper()


def test_the_cards_carry_no_shadow_and_no_effect(tmp_path):
    """没有阴影、没有动画：活动坞整棵子树里一个 `QGraphicsEffect` 都不许有。"""
    panel, _service, _config = _shell(tmp_path)
    try:
        panel.todo_view.apply(THREE)
        _subtask_rows(_lane(panel), panel)
        _background_rows(panel)
        app.processEvents()
        offenders = [widget.objectName() or type(widget).__name__
                     for widget in [panel.activity_dock, *panel.activity_dock.findChildren(QWidget)]
                     if widget.graphicsEffect() is not None]
        assert not offenders, offenders
        assert isinstance(panel.activity_dock.findChild(StatusGlyph), StatusGlyph), (
            "卡里必须有自绘状态图形")
        assert isinstance(panel.activity_dock.findChild(ActivityHeader), ActivityHeader)
    finally:
        panel.close()
        panel.deleteLater()


# ------------------------------------------------------- 2. 同轴、在输入框上方
@pytest.mark.parametrize(("width", "height"), [(1440, 900), (860, 580)])
def test_the_card_and_the_composer_share_one_axis(tmp_path, width, height):
    panel, _service, _config = _shell(tmp_path, width, height)
    try:
        panel.todo_view.apply(THREE)
        panel.todo_view.set_expanded(True)
        app.processEvents()
        dock = panel.activity_dock
        composer = panel.composer
        dock_rect = dock.rect().translated(dock.mapTo(panel, QPoint()))
        composer_rect = composer.rect().translated(composer.mapTo(panel, QPoint()))
        assert dock_rect.left() == composer_rect.left(), (dock_rect.getRect(), composer_rect.getRect())
        assert dock_rect.right() == composer_rect.right(), (dock_rect.getRect(), composer_rect.getRect())
        assert dock_rect.bottom() < composer_rect.top(), (dock_rect.getRect(), composer_rect.getRect())
        margins = panel.activity_dock.layout().contentsMargins()
        assert (margins.left(), margins.right()) == (theme.ACTIVITY_PAD_X, theme.ACTIVITY_PAD_X)
        assert (margins.top(), margins.bottom()) == (theme.ACTIVITY_PAD_Y, theme.ACTIVITY_PAD_Y)
    finally:
        panel.close()
        panel.deleteLater()


def test_the_narrow_window_holds_every_card_without_clipping(tmp_path):
    """860×580：三块卡同时出现也不许被裁、不许把窗口撑破。"""
    panel, _service, _config = _shell(tmp_path, 860, 580)
    try:
        panel.todo_view.apply(THREE)
        panel.todo_view.set_expanded(True)
        _subtask_rows(_lane(panel), panel)
        _background_rows(panel)
        app.processEvents()
        dock = panel.activity_dock
        composer = panel.composer
        assert panel.height() == 580, "卡片把窗口撑高了"
        assert dock.isVisibleTo(panel)
        dock_top = dock.mapTo(panel, QPoint()).y()
        composer_top = composer.mapTo(panel, QPoint()).y()
        assert dock_top >= 0 and dock_top + dock.height() <= composer_top, (
            dock_top, dock.height(), composer_top)
        assert panel.todo_view._scroll.horizontalScrollBar().maximum() == 0, (
            "待办清单出现了横向滚动条")
        for card in (panel.todo_view, dock.findChild(QFrame, "assistant-subtask-panel"),
                     dock.findChild(QFrame, "assistant-background-services")):
            assert card is not None
            top = card.mapTo(panel, QPoint()).y()
            assert 0 <= top and top + card.height() <= panel.height(), (card.objectName(), top)
    finally:
        panel.close()
        panel.deleteLater()


def test_the_expanded_subtask_list_never_covers_its_bulk_action(tmp_path):
    panel, _service, _config = _shell(tmp_path, 860, 580)
    try:
        block = _subtask_rows(_lane(panel), panel, count=4)
        block._show_child_rows()
        block.row_widgets()[0].expand_button.click()
        app.processEvents()
        block._sync_stop_all()
        app.processEvents()
        assert block._bulk.isVisibleTo(panel)
        list_bottom = block._list_scroll.geometry().bottom()
        bulk_top = block._bulk.geometry().top()
        details = (
            block._list_scroll.geometry(), block._bulk.geometry(),
            panel.activity_dock.slot_height_budget("subtasks"), panel._activity_dock_budget(),
            block.header.sizeHint().height(), block.header.geometry(),
            block.layout().spacing(), block._bulk.sizeHint().height(),
            block._bulk.layout().minimumSize().height(), block.geometry())
        assert list_bottom < bulk_top, details
        assert block._bulk.geometry().bottom() <= block.rect().bottom(), (
            block._bulk.geometry(), block.rect())
    finally:
        panel.close()
        panel.deleteLater()


# ------------------------------------------------------- 3. 待办卡：标题在上、计数真实
def test_the_todo_card_puts_its_title_on_top_with_the_real_count(tmp_path):
    panel, _service, _config = _shell(tmp_path)
    try:
        view = panel.todo_view
        view.apply(THREE)
        view.set_expanded(True)
        app.processEvents()
        assert view.header_title() == "当前进度"
        assert view.progress_text() == "完成 1/3", view.progress_text()
        assert view.counts() == (1, 3)
        header_top = view.header.mapTo(view, QPoint()).y()
        first_row_top = view._rows[0][0].mapTo(view, QPoint()).y()
        assert header_top < first_row_top, (header_top, first_row_top)
        assert view.header.glyph_state() == "running", (
            "有进行中的项时，标题图形要说'在动'")
        # 进行中那一项与全部计数落在 tooltip / 可访问描述里，不上标题行
        assert "进行中「补齐验收清单」" in view.header.toolTip(), view.header.toolTip()
        assert "进行中" not in view.progress_text()
        assert len(view.progress_text()) <= 8, view.progress_text()

        # 全部完成时计数跟着走（不是静态文案）
        view.apply([{"text": "a", "status": "done"}, {"text": "b", "status": "done"}])
        assert view.progress_text() == "完成 2/2"
        assert view.header_state() == "done"
    finally:
        panel.close()
        panel.deleteLater()


def test_the_todo_rows_carry_a_painted_glyph_instead_of_a_text_status(tmp_path):
    panel, _service, _config = _shell(tmp_path)
    try:
        view = panel.todo_view
        view.apply(THREE)
        view.set_expanded(True)
        app.processEvents()
        assert view.row_texts() == [item["text"] for item in THREE], view.row_texts()
        # 读**画上去的字**：账本模型对了不代表行里没多写一层状态词
        assert view.rendered_row_texts() == [item["text"] for item in THREE], (
            view.rendered_row_texts())
        for text in view.row_texts():
            # 行文字就是账本原文：不许在它前面再挂一个 `✓ 完成 ·` 之类的文字状态列
            assert not re.match(r"^[✓✕●○·→]\s", text), text
            assert not re.match(r"^(完成|进行中|待办)\s*·", text), text
        assert view.row_states() == ["done", "in_progress", "pending"]
        assert view.glyph_states() == ["done", "running", "pending"], view.glyph_states()
        visible = " ".join(text for _widget, text in _visible_text(view))
        assert not [char for char in PAINTED_AWAY if char in visible], visible
    finally:
        panel.close()
        panel.deleteLater()


# ------------------------------------------------------- 4. 子任务卡
def test_the_subtask_card_names_itself_once_and_offers_one_stop(tmp_path):
    panel, _service, _config = _shell(tmp_path)
    try:
        block = _subtask_rows(_lane(panel), panel)
        app.processEvents()
        assert block.header_title() == "子任务"
        assert block.header_meta() == "2 个，2 个在跑", block.header_meta()
        for row in block.row_widgets():
            name = row.display_name()
            assert name not in block.title_text(), "标题不许枚举任务名"
            assert row.text_label.text() == name, row.text_label.text()
            assert "子任务(" not in row.text_label.text()
        live = block.row_widgets()[0]
        assert live.cancel_button.text() == "停止", live.cancel_button.text()
        assert "只停这一个" in live.cancel_button.toolTip()
        assert live.glyph_state() in ("running", "pending", "done")
    finally:
        panel.close()
        panel.deleteLater()


def test_the_subtask_detail_is_a_second_level_soft_surface(tmp_path):
    panel, _service, _config = _shell(tmp_path)
    try:
        block = _subtask_rows(_lane(panel), panel)
        block._show_child_rows()
        app.processEvents()
        row = block.row_widgets()[0]
        row.toggle()
        app.processEvents()
        assert isinstance(row._detail, ActivitySection), type(row._detail)
        assert row._detail.objectName() == "assistant-activity-section"
        assert row._detail.isVisibleTo(row)
        assert row.tool_log.height() <= 200 if row.tool_log.isVisible() else True
        assert block._list_scroll.verticalScrollBar().maximum() == 0
        assert block._list_scroll.height() == block._list.sizeHint().height()
        assert row.height() >= row.minimumSizeHint().height(), "子任务详情不能被压成半行"
        assert block.header.caret_direction() == "down"
        block._toggle_rows()
        assert block.header.caret_direction() == "right"
    finally:
        panel.close()
        panel.deleteLater()


# ------------------------------------------------------- 5. 后台服务卡
def test_the_background_card_shows_the_command_exactly_once(tmp_path):
    panel, _service, _config = _shell(tmp_path)
    try:
        _lane_obj, card = _background_rows(panel)
        card.header.click()
        card.header.click()                      # 收回展开态，行仍然在
        app.processEvents()
        assert card.header_title() == "后台服务"
        assert card.header_meta() == "1 个 · 1 个在跑", card.header_meta()
        row, = card.row_widgets()
        assert row.text_label.text() == "python -m http.server", row.text_label.text()
        visible = [text for _widget, text in _visible_text(card)]
        hits = [text for text in visible if "http.server" in text]
        assert len(hits) == 1, hits
        assert row.state_text() == "进行中", row.state_text()
        assert row.glyph_state() == "running"
        # 状态与停止靠右：命令左边、状态词与按钮在右半边
        command_right = row.text_label.mapTo(row, QPoint()).x() + row.text_label.width()
        state_left = row.state_label.mapTo(row, QPoint()).x()
        stop_left = row.stop_button.mapTo(row, QPoint()).x()
        assert command_right <= state_left <= stop_left, (command_right, state_left, stop_left)
        # 展开的明细同样是次级软底
        row.toggle()
        assert isinstance(row._detail, ActivitySection) and row._detail.isVisibleTo(row)
    finally:
        panel.close()
        panel.deleteLater()


# ------------------------------------------------------- 6. 屏上没有字符图标
def test_no_glyph_character_survives_on_the_activity_card(tmp_path):
    panel, _service, _config = _shell(tmp_path)
    try:
        panel.todo_view.apply(THREE)
        panel.todo_view.set_expanded(True)
        _subtask_rows(_lane(panel), panel)
        _background_rows(panel)
        app.processEvents()
        texts = [text for _widget, text in _visible_text(panel.activity_dock) if text]
        offenders = [(text, char) for text in texts for char in PAINTED_AWAY if char in text]
        assert not offenders, offenders
    finally:
        panel.close()
        panel.deleteLater()
