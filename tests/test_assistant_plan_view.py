# -*- coding: utf-8 -*-
"""P6：TODO 面板——账本数据齐全，现在**看得见了**。

`pet/assistant/plan.py` 的任务账本（`todo_write`）从 K3 起就很硬（12 条上限、状态白名单、
凭据/路径拒绝、原子写、fail-soft），但界面上只有一行活动播报——那行字随这一轮的步骤行
走掉，用户永远看不到清单本身。本文件钉的是"看得见"这条链上的五条红线：

1. **账本 3 条 → 三行可读文案 + 状态**：一条待办 / 一条进行中 / 一条完成，逐行文案是
   「状态形状 + 状态名 · 正文」，摘要行的计数与当前项措辞与活动播报同一份口径
   （`plan.detail_line`）；
2. **`todo_write` 之后清单跟着变**：走**真实工具**写入 + **真实播报通道**
   （`service.activity` → `panel._on_activity`），不新造事件总线；
3. **空账本安静空态**：没有占位文案、整个控件收起（一个像素都不占）；
4. **坏账本不抛**：磁盘被手改成半截 JSON / 畸形条目时清单安静收起，面板照常；
5. **展开/收起不影响既有播报行与 A6 问题行**：清单是自己的一块，展开只改它自己的高度。

另外两条：条目数超过上限时如实说"还有 N 项未显示"（不静默吃掉），以及清单的接线点是
底栏布局里的一格（不是浮层、不是第二套播报）。
"""

from __future__ import annotations

import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QPoint  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from pet.assistant import plan as plan_mod  # noqa: E402
from pet.assistant import plan_view  # noqa: E402
from tests.test_assistant_panel import (  # noqa: E402
    _panel,
    _pump_deferred,
    _send,
)

app = QApplication.instance() or QApplication([])

#: 三条账本：待办 / 进行中 / 完成 各一条（对标文档 §P0-2 的验收样本）。
THREE = (
    {"text": "把三份截图按日期归档", "status": plan_mod.STATUS_PENDING},
    {"text": "整理这周的会议纪要", "status": plan_mod.STATUS_IN_PROGRESS},
    {"text": "读一遍现有实现", "status": plan_mod.STATUS_DONE},
)

#: 行文字就是账本原文（2026-11-21 重做：状态由自绘图形表达，屏上不再有文字状态列）。
TEXT_PENDING = "把三份截图按日期归档"
TEXT_ACTIVE = "整理这周的会议纪要"
TEXT_DONE = "读一遍现有实现"


# ------------------------------------------------------------------ 夹具
def _make(tmp_path):
    panel, service, cfg = _panel(tmp_path)
    return panel, service, cfg


def _close(panel) -> None:
    panel.close()
    panel.deleteLater()
    _pump_deferred()


def _write(cfg, session_id, items) -> None:
    """直接用账本写入口落盘（= `todo_write` handler 里那一行同一个函数）。"""
    plan_mod.write_items(cfg, session_id, list(items))


def _activity(panel, service, rid, text="🛠 更新任务账本 共 3 项") -> None:
    """走**既有**播报通道投一行（真实链路是 provider → service.activity）。"""
    service.activity.emit(rid, "status", text)
    app.processEvents()
    _pump_deferred()


