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
from tests.test_assistant_decision_priority import _lane, _pump_deferred, _question_request, _three_live, app

SIZES = [(860, 580), (940, 680), (1440, 900)]
LONG = tuple(f"方案 {i}：" + "核对项目名称和日期，保留原始目录结构。" * 6 for i in range(1, 6))


def question(lane, name, options=(), default="", **extra):
    params = dict(_question_request().raw, questionId=name, question=f"{name} 用哪种方式整理？",
                  options=list(options), defaultAnswer=default, questionRevision=3, **extra)
    lane.on_question(question_from_notification(params))
    app.processEvents()
    return lane.question_surface().card(name)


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
