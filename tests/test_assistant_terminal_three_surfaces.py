# -*- coding: utf-8 -*-
"""Astra 三问 P1-3：「这一轮怎么结束的」在三个出口上必须是**同一份解释**。

三个出口读的是同一份 `terminal_report`，但历史上各写各的：

* 实时任务卡（`harness_projection._job_status`）：`failed + verification_inconclusive`
  归到中性档 `delivered_unverified`（对的）；
* 历史气泡（`harness_history_ui.render_turn`）：`failed` 一律 `fail(原始码)`，于是同一轮
  在屏上写「已交付 · 未独立核验」，重开会话之后变成红色的「失败：这一轮没做成」；
* 后台通知（`notify._body`）：四值先赢，具体码被一句「这一轮没做成」吞掉。

本文件的做法是**同一个输入喂三个出口**：历史读 Harness 原始码，实时卡与通知读产品码，
而原始码 → 产品码只走 `harness_projection.product_reason_codes` 那一份映射（测试里不另
写一张表）。负例证明"真失败"三面都还是失败语义、用户按的停止仍是「按你的要求停下」。
"""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from pet.assistant import cards as asst_cards  # noqa: E402
from pet.assistant import harness_history_ui, harness_lane  # noqa: E402
from pet.assistant import harness_projection  # noqa: E402
from pet.assistant import jobs as jobs_mod  # noqa: E402
from pet.assistant import notify  # noqa: E402
from pet.assistant import terminal_report  # noqa: E402
from pet.assistant import turn_journal as journal_mod  # noqa: E402
from pet.assistant.harness_sessions import TranscriptTurn, _transcript_turns  # noqa: E402
from pet.chat import terminal_reason as reason  # noqa: E402
from pet.harness_client.projection import durable_from_envelope  # noqa: E402
from tests.test_harness_projection import durable, terminal, text_message  # noqa: E402

app = QApplication.instance() or QApplication([])

#: Harness 写进 `turn_terminal.reasonCodes` 的**原始码**（历史读到的就是这一份）。
INCONCLUSIVE_RAW = ("verification_inconclusive",)
FAILED_RAW = ("verification_failed",)
#: 认得出的**具体**非正常码（网络那头没回话）：产品侧有自己那一句，不许被四值吞掉。
STREAM_IDLE_RAW = ("stream_idle_timeout",)


class _HistoryPanel:
    """`render_turn` 只用面板的一个接缝：`_add_bubble`（签名与 `panel._add_bubble` 同）。"""

    def __init__(self) -> None:
        self.bubbles: list = []

    def _add_bubble(self, role, text="", *, before=None, follow=True, enter=False):
        bubble = asst_cards.AssistantBubble(role, text)
        self.bubbles.append(bubble)
        return bubble


def _product_code(raw_codes) -> str:
    """原始码 → 产品码（映射只走投影那一份；这也正是历史气泡用的那一条）。"""
    mapped = harness_projection.product_reason_codes(tuple(raw_codes))
    assert mapped, f"{raw_codes!r} 一个产品码都没映射出来"
    return mapped[0]


def _live_status(raw_codes) -> str:
    """实时任务卡的 job 状态（`_job_status` 是那一格的唯一判据）。"""
    projection = harness_projection.Projection(
        terminal_state=harness_projection.TERMINAL_FAILED,
        reason_codes=harness_projection.product_reason_codes(tuple(raw_codes)))
    return projection._job_status()


def _history_bubble(terminal_state, raw_codes):
    turn = TranscriptTurn(turn_id="turn:h", user_text="", assistant_text="答复正文",
                          terminal_state=terminal_state,
                          reason_codes=tuple({"code": code} for code in raw_codes))
    bubbles = harness_history_ui.render_turn(_HistoryPanel(), turn)
    return next(bubble for bubble in bubbles if bubble.role == asst_cards.ROLE_ASSISTANT)


def _notice(outcome, code):
    return notify.build_notice(
        instance_id="inst", session_id="sess", turn_id="turn",
        outcome=outcome, code=code).body


def _drop(bubble) -> None:
    bubble.deleteLater()
    app.processEvents()


