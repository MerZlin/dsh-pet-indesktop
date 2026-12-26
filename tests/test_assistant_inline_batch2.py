from __future__ import annotations

import re

import pytest
from PySide6.QtCore import QPoint, Qt
from PySide6.QtGui import QColor, QFontMetrics
from PySide6.QtTest import QTest

from pet.assistant import cards as cards_mod
from pet.assistant import theme
from pet.assistant.task_tree import ChildRow
from pet.assistant.task_tree_view import SubtaskPanel
from tests import test_assistant_background_view as background
from tests.test_assistant_panel import _panel, _pump_deferred

background_card = background.background_card


def test_background_does_not_repeat_age_or_state(background_card):
    card, row = background_card()
    text = background._visible_background_text(card)
    ages = re.findall(r"(?:已运行|已跑|已)\s*65\s*秒", text)
    print(f"background: ages={len(ages)}, running={text.count('进行中')}")
    assert not ages, text
    # 2026-11-21：行右侧**允许**把运行状态说成一句话（图形 + 一个词），但只许出现一次，
    # 而且不许多出一句"已运行 65 秒"那种把秒数重复一遍的句子。
    assert text.count("进行中") == 1, text
    assert row.lifetime_label.text() == "65 秒"
    assert "状态" not in text, text
    assert row.log.font().pixelSize() == theme.AUX_PX
    metrics = QFontMetrics(row.log.font())
    assert metrics.horizontalAdvance("iiii") == metrics.horizontalAdvance("WWWW") > 0
    assert row.log.palette().text().color() != row.detail_label.palette().windowText().color()


def test_background_stop_stays_on_row_and_retain_moves_to_output(background_card):
    _, row = background_card()
    assert row.stop_button.geometry().right() == row.contentsRect().right()
    assert row._detail.isAncestorOf(row.retain_button)
    assert row.retain_button.isVisible()
    row.expand_button.click()
    assert row.stop_button.isVisible() and not row.retain_button.isVisible()


@pytest.mark.parametrize(("budgets", "expected"), [((600_000, 300_000), "10 分"), ((61_000,), "1 分 1 秒"), ((0,), "")])
def test_subtask_summary_displays_the_budget_not_elapsed_time(budgets, expected):
    background._qapp()
    view = SubtaskPanel()
    try:
        view.show_rows(tuple(ChildRow(task_id=f"task:{i}", wall_clock_ms=ms) for i, ms in enumerate(budgets)))
        assert "用时" not in view.title_text()
        if expected:
            assert f"最长 {expected}" in view.header.toolTip()
        else:
            assert "时限" not in view.title_text()
    finally:
        view.deleteLater()


@pytest.mark.parametrize(("width", "height"), [(1440, 900), (940, 680), (860, 580)])
def test_empty_content_is_centered_without_clipping(tmp_path, width, height):
    panel, _, _ = _panel(tmp_path)
    try:
        panel.resize(width, height)
        panel.show()
        _pump_deferred()
        viewport = panel.empty_page.viewport()
        empty = panel.empty_state
        holder = empty._holder
        delta = abs(holder.mapTo(viewport, holder.rect().center()).y() - viewport.rect().center().y())
        print(f"empty {width}x{height}: center delta={delta}px, width={holder.width()}px")
        assert delta <= 24
        assert holder.width() <= cards_mod.SUGGESTION_COLUMN_WIDTH
        assert holder.mapTo(viewport, QPoint()).y() >= 0
        assert holder.mapTo(viewport, holder.rect().bottomRight()).y() < viewport.height()
        assert panel.empty_page.verticalScrollBar().maximum() == 0
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