# ------------------------------------------------------------------ 红线 1
def test_the_panel_lists_three_ledger_items_with_their_status(tmp_path):
    """账本 3 条 → 三条可读文案 + 状态；摘要行与活动播报同一份口径。"""
    panel, _service, cfg = _make(tmp_path)
    try:
        # 待办是运行事实：它挂在**输入栏上方的活动坞**里，不在消息流、不是浮层，
        # 也不是第二套播报。坞本身必须在底栏布局里，且排在那条状态行之上（更靠近正文）。
        panel.show()
        app.processEvents()
        dock = panel.activity_dock
        assert panel._bottom_layout.indexOf(dock) >= 0, (
            "活动坞必须真的挂在底栏布局里（不是浮层、不是第二套播报）")
        assert dock.parentWidget().objectName() == "assistant-bottom", "坞的宿主就是输入栏那一格"
        assert dock.layout().indexOf(panel.todo_view) >= 0, "清单挂在坞的 todo 槽上"
        assert not panel.conversation_body.isAncestorOf(panel.todo_view), "清单不进消息流"
        assert (dock.mapTo(panel, dock.rect().topLeft()).y()
                < panel.composer.mapTo(panel, panel.composer.rect().topLeft()).y()), (
            "坞必须在输入框上方")
        assert panel.todo_view.isHidden(), "还没有账本时它是收起的"
        assert dock.isHidden(), "没有运行事实时坞整个收起，一个像素都不占"

        session_id = panel.current_session_id()
        _write(cfg, session_id, THREE)
        panel.refresh_status()

        view = panel.todo_view
        assert not view.isHidden(), "账本已经有了，清单必须出现在坞里"
        assert dock.isVisibleTo(panel), "清单出现了，坞也要跟着出现"
        assert view.has_ledger()
        # 标题在上：`当前进度` + 真实完成数/总数（不是一长串计数堆在标题里）
        assert view.header_title() == plan_view.HEADER_TITLE == "当前进度"
        assert view.progress_text() == "完成 1/3", view.progress_text()
        assert view.counts() == (1, 3)
        # 结构上标题就在最上面（布局序 + 真实几何各判一次）
        assert view.layout().indexOf(view.header) == 0
        assert view.layout().indexOf(view.body) == 1
        # 长描述（进行中项 + 全部计数）在 tooltip / 可访问描述里，不上标题行
        assert view.summary().startswith(plan_view.HEADER_TITLE), view.summary()
        for fragment in ("共 3 项", "进行中「整理这周的会议纪要」", "待办 1", "完成 1"):
            assert fragment in view.summary(), (fragment, view.summary())
        assert "进行中" not in view.progress_text() and len(view.progress_text()) <= 8

        # 默认收起：只有标题行，正文一个像素都不占
        assert view.is_expanded() is False
        assert view.is_body_visible() is False
        assert view.header.caret_direction() == "right"

        assert view.set_expanded(True) is True
        app.processEvents()
        assert view.is_body_visible() is True
        assert view.header.caret_direction() == "down"
        assert view.header.mapTo(view, QPoint()).y() < view._rows[0][0].mapTo(view, QPoint()).y()
        assert view.row_texts() == [TEXT_PENDING, TEXT_ACTIVE, TEXT_DONE]
        assert view.row_count() == 3
        # 行内是自绘图形（与账本状态一一对应），不是文字状态列
        assert view.row_states() == [plan_mod.STATUS_PENDING, plan_mod.STATUS_IN_PROGRESS,
                                     plan_mod.STATUS_DONE]
        assert view.glyph_states() == ["pending", "running", "done"]
    finally:
        _close(panel)


# ------------------------------------------------------------------ 红线 2
def test_a_real_todo_write_makes_the_view_follow_the_ledger(tmp_path):
    """`todo_write` 写完整份清单之后，清单跟着变——事件走既有播报通道。"""
    panel, service, cfg = _make(tmp_path)
    try:
        rid = _send(panel, service, "把这周的截图整理一下")
        session_id = panel.current_session_id()
        tool = plan_mod.make_todo_tool(cfg, session_id)
        assert tool is not None, "这条会话没有账本工具：先看 session 是不是助手命名空间"

        first = tool.handler({"items": list(THREE)})
        assert first.ok, first.text
        _activity(panel, service, rid)
        assert panel.todo_view.row_texts() == [TEXT_PENDING, TEXT_ACTIVE, TEXT_DONE]
        assert panel.todo_view.progress_text() == "完成 1/3"

        # 第二次 `todo_write` 交的是**整份**清单（替换语义）：做完一项、删掉一项
        second = (
            {"text": "把三份截图按日期归档", "status": plan_mod.STATUS_DONE},
            {"text": "整理这周的会议纪要", "status": plan_mod.STATUS_IN_PROGRESS},
        )
        again = tool.handler({"items": list(second)})
        assert again.ok, again.text
        _activity(panel, service, rid, "🛠 更新任务账本 共 2 项")

        assert panel.todo_view.row_texts() == [TEXT_PENDING, TEXT_ACTIVE]
        assert panel.todo_view.progress_text() == "完成 1/2"
        assert "共 2 项" in panel.todo_view.summary()
        # 展开态在两次更新之间保持（用户正在看清单，不该被一次刷新收走）
        panel.todo_view.set_expanded(True)
        third = ({"text": "整理这周的会议纪要", "status": plan_mod.STATUS_DONE},)
        assert tool.handler({"items": list(third)}).ok
        _activity(panel, service, rid, "🛠 更新任务账本 共 1 项")
        assert panel.todo_view.is_expanded() is True
        assert panel.todo_view.row_texts() == [TEXT_ACTIVE]
        assert panel.todo_view.progress_text() == "完成 1/1"
    finally:
        _close(panel)