def _texts_from_events(events, *, background=False):
    live = harness_projection.HarnessProjection()
    for event in events:
        live.apply(event)
    snap = live.snapshot()
    turn, = _transcript_turns(None, tuple(map(durable_from_envelope, events)))
    bubbles = harness_history_ui.render_turn(_HistoryPanel(), turn)
    try:
        bubble = next(b for b in bubbles if b.role == asst_cards.ROLE_ASSISTANT)
        notice = notify.build_notice(outcome=snap.outcome, code=snap.outcome_code,
                                     summary=snap.summary if background else "")
        return snap.summary, bubble.conclusion(), notice.body
    finally:
        for bubble in bubbles:
            _drop(bubble)


@pytest.mark.parametrize("raw,limit", [
    pytest.param("budget_user_limit", "这一轮的请求次数已达上限", id="requests"),
    pytest.param("budget_tokens", "这一轮的 token 已达上限", id="tokens"),
])
@pytest.mark.parametrize("body", ["", "实际答复"], ids=["no-answer", "answered"])
def test_budget_summary_claims_an_answer_only_when_delivered_on_all_three_surfaces(raw, limit, body):
    events = [durable("user_intent", {"submissionId": "submission:s1", "text": "开始"}, 1)]
    if body:
        events.append(text_message(2, body))
    pending = [] if body else [
        "no answer text was produced: the turn stopped at its budget before the model answered, "
        "and no independent verification ran, so nothing in this turn is confirmed complete"]
    events.append(terminal(len(events) + 1, "budget_exhausted", [{"code": raw}], pendingItems=pending))
    live, history, notice = _texts_from_events(events, background=True)
    prefix = "已按现有资料回答" if body else "这一轮没能给出答复"
    expected = f"{prefix} · {limit}"
    assert live == expected
    assert notice == expected + notify._FAILED_TAIL
    assert history == live


def test_empty_delivery_overrides_prior_model_text_on_all_three_surfaces():
    digest = "sha256:e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
    events = (
        durable("user_intent", {"submissionId": "submission:s1", "text": "开始"}, 1),
        text_message(2, "之前的模型正文"),
        durable("delivery", {"deliveryId": "delivery:t1", "contentDigest": digest,
                             "contentRef": {"blobId": f"blob:{digest}", "digest": digest,
                                            "totalBytes": 0, "durability": "fsynced"},
                             "partial": True}, 3),
        terminal(4, "budget_exhausted", [{"code": "budget_user_limit"}]),
    )
    live, history, notice = _texts_from_events(events, background=True)
    expected = "这一轮没能给出答复 · 这一轮的请求次数已达上限"
    assert live == expected
    assert notice == expected + notify._FAILED_TAIL
    assert history == live


def test_parent_pool_refusal_explains_all_three_surfaces():
    events = (durable("user_intent", {"submissionId": "submission:s1"}, 1),
              text_message(2, "答复正文"),
              terminal(3, "failed", [{"code": "budget_parent_exhausted"}]))
    texts = _texts_from_events(events)
    expected = "父预算池已用尽"
    assert texts == (expected, expected, expected + notify._FAILED_TAIL), texts
    background = _texts_from_events(events, background=True)
    # 带上投影摘要那一支（生产用的就是这支）说的是**同一句 + 同一个动作**：通知的
    # 「点一下回到…」属于通知本身，不该因为给了更具体的结论就被吞掉。
    assert background == (expected, expected, expected + notify._FAILED_TAIL), background
    live = harness_projection.HarnessProjection()
    for event in events:
        live.apply(event)
    assert harness_lane.bubble_terminal_verb(live.snapshot()) == "conclude"


def test_parent_pool_refusal_is_visible_without_answer_or_tools():
    events = (durable("user_intent", {"submissionId": "submission:s1", "text": "开始"}, 1),
              terminal(2, "failed", [{"code": "budget_parent_exhausted"}]))
    texts = _texts_from_events(events, background=True)
    assert texts == ("父预算池已用尽", "父预算池已用尽",
                     "父预算池已用尽" + notify._FAILED_TAIL), texts


LEGACY_PARENT_DETAIL = (
    "RequestRejected: parent budget: the task budget is spent: "
    "1 more request(s) were wanted, 0 left in the pool"
)


