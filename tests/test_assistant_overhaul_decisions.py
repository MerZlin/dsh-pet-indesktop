# -*- coding: utf-8 -*-
"""UI 专项 D 批次：审批、提问与写确认决策面的紧凑渐进披露。"""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from PySide6.QtCore import QPoint, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QPushButton

from pet.assistant import ask_card as ask_mod
from pet.assistant import harness_lane as lane_mod
from pet.assistant import write_confirm as wc
from pet.assistant.decision_dock import (
    MIN_MESSAGE_AREA,
    SWITCHER_OBJECT,
    decision_budget,
)
from pet.chat import question_card as qc
from pet.harness_client.client import question_from_notification
from tests.assistant_qt_support import wait_for_qt
from tests.test_assistant_decision_priority import (
    _lane,
    _pump_deferred,
    _question_request,
    _shell,
    _three_live,
    app,
)

SIZES = [(860, 580), (940, 680), (1440, 900)]
LONG = tuple(
    f"方案 {i}：" + "核对项目名称和日期，保留原始目录结构。" * 6
    for i in range(1, 6)
)
TARGET = "D:/workspace/资料  备份/" + "long-unbroken-folder-" * 6 + "报告/card-allow.txt"
DIFF = "\n".join(
    ["--- a/card-allow.txt", "+++ b/card-allow.txt", "@@ -1,40 +1,41 @@"]
    + [f"+ 第 {i} 行：替换后的内容" for i in range(1, 41)]
)


def approval_view(*, request_id="request:allow", options=("allow", "deny"),
                  summary=None, target=TARGET, child="", **raw_fields):
    summary = summary if summary is not None else f"fs.write: fs.write on {target}"
    raw = {"toolName": "fs.write", "normalizedTarget": target, "summary": summary}
    raw.update(raw_fields)
    request = SimpleNamespace(
        request_id=request_id, summary=summary, options=options,
        child_task=child, raw=raw,
    )
    return SimpleNamespace(pending_approvals=(request,))


def mount_approval(panel, view):
    lane = _lane(panel)
    lane._sync_approval_card(view)
    _pump_deferred()
    return lane, lane._approval_card


def ask_request(question_id="question:one", *, question="如何整理？", options=LONG,
                default=""):
    params = dict(
        _question_request().raw,
        questionId=question_id,
        question=question,
        options=list(options),
        defaultAnswer=default,
        questionRevision=3,
    )
    return question_from_notification(params)


def visible_text(card) -> str:
    labels = [label.text() for label in card.findChildren(type(card.hint_label))
              if label.isVisible()]
    edits = [edit.toPlainText() for edit in card.findChildren(
        type(card.original_display)) if edit.isVisible()]
    return "\n".join(labels + edits)


@pytest.fixture
def panel(tmp_path):
    window, _, _ = _shell(tmp_path, *SIZES[0])
    yield window
    window.close()
    window.deleteLater()
    _pump_deferred()


def test_ask_card_receipt_compacts_and_restores_on_next_question():
    card = ask_mod.AskUserCard()
    try:
        question = SimpleNamespace(
            request_id="ask:1", question="按哪种方式整理？", options=LONG, timeout_s=60)
        card.resize(720, 400)
        card.show()
        assert card.show_question(question) is True
        app.processEvents()
        assert card.options_box.isVisibleTo(card) and card.skip_button.isVisibleTo(card)
        waiting_height = card.sizeHint().height()
        assert waiting_height > 160, "长选项应在等待时占据自然高度"

        assert card.resolve(ask_mod.KIND_ANSWERED, "你答：方案 2") is True
        app.processEvents()
        assert card.is_resolved()
        assert "你答：方案 2" in card.hint_label.text()
        assert all(not button.isEnabled() for button in card.option_buttons)
        assert not card.options_box.isVisibleTo(card), "收尾后选项不该继续占着决策区"
        assert not card.skip_button.isVisibleTo(card), "收尾后次动作不该继续占着决策区"
        assert card.sizeHint().height() < waiting_height
        for option in LONG:
            assert option in card.text(), "紧凑回执仍要保留选项原文"

        assert card.show_question(SimpleNamespace(
            request_id="ask:2", question="下一问？", options=("甲", "乙"), timeout_s=60)) is True
        app.processEvents()
        assert not card.is_resolved()
        assert card.options_box.isVisibleTo(card) and card.skip_button.isVisibleTo(card)
        assert [button.property("optionText") for button in card.option_buttons] == ["甲", "乙"]
        assert all(button.isEnabled() for button in card.option_buttons)
    finally:
        card.close()
        card.deleteLater()
        _pump_deferred()


