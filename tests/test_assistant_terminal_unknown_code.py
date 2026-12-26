# -*- coding: utf-8 -*-
"""未知原因码 / 空码 / 映射缺失，一律不许兜底成"完成"或误导性失败（D4.5-A8 开口-1）。

修前有两条兜底，方向都不对：

* `terminal_report.state_text_for(code)` 的缺省值是 `REASON_NORMAL_END` 那一句
  ——**"完成"**。任何一个本版本不认识的产品码（新增码忘了写措辞、或跨版本读到一个
  更新的码）都会被渲染成成功；
* `harness_projection` 对"原因码一个都认不出"的终态落 `FALLBACK_REASON_BY_TERMINAL`
  ——`failed` 的回合变成「这一轮没做成」，也就是**替一个本版本不认识的码断言失败**。

两处都不是"少一句话"，是**把不知道说成知道**。本文件的判据只有一条：**不知道就说
不知道**，而且要说清怎么查（原始码），同时既有已知码的文案一个字都不许变。

顺带钉住 `notify._body` 的一个依赖：它以前靠"`state_text_for(code)` 是否等于正常结束
那一句"来判断完成，一旦缺省值改成"状态未知"，完成通知就会被说成没做成。完成与否只能
由四值 `outcome` + "有没有更具体的码"决定。
"""

from __future__ import annotations

import pytest

from pet.assistant import harness_projection as proj
from pet.assistant import notify as notify_mod
from pet.assistant import terminal_report as report_mod
from pet.assistant import turn_journal as journal
from pet.chat import terminal_reason as reason

UNKNOWN = "状态未知 · 没有可识别的结论"


def _durable(category, payload, sequence, **identity_over):
    from tests.test_harness_projection import durable

    return durable(category, payload, sequence, **identity_over)


def _projection(reason_codes, terminal="failed"):
    p = proj.HarnessProjection()
    payload = {
        "turnId": "turn:t1",
        "terminalState": terminal,
        "verificationId": None,
        "partialResultsRef": None,
        "budgetSnapshotRef": None,
        "pendingItems": [],
        "finalizationAttempts": 0,
        "quiescence": {"cancelRequested": terminal == "cancelled",
                       "logicalResultSettled": True, "executionQuiescent": True,
                       "sideEffectUnknown": False},
    }
    if reason_codes is not None:
        payload["reasonCodes"] = reason_codes
    p.apply(_durable("turn_terminal", payload, 1))
    return p.snapshot()


# ---------------------------------------------------------------- 1. 状态行
def test_an_unrecognised_code_is_not_worded_as_success():
    """本版本不认识的产品码：不许是"完成"。"""
    text = report_mod.state_text_for("turn_from_a_newer_harness")
    assert text == UNKNOWN, text
    assert text != report_mod.state_text_for(journal.REASON_NORMAL_END)
    assert "完成" not in text and "做完了" not in text


def test_an_empty_code_is_not_worded_as_success():
    """空码同样是"不知道"，不是"正常结束"。"""
    assert report_mod.state_text_for("") == UNKNOWN
    assert report_mod.state_text_for(None) == UNKNOWN


def test_an_unrecognised_code_is_not_worded_as_a_failure_either():
    """也不许冒充某一种失败：那同样是替一个不认识的码断言结局。"""
    text = report_mod.state_text_for("turn_from_a_newer_harness")
    assert text != report_mod.state_text_for(journal.REASON_FAILED)
    assert "没做成" not in text


def test_every_known_code_keeps_its_exact_wording():
    """已知码一条都不许变（这是这一批的"正常保留集"）。"""
    expected = {
        journal.REASON_NORMAL_END: "完成",
        journal.REASON_FAILED: "这一轮没做成",
        journal.REASON_USER_STOPPED: report_mod.STOPPED_STATE,
        journal.REASON_PENDING_PLAN: "没做完 · 还有未完成项",
        journal.REASON_OUTPUT_TRUNCATED: "输出被截断",
        journal.REASON_ROUNDS_EXHAUSTED: "已按现有资料回答 · 轮数上限",
        journal.REASON_TIME_EXHAUSTED: "已按现有资料回答 · 到时间了",
        journal.REASON_PLANNER_DEGRADED: "直接回答 · 中途没做完规划",
        # W9-UX（Astra 裁决 6）：这一档是「没人判过」，不是「没做成」——
        # 主状态说交付，并标出「结果待确认」。其余码的措辞一条没动。
        reason.REASON_VERIFICATION_INCONCLUSIVE: "已交付 · 结果待确认",
    }
    for code, text in expected.items():
        assert report_mod.state_text_for(code) == text, (code, text)