@pytest.mark.parametrize(("service", "state", "token", "color"), [
    ({"state": "exited", "exitCode": 0}, "done", "SUCCESS", theme.SUCCESS),
    ({"state": "exited", "exitCode": 1}, "failed", "INLINE_FAILURE", "#A33D43"),
    ({"state": "unknown"}, "stopped", "INK_3", theme.INK_3),
])
def test_status_tokens_reach_the_visible_palette(background_card, service, state, token, color):
    """状态图形画成哪个形态、用哪个令牌色——**图形**判据，不再看字符。"""
    _, row = background_card(**service)
    if token:
        assert theme.TOKENS.get(token) == color
    assert row.glyph_state() == state, (row.glyph_state(), state)
    assert row.status_glyph.isVisible()
    assert QColor(row.status_glyph.color()) == QColor(color)


@pytest.fixture
def pending_approval(tmp_path):
    from types import SimpleNamespace

    from pet.assistant.harness_lane import HarnessLane

    panel, _, _ = _panel(tmp_path)
    try:
        panel.resize(940, 680)
        panel.show()
        panel._add_bubble("user", "处理项目笔记。")
        lane = HarnessLane(panel)
        request = SimpleNamespace(request_id="request:approval", summary="写入 项目笔记.md",
                                  options=("allow", "deny"))
        lane._sync_approval_card(SimpleNamespace(pending_approvals=(request,)))
        _pump_deferred()
        yield lane._approval_card
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_approval_scope_is_available_without_disclosure(pending_approval):
    from pet.assistant.harness_lane import (
        APPROVAL_ALLOW_TEXT, APPROVAL_DENY_TEXT, APPROVAL_SCOPE_FACT)
    card = pending_approval
    # 新设计高度更大。上界 220（实测 210）：卡面那句范围事实现在点明「同一个工具」，
    # 比改前多六七字，940 档下卡片高 196 → 210；判据仍是"折叠态一张卡不撑掉对话区"。
    assert card.height() >= 100 and card.height() <= 220
    # 问句正确
    assert hasattr(card, 'question_label')
    assert "允许肥鱼写入「项目笔记.md」吗？" in card.question_label.text()
    # 按钮文案：肯定写清**真实范围**（30 分钟的 session grant），否定一律「不允许」
    assert card.allow_button.text() == APPROVAL_ALLOW_TEXT == "允许并记住 30 分钟"
    assert card.deny_button.text() == APPROVAL_DENY_TEXT == "不允许"
    # 说明文字可见
    assert card.info_label.isVisible()
    assert card.info_label.text() == APPROVAL_SCOPE_FACT
    # 无旧元素
    assert not hasattr(card, 'summary_button')



@pytest.mark.parametrize("decision", ["allow", "deny"])
def test_approval_is_one_line_until_the_scope_is_opened(tmp_path, decision):
    from types import SimpleNamespace
    from pet.assistant.harness_lane import (
        APPROVAL_ALLOW_TEXT, APPROVAL_DENY_TEXT, HarnessLane)
    from tests.test_assistant_panel import _panel, _pump_deferred

    panel, _, _ = _panel(tmp_path)
    try:
        panel.resize(940, 680)
        panel.show()
        panel._add_bubble("user", "处理项目笔记。")
        lane = HarnessLane(panel)
        request = SimpleNamespace(request_id="request:approval", summary="写入 项目笔记.md",
                                  options=("allow", "deny"))
        lane._sync_approval_card(SimpleNamespace(pending_approvals=(request,)))
        _pump_deferred()
        card = lane._approval_card
        text = background._visible_background_text(card)
        print(f"approval: height={card.height()}px")
        # 上界 220 = 实测 210 + 呼吸（卡面那句范围事实点名了"同一个工具"）
        assert card.height() >= 100 and card.height() <= 220
        assert "允许肥鱼写入「项目笔记.md」吗？" in text
        assert card.allow_button.text() == APPROVAL_ALLOW_TEXT
        assert card.deny_button.text() == APPROVAL_DENY_TEXT
        answered = []
        card.answered.connect(lambda *args: answered.append(args))
        if decision == "deny":
            card.deny_button.click()
            assert not answered
            card.deny_button.click()  # 再次确认不允许
        else:
            card.allow_button.click()
        assert answered == [("request:approval", decision)]
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