def test_legacy_parent_pool_refusal_explains_all_three_surfaces():
    events = (durable("user_intent", {"submissionId": "submission:s1"}, 1),
              text_message(2, "答复正文"),
              terminal(3, "failed", [{"code": "provider_error", "detail": LEGACY_PARENT_DETAIL}]))
    texts = _texts_from_events(events, background=True)
    assert texts == ("父预算池已用尽", "父预算池已用尽",
                     "父预算池已用尽" + notify._FAILED_TAIL), texts
    assert _texts_from_events(events)[2] == "父预算池已用尽" + notify._FAILED_TAIL
    turn, = _transcript_turns(None, tuple(map(durable_from_envelope, events)))
    assert turn.terminal_state == "failed"
    assert turn.reason_codes == ({"code": "provider_error", "detail": LEGACY_PARENT_DETAIL},)


@pytest.mark.parametrize("code,detail,expected", [
    ("provider_error", "stream died: connection reset by peer", "这一轮没做成"),
    ("provider_error", "HTTP 429: Too Many Requests", "这一轮没做成"),
    ("provider_error", "HTTP 401: invalid API key", "这一轮没做成"),
    ("provider_error", "HTTP 403: " + LEGACY_PARENT_DETAIL, "这一轮没做成"),
    ("verification_inconclusive", LEGACY_PARENT_DETAIL, "结果待确认"),
    ("verification_failed", LEGACY_PARENT_DETAIL, "这一轮没做成"),
])
def test_legacy_parent_pool_rule_does_not_reclassify_other_failures(code, detail, expected):
    events = (durable("user_intent", {"submissionId": "submission:s1"}, 1),
              text_message(2, "答复正文"),
              terminal(3, "failed", [{"code": code, "detail": detail}]))
    texts = _texts_from_events(events, background=True)
    if code == "verification_inconclusive":
        # 三面各用自己的人话：状态/通知带「结果待确认」，历史气泡只说「已答复。」。
        assert "待确认" in texts[0] and texts[1] == "已答复。" or not texts[1], texts
        assert "待确认" in texts[2] or "已答复" in texts[2], texts
        assert all("预算" not in text for text in texts), texts
        return
    assert all(expected in text and "预算" not in text for text in texts), texts


# ================================================================ 1. 三面同源（P1-3）


def test_an_inconclusive_turn_is_told_the_same_way_on_all_three_surfaces():
    """同一轮「已交付、没人判过」：实时卡中性、历史气泡不是失败、通知不说「没做成」。"""
    code = _product_code(INCONCLUSIVE_RAW)
    assert terminal_report.is_inconclusive(code), code

    # ① 实时任务卡：中性档（既不是 done，也不是 failed）。
    assert _live_status(INCONCLUSIVE_RAW) == jobs_mod.STATUS_DELIVERED_UNVERIFIED, (
        f"实时卡把「没人判过」记成了 {_live_status(INCONCLUSIVE_RAW)!r}")

    # ② 历史气泡：正文照常收口，结论只说「已答复。」——不许画成失败。
    bubble = _history_bubble(harness_projection.TERMINAL_FAILED, INCONCLUSIVE_RAW)
    try:
        assert bubble.state() == asst_cards.STATE_DONE, (
            f"历史气泡把「没人判过」画成了 {bubble.state()!r}")
        assert "没做成" not in bubble.conclusion(), bubble.conclusion()
        assert bubble.conclusion() == terminal_report.DELIVERED_UNVERIFIED_STATE, (
            f"结论行不是中性那一句：{bubble.conclusion()!r}")
    finally:
        _drop(bubble)

    # ③ 后台通知：正文就是 `terminal_report` 那一句（+ 每条通知都带的"点一下回到…"尾巴），
    #    不再是四值兜底出来的「这一轮没做成」。
    body = _notice(journal_mod.OUTCOME_FAILED, code)
    assert body == f"{terminal_report.state_text_for(code)}{notify._TAIL}", body
    assert "这一轮没做成" not in body, body


def test_the_fifth_state_and_the_inconclusive_tier_share_one_rendering():
    """`delivered_unverified` 与 `failed · verification_inconclusive` 在历史里同一个画法。"""
    inconclusive = _history_bubble(harness_projection.TERMINAL_FAILED, INCONCLUSIVE_RAW)
    fifth = _history_bubble(harness_projection.TERMINAL_DELIVERED_UNVERIFIED, INCONCLUSIVE_RAW)
    try:
        assert (inconclusive.state(), inconclusive.conclusion(),
                inconclusive.detail_text()) == (
            fifth.state(), fifth.conclusion(), fifth.detail_text())
        assert fifth.state() == asst_cards.STATE_DONE, fifth.state()
    finally:
        _drop(inconclusive)
        _drop(fifth)


