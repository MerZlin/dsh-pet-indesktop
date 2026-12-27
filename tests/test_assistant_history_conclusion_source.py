# -*- coding: utf-8 -*-
"""历史气泡的**可见结论行**与配色档同源：已交付、只是碰到上限的那一轮不许被说成失败。

修前的事实：三处终态解释（状态行 / 配色档 / 结论行）已经收敛到
`pet/assistant/terminal_report.py` 的那一份表，预算族各自有准确措辞——`budget_tokens`
→ `turn_spend_exhausted` 的状态行是「已按现有资料回答 · 这一轮的预算到顶」。但历史气泡
（`harness_history_ui._conclude`）把状态行那一句又交给 `cards.failure_headline` 按关键词
归类，没有关键词的短原因一律压成兜底句「这一轮没做成。」。于是同一轮在通知里说「已按现有
资料回答 · 同一调用重复出现」、重开会话在气泡上却说「失败：这一轮没做成」——后一句是假的。

本文件钉四件事：

1. 三个码（`turn_repeat_fingerprint` / `turn_no_effective_progress` /
   `turn_spend_exhausted`）的历史气泡结论行 = 表里那一句 = 实时卡那一句 = 通知正文那一句，
   且**不含**「没做成 / 没做完」；
2. 前提：这三档在配色表里是中性档（`kind_for` 为空、`is_failure_code` 假）——判档只有一处；
3. 负例：`verification_failed`（判过、没通过）的气泡结论行仍是失败语义；
4. 反例有效：把中性档的结论行改回兜底句（重新经过 `failure_headline`），上面那条断言必红
   ——`test_reverting_the_conclusion_line_to_the_fallback_turns_the_guard_red` 就是那次
   "改回去"的机器化复现。
"""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from pet.assistant import cards as asst_cards  # noqa: E402
from pet.assistant import harness_history_ui  # noqa: E402
from pet.assistant import harness_projection  # noqa: E402
from pet.assistant import notify  # noqa: E402
from pet.assistant import terminal_report  # noqa: E402
from pet.assistant import turn_journal as journal_mod  # noqa: E402
from pet.assistant.harness_sessions import TranscriptTurn  # noqa: E402
from pet.chat import terminal_reason as reason  # noqa: E402
from tests.test_harness_projection import (  # noqa: E402
    durable,
    feed,
    terminal,
    text_message,
)

app = QApplication.instance() or QApplication([])

#: 三个码：**已交付、只是碰到上限**那一族（Harness 原始码 → 产品码只走投影那一份映射）。
CEILINGS = (
    ("budget_repeat_fingerprint", reason.REASON_REPEAT_FINGERPRINT),
    ("budget_no_effective_progress", reason.REASON_NO_PROGRESS),
    ("budget_tokens", reason.REASON_SPEND_EXHAUSTED),
)
#: 真失败：判据判过、没通过（与"没人判过"是相反的两句话）。
FAILED_RAW = "verification_failed"
#: 旧兜底句（`cards.failure_headline` 的最后一格）：中性档一个都不许出现它。
FALLBACK_HEADLINE = "这一轮没做成。"
#: 这一族一句都不许说的结局断言。
FAILURE_CLAIMS = ("没做成", "没做完")


# ================================================================ 三个出口
def _product_code(raw: str) -> str:
    """原始码 → 产品码（**只**走投影那一份映射，测试里不另写一张表）。"""
    mapped = harness_projection.product_reason_codes(({"code": raw},))
    assert mapped, f"{raw} 一个产品码都没映射出来"
    return mapped[0]


class _HistoryPanel:
    """`render_turn` 只用面板的一个接缝：`_add_bubble`（签名与 `panel._add_bubble` 同）。"""

    def __init__(self) -> None:
        self.bubbles: list = []

    def _add_bubble(self, role, text="", *, before=None, follow=True, enter=False):
        bubble = asst_cards.AssistantBubble(role, text)
        self.bubbles.append(bubble)
        return bubble


def _history(raw: str, terminal_state: str = harness_projection.TERMINAL_BUDGET):
    """历史气泡（重开会话时用户读到的那一格）。"""
    turn = TranscriptTurn(turn_id="turn:h", user_text="", assistant_text="答复正文",
                          terminal_state=terminal_state, reason_codes=({"code": raw},))
    bubbles = harness_history_ui.render_turn(_HistoryPanel(), turn)
    return next(bubble for bubble in bubbles if bubble.role == asst_cards.ROLE_ASSISTANT)


def _live_summary(raw: str) -> str:
    """实时任务卡那一句（真投影：`turn_terminal` 帧喂进 canonical 折叠）。"""
    view = harness_projection.HarnessProjection()
    feed(view,
         durable("user_intent", {"submissionId": "submission:s1"}, 1),
         text_message(2, "已按现有资料作答"),
         terminal(3, harness_projection.TERMINAL_BUDGET, [{"code": raw}]))
    return view.snapshot().summary


def _notice_body(code: str, summary: str = "") -> str:
    """通知正文：生产把投影的 `summary` 交给 `notify.py::build_notice`，这里照生产调。"""
    return notify.build_notice(
        instance_id="inst", session_id="sess", turn_id="turn",
        outcome=journal_mod.OUTCOME_FAILED, code=code, summary=summary).body


def _drop(bubble) -> None:
    bubble.deleteLater()
    app.processEvents()


