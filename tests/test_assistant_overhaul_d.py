"""决策坞与独立聊天问题卡的显示、键盘和回执。"""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from PySide6.QtCore import QPoint, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QPushButton

from pet.assistant import write_confirm as wc
from pet.assistant.decision_dock import MIN_MESSAGE_AREA, SWITCHER_OBJECT
from pet.chat import question_card as qc
from pet.harness_client.client import question_from_notification
from tests.assistant_qt_support import wait_for_qt
from tests.test_assistant_decision_priority import (
    _lane, _pump_deferred, _question_request, _shell, _three_live, app,
)

SIZES = [(860, 580), (940, 680), (1440, 900)]
LONG = tuple(f"方案 {i}：" + "核对项目名称和日期，保留原始目录结构。" * 6 for i in range(1, 6))


@pytest.fixture
def panel(tmp_path):
    window, _, _ = _shell(tmp_path, *SIZES[0])
    yield window
    window.close()
    window.deleteLater()
    _pump_deferred()


def question(lane, name, options=(), default="", **extra):
    params = dict(_question_request().raw, questionId=name, question=f"{name} 用哪种方式整理？",
                  options=list(options), defaultAnswer=default, questionRevision=3, **extra)
    lane.on_question(question_from_notification(params))
    app.processEvents()
    return lane.question_surface().card(name)


def test_same_slot_folds_by_card_and_promotes_after_receipt(panel):
    dock = panel.decision_dock
    lane = _lane(panel)
    sent = []
    lane._send_question = lambda method, params: sent.append((method, params))
    first, second = [question(lane, name, ("归档",)) for name in ("A", "B")]
    switch = dock.findChild(QPushButton, SWITCHER_OBJECT)
    assert first.isVisible() and not second.isVisible() and switch.isVisible()
    assert dock.pending_count() == 2 and dock.live_keys() == ("harness-question",)
    switch.click()
    assert not first.isVisible() and second.isVisible() and not sent
    second.findChild(QPushButton, qc.OPTION_OBJECT).click()
    assert wait_for_qt(lambda: bool(sent), 5), "答复回执没有发出"
    assert sent == [(qc.METHOD_RESPOND, second.prompt.respond_params("归档"))]
    assert first.isVisible() and not second.isVisible() and not switch.isVisible()
    first.conclude(qc.STATUS_EXPIRED)
    app.processEvents()
    assert first.isVisible() and second.isVisible() and not dock.pending_count()
    assert second.answer_text() == "归档"


def test_switch_focus_and_write_deny(panel):
    lane, approval, card, strip = _three_live(panel)
    assert approval.deny_button.hasFocus()
    dock = panel.decision_dock
    switch = dock.findChild(QPushButton, SWITCHER_OBJECT)
    receipts = []
    strip.settled.connect(lambda *args: receipts.append(args))
    switch.setFocus()
    for target in ("harness-question", "write-confirm"):
        QTest.keyClick(switch, Qt.Key.Key_Space)
        app.processEvents()
        assert dock.expanded_key() == target and dock.pending_count() == 3
        assert not receipts and not approval.is_resolved() and card.can_answer
    assert strip.cancel_button.hasFocus()
    QTest.keyClick(strip.cancel_button, Qt.Key.Key_Escape)
    assert receipts == [(False, "escape")]
    assert dock.expanded_key() == "approval" and not panel.has_write_confirm()
    lane._drop_approval_card()
    lane._drop_question_cards()
    assert dock.is_empty() and dock.isHidden() and dock.height() == 0


@pytest.mark.parametrize("size", SIZES)
@pytest.mark.parametrize("legacy", [True, False])
def test_long_options_scroll_without_squeezing_messages(panel, legacy, size):
    panel.resize(*size)
    dock = panel.decision_dock
    answers = []
    if legacy:
        card = panel._ensure_ask_card()
        card.show_question(SimpleNamespace(request_id="ask:1", question="如何整理？", options=LONG))
        buttons = card.option_buttons
    else:
        card = question(_lane(panel), "A", LONG, LONG[0])
        buttons = card.findChildren(QPushButton, qc.OPTION_OBJECT)
    card.answered.connect(lambda *args: answers.append(args[-1]))
    _pump_deferred()
    scroll = dock.scroll_area()
    assert (panel.width(), panel.height()) == size
    assert scroll.horizontalScrollBar().maximum() == 0
    if size[0] == 860 or card.height() > scroll.viewport().height():
        assert scroll.verticalScrollBar().maximum() > 0
    else:
        assert scroll.verticalScrollBar().maximum() == 0
    assert panel.conversation_stack.height() >= MIN_MESSAGE_AREA
    assert card.height() >= card.minimumSizeHint().height()
    for raw, button in zip(LONG, buttons, strict=True):
        assert button.text().replace("\n", "") == raw
        assert button.property("optionText") == raw
        assert button.height() >= len(button.text().splitlines()) * button.fontMetrics().lineSpacing()
        for line in button.text().splitlines():
            inner = button.width() - 2 * (qc.STACKED_PAD_X + qc.STACKED_BORDER)
            assert button.fontMetrics().horizontalAdvance(line) <= inner + 1
    last = buttons[-1]
    last.setFocus(Qt.FocusReason.TabFocusReason)
    app.processEvents()
    top = last.mapTo(scroll.viewport(), QPoint()).y()
    assert 0 <= top <= scroll.viewport().height() - last.height()
    QTest.keyClick(last, Qt.Key.Key_Space)
    assert answers == [LONG[-1]]