# ================================================================ 2. 负例：真失败仍是失败


def test_a_real_verification_failure_is_a_failure_on_all_three_surfaces():
    """`verification_failed`（判据判过、不成立）三面都仍是失败语义。"""
    code = _product_code(FAILED_RAW)

    assert _live_status(FAILED_RAW) == jobs_mod.STATUS_FAILED, _live_status(FAILED_RAW)

    bubble = _history_bubble(harness_projection.TERMINAL_FAILED, FAILED_RAW)
    try:
        assert bubble.state() == asst_cards.STATE_FAILED, bubble.state()
        assert "没做成" in bubble.conclusion(), bubble.conclusion()
    finally:
        _drop(bubble)

    body = _notice(journal_mod.OUTCOME_FAILED, code)
    assert "这一轮没做成" in body, body


def test_a_generic_failure_code_still_says_the_turn_did_not_work_out():
    """没有更具体的码时，通知仍是那句通用失败话（不许被"具体码优先"改成中性）。"""
    body = _notice(journal_mod.OUTCOME_FAILED, journal_mod.REASON_FAILED)
    assert body == "这一轮没做成" + notify._FAILED_TAIL, body


def test_a_recognised_network_code_keeps_its_own_sentence():
    """认得出的具体码说它自己那一句（「网络那头没响应」），不被四值吞成「没做成」。"""
    code = _product_code(STREAM_IDLE_RAW)
    state = terminal_report.state_text_for(code)
    assert state and state != "这一轮没做成", state

    body = _notice(journal_mod.OUTCOME_FAILED, code)
    assert body.startswith(state), body
    assert "这一轮没做成" not in body, body

    bubble = _history_bubble(harness_projection.TERMINAL_FAILED, STREAM_IDLE_RAW)
    try:
        # 历史气泡的结论行与实时那一轮**同一个入口**（`bubble.fail(状态行那句)`）：
        # 真原因原样进 detail，原始码一个都不上屏。
        assert bubble.detail_text() == state, (
            f"历史气泡没说真原因：{bubble.detail_text()!r}（应为 {state!r}）")
        assert "stream_idle_timeout" not in bubble.details_text(), bubble.details_text()
        assert bubble.state() == asst_cards.STATE_FAILED, bubble.state()
    finally:
        _drop(bubble)


def test_a_user_stop_is_still_told_as_the_users_own_stop():
    """用户自己按的停止：通知是「按你的要求停下」，历史气泡是停止态。"""
    body = _notice(journal_mod.OUTCOME_STOPPED, journal_mod.REASON_USER_STOPPED)
    assert body == notify._STOPPED_BODY, body

    bubble = _history_bubble(harness_projection.TERMINAL_CANCELLED, ())
    try:
        assert bubble.state() == asst_cards.STATE_STOPPED, bubble.state()
    finally:
        _drop(bubble)


def test_an_unrecognised_code_never_pretends_the_turn_worked_out():
    """认不出的码：三面都不冒充做成（历史按现状收口，通知说「状态未知」）。"""
    unknown = _notice(journal_mod.OUTCOME_FAILED, "brand_new_code_from_a_newer_harness")
    assert "做完了" not in unknown, unknown
    assert unknown.startswith(terminal_report.state_text_for(reason.REASON_STATE_UNKNOWN)), unknown

    bubble = _history_bubble(
        harness_projection.TERMINAL_FAILED, ("brand_new_code_from_a_newer_harness",))
    try:
        assert bubble.state() == asst_cards.STATE_FAILED, bubble.state()
        # 现状不变：原始码原样进 detail（可查），结论仍是失败——绝不冒充做成。
        assert bubble.detail_text() == "brand_new_code_from_a_newer_harness", (
            bubble.detail_text())
        assert "做完了" not in bubble.conclusion(), bubble.conclusion()
    finally:
        _drop(bubble)

    # 没有码的一轮同理：历史不许说做成。
    empty = _history_bubble(harness_projection.TERMINAL_FAILED, ())
    try:
        assert empty.state() == asst_cards.STATE_FAILED, empty.state()
    finally:
        _drop(empty)