@pytest.mark.parametrize("seconds", [120, None, -1])
def test_question_contains_its_relative_deadline_not_an_iso_stamp(tmp_path, seconds):
    from datetime import datetime, timedelta, timezone
    from types import SimpleNamespace

    from PySide6.QtWidgets import QLabel

    from pet.assistant.harness_lane import HarnessLane
    from pet.chat import question_card

    panel, _, _ = _panel(tmp_path)
    try:
        panel.resize(860, 580)
        panel.show()
        panel._add_bubble("user", "处理项目笔记。")
        lane = HarnessLane(panel)
        params = {"questionId": "preview", "questionRevision": 1, "question": "按优先级还是截止时间？",
                  "options": ["按优先级", "按截止时间"], "defaultAnswer": "按优先级"}
        if seconds is not None:
            params["expiresAt"] = (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat()
        lane.on_question(SimpleNamespace(raw=params))
        _pump_deferred()
        card = lane._question_cards["preview"]
        shown = background._visible_background_text(card)
        hits = re.findall(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}", shown)
        assert card.isVisible() and card.question_body() in shown
        assert "模型在问你一件事" not in shown and not hits
        # 2026-11-21：提问卡是决策面（小类目 + 16/500 问句 + 12 提示 + 右端动作），
        # 不再是一行 24px 的摘要；截止时间写在提示行上（相对秒数，不是 ISO）。
        assert card.question_label.font().pixelSize() == 16
        assert card.hint_label.isVisibleTo(card)
        assert "最多" not in panel.state_text()
        if seconds == 120:
            assert card.kicker_text() == question_card.KICKER_WAITING == "需要回答", (
                card.kicker_text())
            assert re.search(r"最多等 (?:120|119) 秒", card.hint_text()), card.hint_text()
        elif seconds is None:
            assert card.kicker_text() == question_card.KICKER_WAITING == "需要回答", (
                card.kicker_text())
            assert "最多" not in card.hint_text(), card.hint_text()
        else:
            assert card.status == question_card.STATUS_EXPIRED
            assert not card.can_answer and "默认继续" in card.hint_text()
            assert card.kicker_text() == "已结束", card.kicker_text()
            assert card.question_body() in background._visible_background_text(card)
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


@pytest.mark.parametrize("choice", ["按优先级", "按截止时间"])
def test_question_option_is_clickable_without_an_extra_hint_line(tmp_path, choice):
    from datetime import datetime, timedelta, timezone

    from PySide6.QtWidgets import QPushButton

    from pet.chat.question_card import OPTION_OBJECT, QuestionCardHost

    panel, _, _ = _panel(tmp_path)
    sent = []
    host = QuestionCardHost(lambda method, params: sent.append((method, params["answer"])))
    try:
        panel.show()
        panel._add_bubble("user", "整理待办。")
        card = host.card_for({
            "questionId": "preview", "questionRevision": 1, "question": "按优先级还是截止时间？",
            "options": ["按优先级", "按截止时间"], "defaultAnswer": "按优先级",
            "expiresAt": (datetime.now(timezone.utc) + timedelta(seconds=120)).isoformat(),
        }, parent=panel.decision_dock.holder("harness-question"))
        panel.decision_dock.mount("harness-question", card)
        _pump_deferred()
        text = background._visible_background_text(card)
        # 提示行写相对秒数；"没人回答时会怎样"由默认答案那一句说清（不写"超时"这种裸词）。
        assert "最多等" in text and "120" in text, text
        assert "没人回答时模型会" not in text and "输入框回答" not in text
        button = next(button for button in card.findChildren(QPushButton, OPTION_OBJECT)
                      if button.text() == choice)
        assert button.isVisible() and button.isEnabled()
        QTest.mouseClick(button, Qt.MouseButton.LeftButton)
        assert sent == [("question.respond", choice)]
        assert card.hint_text() == f"已回答：{choice}"
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()

def test_approval_esc_denies(tmp_path):
    from types import SimpleNamespace
    from pet.assistant.harness_lane import HarnessLane
    from PySide6.QtTest import QTest
    from tests.test_assistant_panel import _panel, _pump_deferred

    panel, _, _ = _panel(tmp_path)
    try:
        panel.resize(940, 680)
        panel.show()
        panel._add_bubble("user", "处理项目笔记。")
        lane = HarnessLane(panel)
        request = SimpleNamespace(request_id="request:approval", summary="写入 项目笔记.md",
                                  options=("allow", "deny"))
        lane._sync_approval_card(SimpleNamespace(pending_approvals=(request,)))
        _pump_deferred()
        card = lane._approval_card
        answered = []
        card.answered.connect(lambda *args: answered.append(args))
        QTest.keyPress(card, Qt.Key_Escape)
        _pump_deferred()
        assert len(answered) == 1 and answered[0] == ("request:approval", "deny")
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_approval_resolve_idempotent_and_no_broken_refs(tmp_path):
    """测试 resolve 方法：无崩溃、重复调用安全、按钮被禁用隐藏。"""
    from types import SimpleNamespace
    from pet.assistant.harness_lane import HarnessLane
    from tests.test_assistant_panel import _panel, _pump_deferred

    panel, _, _ = _panel(tmp_path)
    try:
        panel.resize(940, 680)
        panel.show()
        panel._add_bubble("user", "处理项目笔记。")
        lane = HarnessLane(panel)
        request = SimpleNamespace(request_id="req:1", summary="写入 test.md", options=("allow", "deny"))
        lane._sync_approval_card(SimpleNamespace(pending_approvals=(request,)))
        _pump_deferred()
        card = lane._approval_card

        # 第一次 resolve
        card.resolve("已答复")
        _pump_deferred()
        assert card.is_resolved()
        assert not card.allow_button.isEnabled() and card.allow_button.isHidden()
        assert not card.deny_button.isEnabled() and card.deny_button.isHidden()

        # 第二次 resolve 应安全返回，不崩溃，按钮状态保持不变
        # 注意：不假设高度不变，因为可能有其他布局调整
        card.resolve("再次答复")
        _pump_deferred()
        assert card.is_resolved()
        # 按钮应仍被禁用并隐藏
        assert not card.allow_button.isEnabled() and card.allow_button.isHidden()
        assert not card.deny_button.isEnabled() and card.deny_button.isHidden()
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_approval_origin_preserved_in_info_label(tmp_path):
    """测试 note_origin 设置来源后，info_label 显示来源且 show_request 不覆盖。"""
    from types import SimpleNamespace
    from pet.assistant.harness_lane import HarnessLane
    from tests.test_assistant_panel import _panel, _pump_deferred

    panel, _, _ = _panel(tmp_path)
    try:
        panel.resize(940, 680)
        panel.show()
        panel._add_bubble("user", "处理项目笔记。")
        lane = HarnessLane(panel)
        request = SimpleNamespace(request_id="req:1", summary="写入 test.md", options=("allow", "deny"))
        lane._sync_approval_card(SimpleNamespace(pending_approvals=(request,)))
        _pump_deferred()
        card = lane._approval_card

        # 初始 info_label 应为默认值
        from pet.assistant.harness_lane import APPROVAL_SCOPE_FACT
        assert card.info_label.text() == APPROVAL_SCOPE_FACT

        # 设置来源
        card.note_origin("来自子任务 task:123")
        _pump_deferred()
        assert card.info_label.text() == "来自子任务 task:123"

        # 再次 show_request 不应覆盖来源（模拟卡片 reused）
        card.show_request(request)
        _pump_deferred()
        # 来源应被保留
        assert card.info_label.text() == "来自子任务 task:123"
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_approval_diff_is_in_card_layout_below_question_without_covering_shield(tmp_path):
    from types import SimpleNamespace

    from pet.assistant.harness_lane import HarnessLane

    panel, _, _ = _panel(tmp_path)
    try:
        panel.resize(940, 680)
        panel.show()
        panel._add_bubble("user", "处理项目笔记。")
        lane = HarnessLane(panel)
        # **真统一 diff**（`--- ` / `+++ ` / `@@` 三种行）才配叫「查看改动」：
        # 只有一行摘要的那种载荷本批已经从这块 96px 等宽灰框里请出去了。
        diff = "\n".join(["--- a/项目笔记.md", "+++ b/项目笔记.md", "@@ -1,80 +1,80 @@"]
                         + [f"+ 项目笔记第 {index} 行" for index in range(80)])
        request = SimpleNamespace(
            request_id="request:approval-diff", summary="写入 项目笔记.md",
            options=("allow", "deny"), raw={"diff": diff},
        )
        lane._sync_approval_card(SimpleNamespace(pending_approvals=(request,)))
        _pump_deferred()
        card = lane._approval_card
        # 摘要块挂在卡片自己的布局里（2026-11-21 起外面有一层带 16px 内距的行，
        # 所以不再是最顶层的 item；判据换成"确实是卡片的子控件、没有脱离布局"）。
        assert card._diff_display.parentWidget() is card
        assert card.isAncestorOf(card._diff_display)
        assert card.layout() is not None and card.layout().count() >= 5
        assert card._diff_display.isHidden()
        assert card.view_changes.text() == "查看改动", card.view_changes.text()
        collapsed_height = card.height()

        card.view_changes.click()
        _pump_deferred()
        assert card._diff_display.isVisible()
        assert card.view_changes.text() == "收起改动", card.view_changes.text()
        assert card.shield_icon.isVisible() and card.info_label.isVisible()
        assert card._diff_display.toPlainText() == diff
        assert card._diff_display.height() >= 96, card._diff_display.height()
        assert "monospace" in card._diff_display.styleSheet(), "真实 diff 必须用等宽字体"
        assert card._diff_display.geometry().top() >= card.question_label.geometry().bottom()
        assert card._diff_display.geometry().bottom() <= card.rect().bottom()
        assert not card._diff_display.geometry().intersects(card.shield_icon.geometry())
        assert card._diff_display.width() <= card.width()
        assert card._diff_display.height() <= 220
        card.view_changes.click()
        _pump_deferred()
        assert card._diff_display.isHidden()
        # 收起之后回到自己的 sizeHint：约束的是"没有残留高度"（旧的 96px 空框），
        # 比"和第一次量到的高度相等"更强，也不依赖测量时机。
        assert card.height() <= card.sizeHint().height() + 2, (
            card.height(), card.sizeHint().height())
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


@pytest.fixture
def approval_clipboard():
    from PySide6.QtWidgets import QApplication

    application = QApplication.instance()
    assert application.platformName() == "offscreen"
    clipboard = application.clipboard()
    clipboard.setText("synthetic clipboard sentinel")
    yield clipboard
    clipboard.clear()


@pytest.mark.parametrize(("field", "eol", "final_eol"), [
    ("diff", "\n", ""), ("patch", "\r\n", "\r\n"),
])
def test_approval_diff_selection_copies_the_original_patch(
        pending_approval, approval_clipboard, field, eol, final_eol):
    from types import SimpleNamespace

    from PySide6.QtWidgets import QApplication

    application = QApplication.instance()
    assert application.platformName() == "offscreen"
    card = pending_approval
    removed = "-\t旧🐟  "
    added = "+\t新🐟 " + "长行" * 200
    patch = eol.join([
        "--- a/notes.txt", "+++ b/notes.txt", "@@ -1,2 +1,2 @@", removed, added,
        r"\ No newline at end of file", " ",
    ]) + final_eol
    card.show_request(SimpleNamespace(
        request_id="request:patch", summary="写入 notes.txt", options=("allow", "deny"),
        raw={field: patch, "changeSummary": "并非补丁的摘要"},
    ))
    assert card.view_changes.text() == "查看改动"
    QTest.mouseClick(card.view_changes, Qt.MouseButton.LeftButton)
    _pump_deferred()
    view = card._diff_display
    window = card.window()
    window.activateWindow()
    QTest.mouseClick(view.viewport(), Qt.MouseButton.LeftButton)
    _pump_deferred()
    assert application.focusWidget() is view
    assert view.document().findBlockByNumber(4).layout().lineCount() > 1

    ctrl = Qt.KeyboardModifier.ControlModifier
    QTest.keyClick(view, Qt.Key.Key_A, ctrl)
    QTest.keyClick(view, Qt.Key.Key_C, ctrl)
    assert approval_clipboard.text() == patch

    cursor = view.textCursor()
    cursor.setPosition(view.document().findBlockByNumber(3).position())
    cursor.setPosition(view.document().findBlockByNumber(5).position(), cursor.MoveMode.KeepAnchor)
    view.setTextCursor(cursor)
    QTest.keyClick(view, Qt.Key.Key_C, ctrl)
    assert approval_clipboard.text() == removed + eol + added + eol


def test_a_summary_approval_never_inherits_the_previous_diff_mode(tmp_path, approval_clipboard):
    """真实 diff 之后跟一条只有 `changeSummary` 的审批：必须回到「详情」档。

    两处都要防：卡被换掉（lane 会为新 requestId 建新卡）与**同一张卡被复用**
    （`show_request` 换请求）。后者才是会继承旧模式的那条路——旧的 96px 固定高度
    留在控件上，一行摘要就会被塞进灰色空框里。
    """
    from types import SimpleNamespace

    from pet.assistant.harness_lane import HarnessLane

    panel, _, _ = _panel(tmp_path)
    real = ("--- a/项目笔记.md\n+++ b/项目笔记.md\n@@ -1,2 +1,3 @@\n"
            "+ 补充三条待办\n 原有内容\n")
    summary_raw = {"changeSummary": "项目笔记.md：补充三条待办"}
    try:
        panel.resize(940, 680)
        panel.show()
        panel._add_bubble("user", "处理项目笔记。")
        lane = HarnessLane(panel)
        lane._sync_approval_card(SimpleNamespace(pending_approvals=(SimpleNamespace(
            request_id="request:diff", summary="写入 项目笔记.md",
            options=("allow", "deny"), raw={"diff": real}),)))
        _pump_deferred()
        first = lane._approval_card
        first.view_changes.click()
        _pump_deferred()
        assert first.view_changes.text() == "收起改动"
        assert first._diff_display.height() >= 96, first._diff_display.height()

        lane._sync_approval_card(SimpleNamespace(pending_approvals=(SimpleNamespace(
            request_id="request:summary", summary="写入 项目笔记.md",
            options=("allow", "deny"), raw=summary_raw),)))
        _pump_deferred()
        second = lane._approval_card
        assert second is not None and second.request_id() == "request:summary"
        assert not second.view_changes.isVisible(), "一行摘要不再用『查看详情』按钮"
        assert second._diff_display.isVisible(), "一行摘要预览应默认展示"
        shown = second._diff_display.toPlainText()
        assert "仅操作摘要" in shown and "项目笔记.md：补充三条待办" in shown, shown
        assert second._diff_display.height() <= 56, second._diff_display.height()
        assert "monospace" not in second._diff_display.styleSheet()

        # 同一张卡被复用：上一条的 diff 模式不许留在这块控件上
        second.show_request(SimpleNamespace(
            request_id="request:diff-again", summary="写入 项目笔记.md",
            options=("allow", "deny"), raw={"diff": real}))
        second._diff_display.setVisible(False)
        assert second.view_changes.text() == "查看改动", second.view_changes.text()
        second.view_changes.click()
        _pump_deferred()
        assert second._diff_display.height() >= 96, second._diff_display.height()
        assert "monospace" in second._diff_display.styleSheet()
        second._diff_display.setVisible(False)
        second.show_request(SimpleNamespace(
            request_id="request:summary-again", summary="写入 项目笔记.md",
            options=("allow", "deny"), raw=summary_raw))
        assert not second.view_changes.isVisible(), "一行摘要不再用『查看详情』按钮"
        assert second._diff_display.isVisible(), "一行摘要预览应默认展示"
        assert second._diff_display.height() <= 56, second._diff_display.height()
        assert "monospace" not in second._diff_display.styleSheet()
        from PySide6.QtWidgets import QApplication

        application = QApplication.instance()
        assert application.platformName() == "offscreen"
        view = second._diff_display
        panel.activateWindow()
        QTest.mouseClick(view.viewport(), Qt.MouseButton.LeftButton)
        _pump_deferred()
        assert application.focusWidget() is view
        ctrl = Qt.KeyboardModifier.ControlModifier
        QTest.keyClick(view, Qt.Key.Key_A, ctrl)
        QTest.keyClick(view, Qt.Key.Key_C, ctrl)
        assert approval_clipboard.text() == shown
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_format_question_various_operations():
    """测试 _format_question 对不同操作生成自然问句，不能把所有 .md 都说成写入。"""
    from types import SimpleNamespace
    from pet.assistant.harness_lane import APPROVAL_ALLOW_TEXT, ApprovalCard

    card = ApprovalCard()

    # 写 .md：保留写入
    assert card._format_question("写入 项目笔记.md") == "允许肥鱼写入「项目笔记.md」吗？"
    card.show_request(SimpleNamespace(
        request_id="req:write-md",
        summary="fs.write: fs.write on C:/work/README.md",
        raw={"toolName": "fs.write", "normalizedTarget": "C:/work/README.md"},
        options=("allow", "deny"),
    ))
    assert "写入" in card.question_label.text() and "README.md" in card.question_label.text()
    assert card.allow_button.text() == APPROVAL_ALLOW_TEXT

    # 读 .md：必须是读取，绝不能写成「写入」
    # 回归（本轮修复）：上一条卡面还停着 `fs.write` 的 raw，裸摘要**不得继承**它——
    # 没给 raw 时动作只能由这一句摘要自己说，否则「读取 项目笔记.md」被说成写入。
    assert card._request_raw.get("toolName") == "fs.write"  # 前提：上一条 raw 还在
    assert card._format_question("读取 项目笔记.md") == "允许肥鱼读取「项目笔记.md」吗？"
    assert "读取" in card._format_question("读取 项目笔记.md")
    assert "写入" not in card._format_question("读取 项目笔记.md")
    # 反方向同样不许过度收紧：同一状态下写摘要仍然说写入
    assert "写入" in card._format_question("写入 未命名.md")
    card.show_request(SimpleNamespace(
        request_id="req:read-md",
        summary="fs.read: fs.read on C:/work/README.md",
        raw={"toolName": "fs.read", "normalizedTarget": "C:/work/README.md"},
        options=("allow", "deny"),
    ))
    assert "读取" in card.question_label.text() and "写入" not in card.question_label.text()
    assert card.allow_button.text() == APPROVAL_ALLOW_TEXT

    # 执行含 .md 参数的命令：必须是执行，绝不能写成「写入」
    assert "执行" in card._format_question("exec.run: exec.run on pandoc README.md")
    assert "写入" not in card._format_question("exec.run: exec.run on pandoc README.md")
    card.show_request(SimpleNamespace(
        request_id="req:exec-md",
        summary="exec.run: exec.run on pandoc README.md",
        raw={"toolName": "exec.run", "normalizedTarget": "pandoc README.md"},
        options=("allow", "deny"),
    ))
    assert "执行" in card.question_label.text() and "写入" not in card.question_label.text()
    assert card.allow_button.text() == APPROVAL_ALLOW_TEXT

    # 非 .md 操作：直接整合摘要，保留实际动作
    assert card._format_question('写入 "main.py"') == '允许肥鱼写入 "main.py"吗？'
    assert card._format_question("执行 npm install") == "允许肥鱼执行 npm install吗？"
    assert card._format_question("读取文件列表") == "允许肥鱼读取文件列表吗？"
    assert card._format_question("创建新文件夹") == "允许肥鱼创建新文件夹吗？"
    assert card._format_question("修改配置") == "允许肥鱼修改配置吗？"
    card.deleteLater()


def test_projected_approval_carries_raw_and_shows_honest_summary_when_no_diff(tmp_path):
    """普通投影审批必须把 raw（toolName/normalizedTarget/summary）传下去；无 diff 时诚实展示**一行**摘要。

    「诚实」有两个方向：一句摘要不许冒充完整改动（不出现 `---`/`+++`、不叫「查看改动」、
    不占 96px 等宽灰框），也不许让用户读一份多行的说明书（那是卡面变说明书的老毛病）。
    """
    from pet.assistant import harness_projection as proj
    from pet.assistant.harness_lane import APPROVAL_ALLOW_TEXT, HarnessLane
    from tests.test_harness_projection import IDENTITY, durable, tool_call, transition

    p = proj.HarnessProjection()
    p.apply(tool_call(1, "operation:o1", name="fs.read", effect="read", target="C:/work/notes.md"))
    p.apply(transition(2, "operation:o1", "authorized", from_state="intent"))
    p.apply(durable("permission_decision", {
        "requestId": "request:perm-md",
        "decision": "ask",
        "decisionReason": "config_ask",
        "ruleSource": "policy_config",
        "permissionRevision": 1,
        "hardGuard": {"evaluated": True, "verdict": "ask", "ruleIds": []},
        "targetBinding": {
            "normalizedTarget": "C:/work/notes.md",
            "toolImplementationVersion": "1.0.0",
            "operationId": "operation:o1",
        },
    }, 3))
    p.apply({"jsonrpc": "2.0", "method": "approval.request", "params": {
        "identity": dict(IDENTITY, operationId="operation:o1"),
        "requestId": "request:perm-md",
        "operationId": "operation:o1",
        "approvalRevision": 1,
        "expiresAt": "2026-02-01T10:05:00Z",
        "targetDigest": "sha256:" + "c" * 64,
        "summary": "fs.read: fs.read on C:/work/notes.md",
        "options": ["allow", "deny"],
        "notificationId": "notification:n1",
    }})
    view = p.snapshot()
    assert len(view.pending_approvals) == 1
    pending = view.pending_approvals[0]
    assert pending.raw.get("toolName") == "fs.read"
    assert pending.raw.get("normalizedTarget") == "C:/work/notes.md"
    assert "fs.read" in pending.raw.get("summary", "")

    panel, _, _ = _panel(tmp_path)
    try:
        panel.resize(940, 680)
        panel.show()
        lane = HarnessLane(panel)
        lane._sync_approval_card(view)
        _pump_deferred()
        card = lane._approval_card
        assert card is not None
        assert "读取" in card.question_label.text() and "写入" not in card.question_label.text()
        assert card.allow_button.text() == APPROVAL_ALLOW_TEXT
        assert not card.view_changes.isVisible(), "一行摘要不再用『查看详情』按钮"
        assert card._diff_display.isVisible(), "一行摘要预览默认展示"
        shown = card._diff_display.toPlainText()
        assert "仅操作摘要" in shown, shown
        assert "C:/work/notes.md" in shown, shown
        # 不伪装成 diff：没有假 header，也不是多行说明书
        assert "--- " not in shown and "+++ " not in shown and "@@" not in shown, shown
        assert "\n" not in shown, f"一行摘要被排成了多行说明书：{shown!r}"
        # 灰色框按内容收紧，字体是常规 UI 字体（等宽 = 让人以为是代码 diff）
        assert card._diff_display.height() <= 56, card._diff_display.height()
        assert "monospace" not in card._diff_display.styleSheet(), (
            "一行摘要不许用等宽代码字体")
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()