# ------------------------------------------------------------------ 红线 3
def test_an_empty_ledger_stays_quiet(tmp_path):
    """空账本：没有占位文案、没有控件占位；清空之后回到收起态。"""
    panel, service, cfg = _make(tmp_path)
    try:
        view = panel.todo_view
        assert view.isHidden(), "从来没有账本时它是收起的"
        assert view.summary() == ""
        assert view.row_texts() == []
        assert view.progress_text() == "" and view.header_title() == plan_view.HEADER_TITLE

        rid = _send(panel, service, "做件事")
        _write(cfg, panel.current_session_id(), THREE)
        _activity(panel, service, rid)
        assert not view.isHidden()
        view.set_expanded(True)
        assert view.is_body_visible() is True

        # `todo_write` 传空列表 = 清空账本 → 清单安静收起，展开态一起复位
        _write(cfg, panel.current_session_id(), [])
        _activity(panel, service, rid, "🛠 更新任务账本 已清空")
        assert view.isHidden()
        assert view.summary() == ""
        assert view.row_texts() == []
        assert view.is_expanded() is False
        assert view.is_body_visible() is False
        # 没有"暂无待办"这类占位文案：空态就是不存在（标题行也不许编一句计数）
        assert view.progress_text() == ""
        assert "暂无" not in view.progress_text() and "待办" not in view.progress_text()
    finally:
        _close(panel)


# ------------------------------------------------------------------ 红线 4
@pytest.mark.parametrize("payload", [
    b'{"version": 1, "session_id": "x", "items": [',      # 半截 JSON
    b'{"version": 99, "items": []}',                        # 未知版本
    b'{"version": 1, "items": "not-a-list"}',               # items 不是列表
    b'{"version": 1, "items": [{"text": 1, "status": 2}]}',  # 条目类型全错
])
def test_a_broken_ledger_never_raises_and_stays_quiet(tmp_path, payload):
    """坏账本：不抛、不弹错、清单安静收起（面板其余部分照常）。"""
    panel, _service, cfg = _make(tmp_path)
    try:
        session_id = panel.current_session_id()
        path = plan_mod.plan_path(cfg, session_id)
        assert path is not None
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(payload)

        panel.refresh_status()          # 不许抛
        assert panel.todo_view.isHidden(), payload
        assert panel.todo_view.row_texts() == []
        # 面板本体没受影响：输入区还能用
        panel.set_input_text("账本坏了也不影响我说话")
        assert panel.input_text() == "账本坏了也不影响我说话"
    finally:
        _close(panel)


def test_malformed_rows_are_skipped_instead_of_crashing_the_view(tmp_path):
    """畸形条目只影响"这一行画不画"（视图自己的闸，不依赖读盘侧）。"""
    panel, _service, _cfg = _make(tmp_path)
    try:
        view = panel.todo_view
        changed = view.apply([
            {"text": "正常的一条", "status": plan_mod.STATUS_PENDING},
            "不是字典",
            {"text": "状态不认识", "status": "unknown"},
            {"text": "   ", "status": plan_mod.STATUS_DONE},
            None,
        ])
        assert changed is True
        assert view.row_texts() == ["正常的一条"]
        # 一个能画的都没有 → 安静收起
        assert view.apply([{"text": "x", "status": "?"}]) is True
        assert view.isHidden()
        assert view.apply([]) is False   # 幂等：没变就不动控件
    finally:
        _close(panel)


# ------------------------------------------------------------------ 红线 5
def test_expanding_does_not_touch_the_state_line_or_the_problem_row(tmp_path):
    """展开/收起只改清单自己的高度：既有播报行与 A6 问题行一字不动。"""
    panel, service, cfg = _make(tmp_path)
    try:
        rid = _send(panel, service, "做件事")
        panel._set_state("正在处理…")
        panel._set_problem("draft", "草稿没存下来：磁盘写入被拒绝")
        app.processEvents()
        _write(cfg, panel.current_session_id(), THREE)
        _activity(panel, service, rid)
        # 基线取在**播报之后**（C3 评审批 B P1）：同一条播报行现在会回写状态行
        # （"正在处理… · 当前步骤"），所以"展开前后一字不动"的基线必须在它之后取。
        # 这条用例钉的是"展开/收起不动状态行与问题行"，不是"播报不动状态行"——
        # 后者正是 P1 改掉的那条旧行为。
        assert panel.state_label.text().startswith("正在处理… · "), panel.state_label.text()
        state_before = panel.state_label.text()
        notice_before = panel.attachment_notice.text()
        problems_before = dict(panel._problems)
        state_hidden = panel.state_label.isHidden()
        notice_hidden = panel.attachment_notice.isHidden()

        view = panel.todo_view
        assert view.set_expanded(True) is True
        app.processEvents()
        assert view.toggle() is True          # 收起（入口被点的同一条路径）
        app.processEvents()
        assert view.set_expanded(True) is True

        # 展开/收起**不动**状态行：基线是播报之后的那一句（见上），不是固定字面量
        # ——固定成「正在处理…」就等于把 P1 的旧行为又钉回去。
        assert panel.state_label.text() == state_before, panel.state_label.text()
        assert panel.attachment_notice.text() == notice_before
        assert panel.attachment_notice.text().startswith("草稿没存下来")
        assert dict(panel._problems) == problems_before
        assert panel.state_label.isHidden() == state_hidden
        assert panel.attachment_notice.isHidden() == notice_hidden
        # 播报行（这一轮的步骤行）也还在，一字没动
        steps = panel._bubbles[-1].steps_text()
        assert "更新任务账本" in steps
    finally:
        _close(panel)