# ---------------------------------------------------------------- 2. 映射缺失
def test_an_unknown_harness_code_is_not_mapped_to_a_failure():
    """Harness 码本版本不认识：不许落 `turn_failed`（"这一轮没做成"）。"""
    view = _projection([{"code": "future_reason_code", "detail": "from a newer harness"}])
    assert view.summary == UNKNOWN, view.summary
    assert view.summary != report_mod.state_text_for(journal.REASON_FAILED)
    assert "没做成" not in view.summary
    # 四值仍然如实（failed 就是 failed）：不知道原因不等于不知道结局。
    assert view.outcome == "failed"
    assert view.reason_codes == (reason.REASON_STATE_UNKNOWN,)


def test_the_raw_code_reaches_the_tooltip_so_it_is_actionable():
    """"不知道"必须附带可查的东西：原始码要出现在 tooltip 里。"""
    view = _projection([{"code": "future_reason_code", "detail": "x"}])
    detail = view.summary_detail or ""
    assert "future_reason_code" in detail, detail
    assert "升级" in detail or "版本" in detail, detail


def test_a_record_without_any_reason_code_is_not_explained_away():
    """载荷里**没有** reasonCodes（违反 L1）时也不能编一个失败出来。"""
    view = _projection(None)
    assert view.summary == UNKNOWN, view.summary
    assert view.outcome == "failed"
    assert view.reason_codes == (reason.REASON_STATE_UNKNOWN,)


def test_a_known_code_alongside_an_unknown_one_still_names_the_known_one():
    """认得出的那个码优先：不能因为混进一个陌生码就把整条记录说成"不知道"。"""
    view = _projection([
        {"code": "future_reason_code", "detail": "x"},
        {"code": "tool_policy_denied", "detail": "denied"},
    ])
    assert view.summary == report_mod.state_text_for(journal.REASON_TOOL_DENIED)


# ---------------------------------------------------------------- 3. 通知
def test_the_notice_for_an_unknown_code_is_actionable_and_not_a_verdict():
    notice = notify_mod.build_notice(outcome="failed", code="future_reason_code")
    assert UNKNOWN in notice.body, notice.body
    assert "没做成" not in notice.body
    assert "完成" not in notice.body and "做完了" not in notice.body
    assert "点一下" in notice.body


def test_a_completed_turn_with_an_unknown_code_never_says_done():
    """跨版本：更新的 Harness 说 completed、码本版本不认识 —— 不许说"做完了"。"""
    notice = notify_mod.build_notice(outcome="completed", code="future_reason_code")
    assert "做完了" not in notice.body, notice.body
    assert UNKNOWN in notice.body, notice.body


def test_a_completed_turn_with_no_code_still_says_done():
    """反过来：真的没有更具体的码的 completed，就是"做完了"（不许被上一批改动带坏）。"""
    notice = notify_mod.build_notice(outcome="completed")
    assert "做完了" in notice.body, notice.body
    assert UNKNOWN not in notice.body


def test_the_notice_for_the_state_unknown_code_is_not_a_failure_verdict():
    """`turn_state_unknown` 本身也不许被说成「没做成」：它就是"认不出"。"""
    notice = notify_mod.build_notice(
        outcome="failed", code=reason.REASON_STATE_UNKNOWN)
    assert UNKNOWN in notice.body, notice.body
    assert "没做成" not in notice.body


def test_a_failed_turn_with_a_known_code_keeps_its_wording():
    notice = notify_mod.build_notice(outcome="failed", code=journal.REASON_FAILED)
    assert "没做成" in notice.body
    assert UNKNOWN not in notice.body