@pytest.mark.parametrize("size", SIZES)
def test_multi_request_single_card_switching_keeps_message_area_and_natural_height(
        panel, size):
    panel.resize(*size)
    panel._add_bubble("user", "请更新项目报告。")
    _pump_deferred()
    lane, approval = mount_approval(panel, approval_view(diff=DIFF))
    lane.on_question(ask_request("question:A", options=LONG, default=LONG[1]))
    app.processEvents()
    question = lane.question_surface().card("question:A")
    strip = wc.mount(
        panel,
        wc.write_confirm_copy("overwrite", tier="confirm", path="笔记/归档清单.md"),
        wc.ALLOW_TEXT,
        lambda *args: None,
        lambda *args: None,
    )
    _pump_deferred()

    dock = panel.decision_dock
    switch = dock.findChild(QPushButton, SWITCHER_OBJECT)
    assert dock.live_keys() == ("approval", "harness-question", "write-confirm")
    assert dock.pending_count() == 3 and dock.expanded_key() == "approval"
    assert approval.isVisible() and not question.isVisible() and not strip.isVisible()
    assert not switch.isHidden() and "还有 2 项待处理" in switch.text()

    for target, focused in [("harness-question", None), ("write-confirm", "cancel"),
                            ("approval", "deny")]:
        switch.setFocus()
        QTest.keyClick(switch, Qt.Key.Key_Space)
        app.processEvents()
        _pump_deferred()
        assert dock.expanded_key() == target
        assert dock.pending_count() == 3
        if focused == "cancel":
            assert strip.cancel_button.hasFocus()
        elif focused == "deny":
            assert approval.deny_button.hasFocus()
        current = {"approval": approval, "harness-question": question,
                   "write-confirm": strip}[target]
        assert current.height() >= current.minimumSizeHint().height(), (
            "卡片不许为了窄窗被压扁", target)

    scroll = dock.scroll_area()
    assert scroll.horizontalScrollBar().maximum() == 0
    assert panel.conversation_stack.height() >= MIN_MESSAGE_AREA
    assert decision_budget(panel.conversation_page.height(),
                           panel.composer.height()) >= 0
    assert dock.height() <= scroll.viewport().height() + 2

    lane._drop_approval_card()
    lane._drop_question_cards()
    strip.cancel()
    _pump_deferred()
    assert dock.is_empty() and dock.isHidden() and dock.height() == 0


def test_approval_reads_object_and_scope_first_then_expands_original_and_diff(panel):
    panel.resize(860, 580)
    _lane_obj, card = mount_approval(
        panel,
        approval_view(diff=DIFF, changeSummary="替换第一行"),
    )
    assert "写入「card-allow.txt」" in card.question_text()
    shown = visible_text(card)
    assert TARGET in shown and shown.count(TARGET) == 1
    assert lane_mod.APPROVAL_SCOPE_FACT in shown
    assert "仅操作摘要" not in shown
    assert card.original_display.isHidden() and card._diff_display.isHidden()
    assert not card.is_resolved()
    assert card.deny_button.hasFocus()

    card.view_original.click()
    _pump_deferred()
    assert card.original_display.isVisibleTo(card)
    assert TARGET in card.original_display.toPlainText()
    assert card.original_display.isReadOnly()
    assert card.original_display.createMimeDataFromSelection() is not None
    card.view_original.click()
    _pump_deferred()
    assert card.original_display.isHidden()

    card.view_changes.setFocus()
    card.view_changes.click()
    _pump_deferred()
    assert card._diff_display.isVisibleTo(card)
    assert card._diff_display.toPlainText() == DIFF
    assert "monospace" in card._diff_display.styleSheet()
    assert card._diff_display.height() <= lane_mod.APPROVAL_DIFF_MAX_HEIGHT
    viewport = panel.decision_dock.scroll_area().viewport()
    assert wait_for_qt(
        lambda: card._diff_display.mapTo(viewport, QPoint(0, 0)).y() >= -2, 2.0), (
        "展开差异应从内容起点可读，而不是停在卡片底部")
    card.view_changes.click()
    _pump_deferred()
    assert card._diff_display.isHidden()


def test_summary_only_approval_is_honest_and_has_no_diff_button(panel):
    _lane_obj, card = mount_approval(
        panel,
        approval_view(changeSummary="项目笔记.md：补充三条待办"),
    )
    shown = visible_text(card)
    assert "仅操作摘要" in shown and "补充三条待办" in shown
    assert not card.view_changes.isVisible()
    assert card._diff_display.isVisibleTo(card)
    assert card._diff_display.height() <= lane_mod.APPROVAL_SUMMARY_MAX_HEIGHT
    assert "monospace" not in card._diff_display.styleSheet()


