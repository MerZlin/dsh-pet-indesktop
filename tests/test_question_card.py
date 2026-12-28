# -*- coding: utf-8 -*-
"""W16-D5B：Harness 提问卡（`question.request` → 卡 → `question.respond`）。

这一份钉的是**卡的合同**，不是像素：

① 一问一张卡：同一个 `questionId` 重投（重连后服务端就是这么重投的）拿到的是**同一张**
   卡，而不是第二张——否则同一句话会被问两遍；
② 答复带**全身份**：session/branch/turn/operation/request 和 `questionRevision` 都取自
   这张卡，不拿当前窗口的回合去猜（两宠同时问时猜错就是把答案给了别人）；
③ 话原样送回去：不裁、不改写成"同意"；
④ 收口之后不能再答：留一个还能点的按钮等于让用户对一轮已经结束的回合说话；
⑤ 发不出去就**不**把卡写成已答：连接断了与"答完了"是两件事。
"""
from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402


IDENTITY = {
    "profileId": "profile:local",
    "sessionId": "session:questions",
    "branchId": "branch:main",
    "turnId": "turn:ask-1-1",
    "operationId": "operation:ask-1-1-1",
    "requestId": "request:perm-ask-1-1-1",
}


def notification(**overrides):
    params = {
        "questionId": "question:ask-1-1-1",
        "questionRevision": 1,
        "identity": dict(IDENTITY),
        "question": "界面用深色还是浅色？",
        "options": ["深色", "浅色"],
        "defaultAnswer": "先按深色做",
        "expiresAt": "2026-11-16T01:00:00.000Z",
        "operationId": "operation:ask-1-1-1",
        "requestId": "request:perm-ask-1-1-1",
    }
    params.update(overrides)
    return params


@pytest.fixture()
def app():
    """一块离屏的 QApplication（Qt 控件只能在有应用实例时构造）。"""
    from PySide6.QtWidgets import QApplication

    return QApplication.instance() or QApplication([])


def _late_result():
    from types import SimpleNamespace

    return SimpleNamespace(resolved=False, late=True)


def _question_result(resolved, late):
    from pet.harness_client import QuestionResult

    return QuestionResult(
        question_id="question:ask-1-1-1",
        question_revision=1,
        resolved=resolved,
        late=late,
        answered_at="2026-11-16T01:00:00.000Z",
    )


# --------------------------------------------- 长选项在窄宽下改成整宽竖排（响应式）
#: ops5.5 复核 + 本批窄窗复核：860 档下 30 个汉字的选项宽度只剩 170px（文字 378px），
#: 右端那一行塞不下；elide/缩字号不是解法，要么整宽竖排，要么顶破窗口。
LONG_OPTION = "按截止时间从近到远排列，并且把已经过期的条目单独放一份清单交给同事"
SHORT = ("report.md", "季度报告.md")


def _placements(card):
    """每个选项的 (x, y, 宽度)，按内核给的顺序。"""
    return [(button.mapTo(card, button.rect().topLeft()).x(),
             button.mapTo(card, button.rect().topLeft()).y(),
             button.width()) for button in card._options]


def test_the_state_row_states_the_preset_answer_and_the_deadline():
    """状态行与卡不许各说一套：已知默认就写出来，期限用这一问自己声明的那一份。"""
    from pet.assistant import state_row

    shown, tip = state_row.waiting_answer_state(120, "浅色")
    # 状态行那格窄：可见文字要短（默认答案原文进提示，卡片上也照留）。
    assert "120" in shown and "浅色" not in shown, shown
    assert len(shown) <= 18, shown
    assert "浅色" in tip, tip
    # 没有默认时逐字等于旧串（不编期限、不编答案）
    assert state_row.waiting_answer_state(120) == (
        "等你回答 · 最多 120 秒", state_row.WAITING_ANSWER_TOOLTIP)
    assert state_row.waiting_answer_state(None)[0] == "等你回答"
    assert state_row.waiting_answer_state(None, "浅色")[0] == "等你回答 · 按默认继续"