# ------------------------------------------------------------------ 超多
def test_a_long_ledger_says_how_many_rows_are_not_shown(tmp_path):
    """超过上限：画满 `MAX_VIEW_ROWS` 行，多出来的如实计数（不静默吃掉）。"""
    panel, _service, _cfg = _make(tmp_path)
    try:
        view = panel.todo_view
        many = [{"text": f"第 {index} 件事", "status": plan_mod.STATUS_PENDING}
                for index in range(1, 21)]
        assert view.apply(many) is True
        assert view.row_count() == plan_view.MAX_VIEW_ROWS
        assert view.more_text() == "还有 8 项未显示"
        assert not view.isHidden()

        # 收缩到上限以内之后，那一句必须消失（不残留一行空话）
        view.apply(many[:3])
        assert view.row_count() == 3
        assert view.more_text() == ""
        assert view.is_body_visible() is False   # 仍然默认收起
    finally:
        _close(panel)


def test_a_hand_edited_over_long_ledger_is_capped_by_the_reader(tmp_path):
    """磁盘被手写成 20 条：读侧截到 12 条（账本上限），界面画满 12 行且不抛。"""
    panel, _service, cfg = _make(tmp_path)
    try:
        many = [{"text": f"第 {index} 件事", "status": plan_mod.STATUS_PENDING}
                for index in range(1, 21)]
        _write(cfg, panel.current_session_id(), many)
        panel.refresh_status()
        view = panel.todo_view
        assert view.row_count() == plan_mod.MAX_ITEMS
        assert view.more_text() == ""
        assert not view.isHidden()
    finally:
        _close(panel)


# ------------------------------------------------------------------ 纯函数面
def test_the_pure_projection_keeps_the_ledger_order_and_counts():
    """纯函数面：顺序即账本顺序（不按状态重排），计数口径与 `plan.detail_line` 一致。"""
    rows, hidden = plan_view.visible_rows(THREE)
    assert rows == [
        (plan_mod.STATUS_PENDING, "把三份截图按日期归档"),
        (plan_mod.STATUS_IN_PROGRESS, "整理这周的会议纪要"),
        (plan_mod.STATUS_DONE, "读一遍现有实现"),
    ]
    assert hidden == 0
    assert plan_view.summary_text(THREE) == (
        f"{plan_view.HEADER_TITLE} · {plan_mod.detail_line(THREE)}")
    assert plan_view.progress_text(THREE) == "完成 1/3"
    assert plan_view.progress_counts(THREE) == (1, 3)
    assert plan_view.header_state(THREE) == "running"
    assert plan_view.summary_text([]) == ""
    assert plan_view.glyph_state(plan_mod.STATUS_DONE) == "done"
    assert plan_view.glyph_state(plan_mod.STATUS_IN_PROGRESS) == "running"
    assert plan_view.glyph_state(plan_mod.STATUS_PENDING) == "pending"
    # 未知状态一律按"待办"画：不猜它是成功还是失败
    assert plan_view.glyph_state("nonsense") == "pending"
    # 三个状态标记互不相同（字色之外还有形状可辨：中性点 / 进行中的箭头 / 完成的勾）
    marks = {plan_view.glyph_state(status) for status in plan_mod.STATUSES}
    assert len(marks) == 3, marks
    assert marks == {"pending", "running", "done"}
    # 未知状态不猜：既不编一个状态名，也不进清单（`visible_rows` 已经把它滤掉）
    assert plan_view.status_label("unknown") == "unknown"
