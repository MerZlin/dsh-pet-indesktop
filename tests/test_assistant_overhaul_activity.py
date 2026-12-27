# -*- coding: utf-8 -*-
"""UI 专项 A 批：活动/子任务/目标/计划的渐进披露、对齐与键盘可达。

本文件只钉这一批新增或修复的可见行为：

1. 后台服务 / 子任务行是「点了才展开」的，右侧必须有一个自绘折叠标记（不靠字符），
   展开与收起方向如实跟随，且不能压住行内状态词；
2. 子任务展开后的「全部停止」在可见处点名要停的对象与数量，停止汇总出现后让位；
3. 目标没有判据时不摆一个点开只有空面的「展开判据」；完成态与可继续态各说各的；
   键盘 Tab 顺序按屏幕从上到下；
4. 计划版本变化后卡面只呈现最新版本，批准动作仍带当前版本，焦点不被刷新夺走；
5. 活动坞空时零高、槽位清空后旧控件迟到事件不把坞重新拉开；切会话后迟到的目标
   载入回执不覆盖新会话卡面。
"""

from __future__ import annotations

import os
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402

pytest.importorskip("PySide6")

from PySide6.QtCore import QPoint, Qt  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import (  # noqa: E402
    QApplication,
    QFrame,
    QLabel,
    QLineEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from pet.assistant import plan_mode as pm  # noqa: E402
from pet.assistant import task_tree, theme  # noqa: E402
from pet.assistant.activity_dock import ActivityDock, ActivitySection  # noqa: E402
from pet.assistant.background_view import (  # noqa: E402
    BackgroundServicesPanel,
    InlineDisclosure,
)
from pet.assistant.goal_conversation_card import GoalConversationCard, _GoalRow  # noqa: E402
from pet.assistant.plan_card import PlanCard  # noqa: E402
from pet.assistant.task_tree_view import SubtaskPanel  # noqa: E402
from pet.harness_client.client import BackgroundService  # noqa: E402
from tests.test_assistant_background_view import _service_wire  # noqa: E402
from tests.test_assistant_goal_conversation import (  # noqa: E402
    GoalConnection,
    Owner,
    _model,
    _texts,
    attest_identity_source,
)

app = QApplication.instance() or QApplication([])
SIZES = ((860, 580), (940, 680), (1440, 900))


def _settle() -> None:
    for _ in range(4):
        app.processEvents()


def _service(task_id="bg-1", **overrides) -> BackgroundService:
    return BackgroundService.from_wire(_service_wire(taskId=task_id, **overrides))


def _child(task_id, status="running", *, role="力工肥鱼", note="", order=0):
    return task_tree.ChildRow(
        task_id=task_id, status=status, requests=3, wall_clock_ms=600_000,
        tool_time_ms=300_000, role_id="executor" if role else "",
        role_name=role, role_kind="executor" if role else "", model_id="work-model",
        progress_note=note, progress_at=1_700_000_000_000 if note else 0,
        order=order,
    )


def _host(widget, width=940, height=680) -> QWidget:
    host = QWidget()
    layout = QVBoxLayout(host)
    layout.addWidget(widget)
    layout.addStretch(1)
    host.setStyleSheet(theme.stylesheet({}))
    host.resize(width, height)
    host.show()
    _settle()
    return host


# ---------------------------------------------------------------------------
# 1. 可展开的行有自绘折叠标记
# ---------------------------------------------------------------------------

def test_background_row_paints_a_caret_and_follows_expand_state():
    card = BackgroundServicesPanel()
    card.show_services([_service("bg-1", args=["-m", "http.server", "--bind", "127.0.0.1"])])
    host = _host(card)
    try:
        row, = card.row_widgets()
        assert row.caret_direction() == "right"
        assert row.expand_button.layout().contentsMargins().right() == InlineDisclosure.CARET_SLOT
        state = row.state_label.mapTo(row, QPoint())
        caret_left = row.expand_button.width() - InlineDisclosure.CARET_SLOT
        assert state.x() + row.state_label.width() <= caret_left + 1, (
            "状态词压到了折叠标记槽里", state.x() + row.state_label.width(), caret_left)
        row.expand_button.click()
        _settle()
        assert row.caret_direction() == "down"
        assert row._detail.isVisibleTo(row)
        row.expand_button.click()
        _settle()
        assert row.caret_direction() == "right"
    finally:
        host.close()
        card.deleteLater()


def test_subtask_row_paints_a_caret_and_follows_expand_state():
    panel = SubtaskPanel()
    panel.show_rows((_child("task:1", "running", role="力工肥鱼", note="正在核对三条待办"),))
    host = _host(panel, 860, 580)
    try:
        panel.header.click()
        _settle()
        row, = panel.row_widgets()
        assert row.caret_direction() == "right"
        assert row.expand_button.layout().contentsMargins().right() == InlineDisclosure.CARET_SLOT
        state = row.state_label.mapTo(row, QPoint())
        caret_left = row.expand_button.width() - InlineDisclosure.CARET_SLOT
        assert state.x() + row.state_label.width() <= caret_left + 1
        row.expand_button.click()
        _settle()
        assert row.caret_direction() == "down"
        assert row._detail.isVisibleTo(row)
    finally:
        host.close()
        panel.deleteLater()


def test_rows_with_and_without_actions_keep_the_same_disclosure_column():
    card = BackgroundServicesPanel()
    card.show_services([
        _service("bg-run"),
        _service("bg-fail", state="exited", exitCode=2, program="bad.exe", args=[]),
    ])
    host = _host(card, 940, 680)
    try:
        running, failed = card.row_widgets()
        running_right = (running.expand_button.mapTo(running, QPoint()).x()
                         + running.expand_button.width())
        failed_right = (failed.expand_button.mapTo(failed, QPoint()).x()
                        + failed.expand_button.width())
        assert abs(running_right - failed_right) <= 1, (
            "有停止键的行与没有停止键的行，折叠标记/状态列不在同一条竖线上",
            running_right, failed_right)
    finally:
        host.close()
        card.deleteLater()

    panel = SubtaskPanel()
    panel.show_rows((
        _child("task:1", "running", order=0),
        _child("task:2", "failed", order=1),
    ))
    host = _host(panel, 940, 680)
    try:
        panel.header.click()
        _settle()
        running, failed = panel.row_widgets()
        running_right = (running.expand_button.mapTo(running, QPoint()).x()
                         + running.expand_button.width())
        failed_right = (failed.expand_button.mapTo(failed, QPoint()).x()
                        + failed.expand_button.width())
        assert abs(running_right - failed_right) <= 1, (running_right, failed_right)
    finally:
        host.close()
        panel.deleteLater()


def test_no_caret_character_is_written_into_row_labels():
    card = BackgroundServicesPanel()
    card.show_services([_service("bg-1")])
    panel = SubtaskPanel()
    panel.show_rows((_child("task:1", "running"),))
    host = _host(QWidget())
    layout = host.layout()
    layout.insertWidget(0, card)
    layout.insertWidget(1, panel)
    try:
        panel.header.click()
        _settle()
        texts = [label.text() for parent in (card, panel)
                 for label in parent.findChildren(QLabel) if label.isVisible()]
        assert not [text for text in texts if any(ch in text for ch in "▸▾▴⌄⌃")], texts
    finally:
        host.close()
        card.deleteLater()
        panel.deleteLater()


# ---------------------------------------------------------------------------
# 2. 整批停止在可见处点名对象
# ---------------------------------------------------------------------------

def test_batch_stop_scope_names_targets_visibly_and_yields_to_the_summary():
    panel = SubtaskPanel()
    panel.bind_task_names([
        {"tool_name": "task.spawn", "summary":
         "child task:1 is spawned (3 request(s) reserved, 600000 ms wall clock, "
         "300000 ms tool time)", "outcome": "succeeded", "operation_id": "op-1",
         "turn_id": "turn:t1", "target": "整理待办"},
        {"tool_name": "task.spawn", "summary":
         "child task:2 is spawned (3 request(s) reserved, 600000 ms wall clock, "
         "300000 ms tool time)", "outcome": "succeeded", "operation_id": "op-2",
         "turn_id": "turn:t1", "target": "核对日期"},
    ])
    panel.show_rows((
        _child("task:1", "running", role="", order=0),
        _child("task:2", "queued", role="", order=1),
        _child("task:3", "failed", role="", order=2),
    ))
    host = _host(panel, 860, 580)
    try:
        panel.header.click()
        _settle()
        assert panel.stop_all_scope.isVisibleTo(panel)
        scope = panel.stop_all_scope.text()
        assert "整理待办" in scope and "核对日期" in scope, scope
        assert "2 个" in panel.stop_all_scope.accessibleName()
        assert panel.stop_all_button.text() == "全部停止"
        button = panel.stop_all_button
        scope_rect = panel.stop_all_scope.rect()
        scope_origin = panel.stop_all_scope.mapTo(panel, QPoint())
        button_origin = button.mapTo(panel, QPoint())
        assert scope_origin.x() >= button_origin.x() + button.width(), (
            "可见的停止范围压到了停止按钮上", scope_origin.x(), button_origin.x())
        assert scope_rect.width() > 0
        assert "整理待办" in panel.stop_all_scope.toolTip()

        outcomes = (
            task_tree.CancelOutcome(task_id="task:1", accepted=True, settled=True,
                                    drained=True, phase="settled"),
            task_tree.CancelOutcome(task_id="task:2", accepted=True, settled=True,
                                    drained=True, phase="settled"),
        )
        panel._on_stop_all_done(outcomes)
        _settle()
        assert not panel.stop_all_scope.isVisibleTo(panel), "汇总出现后范围句让位"
        assert panel.stop_all_note.isVisibleTo(panel)
        assert "已停止全部 2 个子任务" in panel.stop_all_note.text()
    finally:
        host.close()
        panel.deleteLater()


# ---------------------------------------------------------------------------
# 3. 目标：无判据不摆空披露；完成 / 可继续分清；键盘顺序按画面顺序
# ---------------------------------------------------------------------------

def _goal(status, *, criteria=(), objective="把财务简报交到我手上", consumed=1):
    return SimpleNamespace(
        goal_id="goal:1", objective=objective, status=status, status_text=status,
        progress_text="续作 1/3 · 请求 2/12 · 活动 15s/600s",
        waiting_reason="", criteria=tuple(criteria), prev=None,
        consumed_turns=consumed, continuation_turns=consumed == 1 and 1 or 0,
        needs_attestation=False, exhausted_limits=(), objective_label="", source_quote="",
        missing_from_quote=(), reason_detail="", waiting_for_user=False,
    )


@pytest.mark.parametrize("status", ["completed", "active"])
def test_goal_without_criteria_does_not_offer_an_empty_disclosure(status):
    row = _GoalRow(_goal(status), lambda *_: None)
    row.show()
    try:
        disclosure = [b for b in row.findChildren(QPushButton, "assistant-decision-action")
                      if b.text() in ("展开判据", "收起判据") and b.isVisible()]
        assert disclosure == [], f"{status} 没有判据却摆了「展开判据」"
        detail = row.findChild(ActivitySection)
        assert detail is None or not detail.isVisibleTo(row)
        buttons = {b.text() for b in row.findChildren(QPushButton) if b.isVisible()}
        if status == "completed":
            assert "继续" not in buttons and "暂停" not in buttons
            assert _texts(row)[0].startswith("目标已完成：")
        else:
            assert "继续" in buttons and "暂停" in buttons
            assert any("点「继续」会在当前打开的对话里进行。" == t for t in _texts(row))
    finally:
        row.close()


def test_goal_meta_lines_use_the_shared_muted_meta_style():
    row = _GoalRow(_goal("active", objective="把本季度财务简报整理成可交付清单"), lambda *_: None)
    row.show()
    try:
        meta = [label.text() for label in row.findChildren(QLabel)
                if label.objectName() == "assistant-inline-meta" and label.isVisible()]
        assert any(text.startswith("目标属于当前工作区") for text in meta), meta
        assert any(text.startswith("续作 1/3") for text in meta), meta
        assert any(text.startswith("已安排继续") for text in meta), meta
    finally:
        row.close()


def test_completed_goal_shows_done_without_continue_and_active_shows_continue_hint():
    connection, owner = GoalConnection(), Owner()
    connection.goals[0].update(status="completed", consumedTurns=1)
    done, = _model(connection, owner).load().cards()
    row = _GoalRow(done, lambda *_: None)
    row.show()
    try:
        assert _texts(row)[0] == "目标已完成：" + connection.goals[0]["objective"]
        visible = {b.text() for b in row.findChildren(QPushButton) if b.isVisible()}
        assert "继续" not in visible and "暂停" not in visible
        assert not any(t.startswith("点「继续」") for t in _texts(row))
    finally:
        row.close()

    connection.goals[0].update(status="active")
    active, = _model(connection, owner).load().cards()
    row = _GoalRow(active, lambda *_: None)
    row.show()
    try:
        visible = {b.text() for b in row.findChildren(QPushButton) if b.isVisible()}
        assert "继续" in visible and "暂停" in visible
        assert any(t == "点「继续」会在当前打开的对话里进行。" for t in _texts(row))
    finally:
        row.close()


def test_waiting_review_tab_order_follows_the_visual_order():
    from tests.test_assistant_goal_waiting_review import WaitingReviewConnection

    goal, = _model(WaitingReviewConnection(), Owner()).load().cards()
    row = _GoalRow(goal, lambda *_: None)
    row.show()
    try:
        note = row.findChild(QLineEdit)
        sign = next(b for b in row.findChildren(QPushButton) if b.text() == "签认")
        note.setText("看过原表")
        _settle()
        row.disclosure.setFocus()
        _settle()
        order = []
        for _ in range(5):
            widget = app.focusWidget()
            order.append(widget.text() if hasattr(widget, "text") and not isinstance(widget, QLineEdit)
                         else type(widget).__name__)
            QTest.keyClick(widget, Qt.Key.Key_Tab)
            _settle()
        assert order[:5] == ["收起判据", "继续", "暂停", "QLineEdit", "签认"], order
        assert sign.isEnabled()
    finally:
        row.close()


def test_switching_conversation_drops_a_late_goal_load(monkeypatch):
    from pet.assistant import goal_conversation_card as card_mod

    pending = []

    def fake_run(call, on_result):
        pending.append((call, on_result))

    monkeypatch.setattr(card_mod, "run_action", fake_run)
    connection, owner = GoalConnection(), Owner()
    owner.session = "session:a"
    card = GoalConversationCard(lambda: connection,
                                lambda link: attest_identity_source(owner, link))
    try:
        card.refresh()
        app.processEvents()
        assert len(pending) == 1
        call_a, deliver_a = pending.pop(0)
        result_a = call_a()
        owner.session = "session:b"
        card.refresh()
        app.processEvents()
        assert len(pending) == 1, "切到 B 后必须立刻发起 B 的读取"
        call_b, deliver_b = pending.pop(0)
        deliver_a(result_a, "")
        app.processEvents()
        assert card._cards == (), "A 的迟到回执覆盖了 B 尚未完成的卡面"
        assert card._loading and not card.isEnabled()
        connection.goals[0]["objective"] = "B 会话当前读到的目标"
        deliver_b(call_b(), "")
        app.processEvents()
        assert [g.objective for g in card._cards] == ["B 会话当前读到的目标"]
        assert card.isEnabled()
        deliver_a(result_a, "")
        app.processEvents()
        assert [g.objective for g in card._cards] == ["B 会话当前读到的目标"]
    finally:
        card.close()


# ---------------------------------------------------------------------------
# 4. 计划版本变化与焦点
# ---------------------------------------------------------------------------

def test_plan_revision_change_keeps_focus_and_renders_only_the_latest_version():
    card = PlanCard()
    host = _host(card, 860, 580)
    seen = []
    card.approve_requested.connect(seen.append)
    try:
        v1 = pm.PlanSnapshot(
            state=pm.STATE_AWAITING_APPROVAL, present=True, revision=1,
            goal="整理财务简报", steps=("读取原始台账", "核对报告数字", "写入简报清单"))
        assert card.render(v1)
        _settle()
        card.approve_button.setFocus()
        _settle()
        assert card.approve_button.hasFocus()
        v2 = pm.PlanSnapshot(
            state=pm.STATE_AWAITING_APPROVAL, present=True, revision=2,
            goal="整理财务简报（修订）", steps=("重新核对台账",))
        assert card.render(v2)
        _settle()
        assert card.approve_button.hasFocus(), "刷新把键盘焦点从批准按钮上抢走了"
        text = card.text()
        assert "第 2 版" in text and "第 1 版" not in text
        assert "整理财务简报（修订）" in text and "写入简报清单" not in text
        assert card.approve_button.accessibleDescription() == "批准第 2 版并开始执行"
        card.approve_button.click()
        assert seen == [2], "批准必须带当前显示的版本"
        assert card.steps_layout.count() == 1
        assert card.minimumSizeHint().width() < 860
    finally:
        host.close()
        card.deleteLater()


# ---------------------------------------------------------------------------
# 5. 活动坞空态与切会话清理
# ---------------------------------------------------------------------------

def test_dock_collapses_after_clear_and_ignores_removed_widget_late_events():
    dock = ActivityDock()
    host = _host(dock)
    try:
        first = QFrame()
        second = QFrame()
        dock.set_widget("a", first)
        dock.set_widget("b", second)
        _settle()
        assert dock.isVisibleTo(host)
        dock.clear()
        _settle()
        assert dock.isHidden(), "清空槽位后活动坞必须收起，不占高度"
        assert first.parentWidget() is None and second.parentWidget() is None
        # 旧控件在摘离之后迟到的 ShowToParent / Show 不许把坞重新拉开。
        first.setVisible(True)
        app.processEvents()
        assert dock.isHidden()
    finally:
        host.close()
        dock.deleteLater()


def test_dock_empty_on_a_real_panel_takes_zero_pixels(tmp_path):
    from tests.test_assistant_panel import _panel, _pump_deferred

    panel, _service_obj, _cfg = _panel(tmp_path)
    try:
        panel.resize(940, 680)
        panel.show()
        _settle()
        assert panel.activity_dock.isHidden()
        assert panel.activity_dock.height() == 0 or not panel.activity_dock.isVisible()
        assert panel.goal_conversation_card.isHidden()
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()