@pytest.mark.parametrize("gesture", ["allow", "deny", "escape"])
def test_approval_gesture_emits_one_receipt_and_keeps_it_in_place(panel, gesture):
    from tests.test_assistant_harness_w2_ui2a import _ApprovalTurn

    lane, card = mount_approval(panel, approval_view())
    turn = _ApprovalTurn(None)
    lane.turn = turn
    answered = []
    card.answered.connect(lambda *args: answered.append(args))

    if gesture == "escape":
        QTest.keyClick(card.deny_button, Qt.Key.Key_Escape)
    elif gesture == "allow":
        card.allow_button.click()
    else:
        card.deny_button.click()
        assert turn.calls == [], "拒绝的二次确认期间不应外发"
        assert not card.is_resolved()
        card.deny_button.click()
    _pump_deferred()

    decision = "allow" if gesture == "allow" else "deny"
    assert answered == [("request:allow", decision)]
    assert turn.calls == [("request:allow", decision)]
    assert card.is_resolved() and card.isVisibleTo(panel)
    assert not card.allow_button.isVisible() and not card.deny_button.isVisible()
    assert ("已允许" if decision == "allow" else "已拒绝") in card.hint_text()
    assert card.hint_label.isVisibleTo(card)
    assert panel.decision_dock.live_keys() == ()
    # 同一张卡再点不会再发出第二次回执
    before = len(answered)
    card.allow_button.click()
    card.deny_button.click()
    assert len(answered) == before and len(turn.calls) == 1


def test_write_confirm_default_focus_and_one_receipt_for_deny_and_explicit_allow(panel):
    for gesture, key in [("deny", Qt.Key.Key_Escape), ("allow", Qt.Key.Key_Space),
                         ("allow", Qt.Key.Key_Return)]:
        receipts = []
        strip = wc.mount(
            panel,
            wc.write_confirm_copy("create", tier="confirm", path="笔记/归档清单.md"),
            wc.ALLOW_TEXT,
            lambda allow, reason, _r=receipts: _r.append((bool(allow), str(reason))),
            lambda reason, _r=receipts: _r.append(("dismissed", str(reason))),
        )
        app.processEvents()
        assert strip.cancel_button.hasFocus(), "写确认必须默认聚焦安全侧"
        assert strip.confirm_button.isDefault() is False
        if gesture == "deny":
            QTest.keyClick(strip.cancel_button, key)
        else:
            QTest.keyClick(strip.cancel_button, Qt.Key.Key_Tab)
            assert strip.confirm_button.hasFocus()
            QTest.keyClick(strip.confirm_button, key)
        _pump_deferred()
        assert receipts == [((gesture == "allow"), "allowed" if gesture == "allow"
                             else "escape")], receipts
        assert panel.decision_dock.is_empty()
        assert not panel.decision_dock.isVisible()
        assert len(receipts) == 1


@pytest.mark.parametrize("size", SIZES)
def test_question_long_options_keep_original_text_and_scroll_inside_dock(panel, size):
    panel.resize(*size)
    panel._add_bubble("user", "请整理资料。")
    lane = _lane(panel)
    sent = []
    lane._send_question = lambda method, params: (sent.append((method, params))
                                                 or SimpleNamespace(resolved=True))
    lane.on_question(ask_request("question:long", options=LONG, default=LONG[0]))
    app.processEvents()
    card = lane.question_surface().card("question:long")
    _pump_deferred()
    dock = panel.decision_dock
    scroll = dock.scroll_area()
    assert scroll.horizontalScrollBar().maximum() == 0
    assert panel.conversation_stack.height() >= MIN_MESSAGE_AREA
    buttons = card.findChildren(QPushButton, qc.OPTION_OBJECT)
    assert len(buttons) == len(LONG)
    for raw, button in zip(LONG, buttons, strict=True):
        assert button.text().replace("\n", "") == raw
        assert button.property("optionText") == raw
        assert button.height() >= len(button.text().splitlines()) * button.fontMetrics().lineSpacing()
    last = buttons[-1]
    last.setFocus(Qt.FocusReason.TabFocusReason)
    _pump_deferred()
    viewport = scroll.viewport()
    top = last.mapTo(viewport, QPoint(0, 0)).y()
    assert 0 <= top <= viewport.height() - last.height()
    QTest.keyClick(last, Qt.Key.Key_Space)
    assert wait_for_qt(lambda: bool(sent), 5), "答复回执没有发出"
    assert len(sent) == 1
    assert sent[0] == (qc.METHOD_RESPOND, card.prompt.respond_params(LONG[-1]))
    _pump_deferred()
    assert card.status == qc.STATUS_ANSWERED
    assert card.answer_text() == LONG[-1]