def _assert_same_source(bubble, raw: str) -> None:
    """历史气泡的可见结论行 = **实时卡那一句** = 通知正文的开头那一句。

    期望值取实时卡（`_live_summary`）而不是 `state_text_for(产品码)`：花费上限那一格现在
    按**原始码**分句（`budget_tokens` 说 token、`budget_user_limit` 说请求次数），产品码
    只有一格通用句，拿它当期望值会把「更具体的那句」判成错——那正是盲审否掉的旧契约。
    仍然钉住的是：这一族语气统一（都以「已按现有资料回答」开头）、三面同字面、不冒充失败。
    """
    code = _product_code(raw)
    generic = terminal_report.state_text_for(code)
    assert generic, f"{code} 没有状态行措辞"
    live = _live_summary(raw)
    assert live, f"{raw} 的实时卡没有结论句"
    assert live.startswith("已按现有资料回答"), live
    assert bubble.conclusion() == live, (
        f"{raw} 的历史气泡与实时卡各说一套：{bubble.conclusion()!r} vs {live!r}")
    assert _notice_body(code, live).startswith(live), (
        f"{raw} 的通知说的不是同一句：{_notice_body(code, live)!r}")
    for claim in FAILURE_CLAIMS:
        assert claim not in bubble.conclusion(), (
            f"{raw} 的历史气泡把「已交付、碰到上限」说成了失败：{bubble.conclusion()!r}")
    assert bubble.conclusion() != FALLBACK_HEADLINE, (
        f"{raw} 的历史气泡用的还是兜底句：{bubble.conclusion()!r}")


# ================================================================ 1. 三个码与配色档同源
@pytest.mark.parametrize("raw,expected", CEILINGS)
def test_a_ceiling_that_already_delivered_is_not_told_as_a_failure(raw, expected):
    """「已交付、只是碰到某个上限」：结论行就是表里那一句，不说「没做成」。"""
    code = _product_code(raw)
    assert code == expected, f"{raw} 落到了 {code}（应为 {expected}）"
    # 前提：这一档在配色表里是**中性**档——判档只有 `kind_for` 一处（`is_failure_code` 读它）。
    assert terminal_report.kind_for(code) == "", terminal_report.kind_for(code)
    assert not terminal_report.is_failure_code(code), code

    bubble = _history(raw)
    try:
        _assert_same_source(bubble, raw)
        # 结论行取的是**一行那句**（状态行）：这一族第三列是一段解释（三句一段），实时面板
        # 把它铺在消息格里；历史气泡这一格只有一行，且必须与用户已经在通知/实时卡上读到的
        # 那句同字面。第三列非空这条前提一并钉住（它要是空了，这里的取舍就该重新审）。
        assert terminal_report.headline_for(code), f"{code} 的第三列空了，取舍前提变了"
        # 结论行必须是**一行那句具体结论**（与实时卡同字面，`_assert_same_source` 已钉）；
        # 不再是「产品码的通用句」——花费上限按原始码分句之后，通用句只作兜底。
        assert bubble.conclusion() == _live_summary(raw)
    finally:
        _drop(bubble)


def test_the_three_ceilings_keep_three_different_sentences():
    """三个码三句话：结论行不会因为都走兜底而撞成同一句。"""
    seen: dict[str, str] = {}
    for raw, _code in CEILINGS:
        bubble = _history(raw)
        try:
            text = bubble.conclusion()
        finally:
            _drop(bubble)
        assert text not in seen, f"{raw} 与 {seen[text]} 共用同一句：{text!r}"
        seen[text] = raw


# ================================================================ 2. 负例：真失败仍是失败
def test_a_real_verification_failure_still_reads_as_a_failure():
    """`verification_failed`（判过、没通过）的气泡结论行仍是失败语义。"""
    code = _product_code(FAILED_RAW)
    assert terminal_report.is_failure_code(code), code
    assert terminal_report.kind_for(code) == terminal_report.FAILED_KIND

    bubble = _history(FAILED_RAW, harness_projection.TERMINAL_FAILED)
    try:
        assert bubble.state() == asst_cards.STATE_FAILED, bubble.state()
        assert "没做成" in bubble.conclusion(), bubble.conclusion()
        # 真失败那一档仍走兜底归类（措辞的来路与中性档不同，这是刻意的）。
        assert bubble.conclusion() == FALLBACK_HEADLINE, bubble.conclusion()
    finally:
        _drop(bubble)
    assert "这一轮没做成" in _notice_body(code), _notice_body(code)


# ================================================================ 3. 反例有效
def test_reverting_the_conclusion_line_to_the_fallback_turns_the_guard_red(monkeypatch):
    """把中性档的结论行改回兜底句（重新经过 `failure_headline`），上一节的断言必红。

    复现方式与真回退一致：让中性档重新走 `AssistantBubble.fail`——也就是重新把表里那句
    交给关键词归类。这里跑的是**上面同一个断言函数**，所以它红的地方就是真回退会红的地方。
    """
    raw = "budget_repeat_fingerprint"
    monkeypatch.setattr(
        asst_cards.AssistantBubble, "conclude",
        lambda self, headline, detail="": asst_cards.AssistantBubble.fail(self, headline))

    bubble = _history(raw)
    try:
        with pytest.raises(AssertionError):
            _assert_same_source(bubble, raw)
        # 红的原因要看得见：兜底句把它压成了「这一轮没做成」。
        assert bubble.conclusion() == FALLBACK_HEADLINE, bubble.conclusion()
        assert "没做成" in bubble.conclusion(), bubble.conclusion()
    finally:
        _drop(bubble)