@pytest.mark.parametrize("key,reason", [(Qt.Key.Key_Return, "enter"), (Qt.Key.Key_Enter, "enter"),
                                         (Qt.Key.Key_Escape, "escape")])
def test_write_defaults_to_deny_and_empty_dock_collapses_immediately(panel, key, reason):
    receipts = []
    strip = wc.mount(panel, wc.write_confirm_copy("create", path="项目/笔记.md"), wc.ALLOW_TEXT,
                     lambda *args: receipts.append(args), pytest.fail)
    app.processEvents()
    assert strip.cancel_button.hasFocus()
    QTest.keyClick(strip.cancel_button, key)
    assert receipts == [(False, reason)]
    assert panel.decision_dock.height() == 0 and panel.decision_dock.is_empty()


def test_cancelled_pointer_gesture_cannot_arm_a_future_write(panel):
    receipts = []
    strip = wc.mount(panel, wc.write_confirm_copy("overwrite", path="项目/笔记.md"), wc.ALLOW_TEXT,
                     lambda *args: receipts.append(args), pytest.fail)
    app.processEvents()
    allow = strip.confirm_button
    QTest.mousePress(allow, Qt.MouseButton.LeftButton)
    QTest.mouseRelease(allow, Qt.MouseButton.LeftButton, pos=QPoint(-5, -5))
    allow.click()
    assert receipts == [] and strip.is_open()
    QTest.mouseClick(allow, Qt.MouseButton.LeftButton)
    assert receipts == [(True, "allowed")]


@pytest.mark.parametrize("late", [False, True])
def test_composer_receipt_keeps_late_text(panel, late):
    lane = panel._harness_lane = _lane(panel)
    sent = []

    def respond(method, params):
        sent.append((method, params))
        return SimpleNamespace(resolved=True, late=late)

    lane._send_question = respond
    card = question(lane, "A", ("按时间",))
    text = "按负责人分组，再按日期排"
    panel.set_input_text(text)
    panel.send_message()
    assert wait_for_qt(lambda: not card.is_pending, 5), "答复回执没有落卡"
    assert sent == [(qc.METHOD_RESPOND, card.prompt.respond_params(text))]
    assert card.status == (qc.STATUS_EXPIRED if late else qc.STATUS_ANSWERED)
    assert card.answer_text() == ("" if late else text)
    assert panel.input_text() == (text if late else "")
    assert "默认" not in card.hint_text()


def test_standalone_chat_keeps_unicode_and_disabled_receipts():
    sent = []
    host = qc.QuestionCardHost(lambda method, params: sent.append((method, params)))
    raw = "资料📚" * 30 + "\nR&D 目录"
    card = host.card_for(dict(_question_request().raw, options=[raw], defaultAnswer=""))
    try:
        card.resize(330, 400)
        card.show()
        app.processEvents()
        button = card.findChild(QPushButton, qc.OPTION_OBJECT)
        assert button.text().replace("\n", "").replace("&&", "&") == raw.replace("\n", "")
        assert button.shortcut().isEmpty()
        assert button.height() >= button.text().count("\n") * button.fontMetrics().lineSpacing() + 12
        assert "输入框" in card.hint_text()
        QTest.keyClick(button, Qt.Key.Key_Space)
        button.click()
        assert sent == [(qc.METHOD_RESPOND, card.prompt.respond_params(raw))]
        assert card.answer_text() == raw and not button.isEnabled()
    finally:
        card.deleteLater()
        _pump_deferred()


def test_switch_only_changes_display_and_names_the_composer_target(panel):
    lane = panel._harness_lane = _lane(panel)
    sent = []
    lane._send_question = lambda method, params: sent.append(params)
    first = question(lane, "项目甲")
    second = question(lane, "项目乙")
    panel.decision_dock.findChild(QPushButton, SWITCHER_OBJECT).click()
    assert second.isVisible() and not sent
    assert "输入框仍回答第一问" in second.hint_text()
    panel.set_input_text("按时间")
    panel.send_message()
    assert wait_for_qt(lambda: bool(sent), 5), "答复回执没有发出"
    assert sent == [first.prompt.respond_params("按时间")]
    assert second.can_answer and "第一问" not in second.hint_text()


@pytest.mark.parametrize("key", [Qt.Key.Key_Space, Qt.Key.Key_Return, Qt.Key.Key_Enter])
def test_explicit_tab_then_allow_is_one_receipt(panel, key):
    receipts = []
    strip = wc.mount(panel, wc.write_confirm_copy("overwrite", path="项目/笔记.md"), wc.ALLOW_TEXT,
                     lambda *args: receipts.append(args), pytest.fail)
    app.processEvents()
    QTest.keyClick(strip.cancel_button, Qt.Key.Key_Tab)
    assert strip.confirm_button.hasFocus() and not receipts
    QTest.keyClick(strip.confirm_button, key)
    assert receipts == [(True, "allowed")] and panel.decision_dock.is_empty()
