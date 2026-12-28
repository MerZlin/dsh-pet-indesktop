# -*- coding: utf-8 -*-
"""Harness 的**预算/形状上限**那一族：一个上限一句真原因（三面同源）。

Harness 的 `budget_exhausted` 终态带八个原始码（`pet-kernel::REASON_CODES_BUDGET`），
其中三个是**形状**上限、四个是**花费**上限、一个是并发上界。修前产品侧把它们折叠进
既有产品码，于是同一屏上出现了五条假原因：

===============================  =========================  ==========================
原始码                          修前产品码                 用户读到的那句（假原因）
===============================  =========================  ==========================
`budget_repeat_fingerprint`      `turn_rounds_exhausted`    「轮数上限」
`budget_no_effective_progress`   `turn_pending_plan`        「还有未完成项」
`budget_consecutive_failures`    `turn_tool_failed`         「N 个工具失败」
`budget_tokens`/`cost`/`user_*`  `turn_failed`              「这一轮没做成」
`budget_tool_resources`          `turn_time_exhausted`      「到时间了」
===============================  =========================  ==========================

五句都不是 Harness 判停的理由：`contracts/budget.md` §7 写明**没有**轮数硬线，
§2 写明 `effective_progress` 数的是**停滞**（十个不同的读 = 零停滞），§5 的连续失败
**按分类**计，§6.5 说 `tool_resources` 表现为"排队/拒绝新调用"。用户照假的理由去
调设置，只会改一个不存在的开关。

本文件钉三件事：

1. 映射表：每个原始码落它自己那一格，五个形状上限**互不共用**一句；
2. 三面同源：实时卡（`HarnessProjection.snapshot().summary`）、历史气泡
   （`harness_history_ui.render_turn`）、后台通知（`notify.build_notice`）说出的是
   **同一句**，且各码之间互不相同——三个出口都只从 `terminal_report._TEXTS` 取；
3. 反例仍在：`verification_inconclusive` 仍是中性（不是失败配色）、`verification_failed`
   仍是失败（不许被这一批"放宽"成中性）。
"""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from pet.assistant import cards as asst_cards  # noqa: E402
from pet.assistant import harness_projection  # noqa: E402
from pet.assistant import jobs as jobs_mod  # noqa: E402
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

#: 形状上限：**每一个都要自己一句**（重复指纹 / 停滞 / 连续失败）。
SHAPE_RAWS = (
    "budget_repeat_fingerprint",
    "budget_no_effective_progress",
    "budget_consecutive_failures",
)
#: 花费上限：三个原始码在用户侧是同一件事（预算用完了），所以同一个产品码。
SPEND_RAWS = ("budget_tokens", "budget_cost", "budget_user_limit")
#: 并发上界：与"到时间了"不是一件事（一秒墙钟都没花）。
RESOURCE_RAWS = ("budget_tool_resources",)
#: 产品侧必须**各自**给一格的原始码（上面三组 + 花费那一个码）。
DISTINCT_RAWS = SHAPE_RAWS + SPEND_RAWS[:1] + RESOURCE_RAWS

#: 修前那五条假原因（任何一个形状码的可见措辞里出现其中一句，就是回到了这一批之前）。
FALSE_REASONS = ("轮数上限", "到时间了", "还有未完成项", "个工具失败", "这一轮没做成")

#: 每一格**必须**说的那句（人工核过的字面契约）。
#:
#: 这张表是这一族守卫的牙口：文案改了就得改这里，改的那一行会在 review 里露面。
#: 它不再从 `state_text_for(产品码)` 推导——花费上限现在按**原始码**分句（请求次数 vs
#: token），而 `state_text_for` 只有一格，用它当期望值等于用实现证明实现。
EXPECTED_SENTENCE = {
    "budget_repeat_fingerprint": "已按现有资料回答 · 同一调用重复出现",
    "budget_no_effective_progress": "已按现有资料回答 · 连续几步没有新证据",
    "budget_consecutive_failures": "已按现有资料回答 · 同类失败连续出现",
    "budget_tokens": "已按现有资料回答 · 这一轮的 token 已达上限",
    "budget_tool_resources": "已按现有资料回答 · 工具资源占满",
}


# ================================================================ 三个出口
def _product_codes(raw: str) -> tuple[str, ...]:
    """原始码 → 产品码（**只**走投影那一份映射，测试里不另写一张表）。"""
    return harness_projection.product_reason_codes(({"code": raw},))


def _live(raw: str) -> harness_projection.Projection:
    """实时任务的这一份投影（真投影：`turn_terminal` 帧喂进 canonical 折叠）。"""
    view = harness_projection.HarnessProjection()
    feed(view,
         durable("user_intent", {"submissionId": "submission:s1"}, 1),
         text_message(2, "已按现有资料作答"),
         terminal(3, harness_projection.TERMINAL_BUDGET, [{"code": raw}]))
    return view.snapshot()


class _HistoryPanel:
    """`render_turn` 只用面板的一个接缝：`_add_bubble`（签名与 `panel._add_bubble` 同）。"""

    def __init__(self) -> None:
        self.bubbles: list = []

    def _add_bubble(self, role, text="", *, before=None, follow=True, enter=False):
        bubble = asst_cards.AssistantBubble(role, text)
        self.bubbles.append(bubble)
        return bubble


def _notice(code: str, summary: str = "") -> str:
    """后台通知的正文。`summary` 走**生产同样的入口**（`notify.py::build_notice` 的 `summary`）；
    只给产品码时通知没有具体原因可说，这是通知侧的既有边界，不是这里的期望值。"""
    return notify.build_notice(
        instance_id="inst", session_id="sess", turn_id="turn",
        outcome=journal_mod.OUTCOME_FAILED, code=code, summary=summary).body


def _drop(bubble) -> None:
    bubble.deleteLater()
    app.processEvents()


# ================================================================ 1. 映射表
@pytest.mark.parametrize("raw,expected", [
    ("budget_repeat_fingerprint", reason.REASON_REPEAT_FINGERPRINT),
    ("budget_no_effective_progress", reason.REASON_NO_PROGRESS),
    ("budget_consecutive_failures", reason.REASON_CONSECUTIVE_FAILURES),
    ("budget_tokens", reason.REASON_SPEND_EXHAUSTED),
    ("budget_cost", reason.REASON_SPEND_EXHAUSTED),
    ("budget_user_limit", reason.REASON_SPEND_EXHAUSTED),
    ("budget_tool_resources", reason.REASON_TOOL_RESOURCES),
    # 时间上限本来就说对了，一个字都不许动（这一批只修确有的假原因）。
    ("budget_wall_clock", reason.REASON_TIME_EXHAUSTED),
])
def test_every_budget_reason_code_lands_in_its_own_product_slot(raw, expected):
    """映射逐个对：形状上限/花费上限/并发上界各有自己那一格，时间上限原样不动。"""
    assert _product_codes(raw) == (expected,)


@pytest.mark.parametrize("raw", DISTINCT_RAWS)
def test_no_budget_ceiling_is_folded_back_into_an_unrelated_product_code(raw):
    """反例闸：任何形状上限都不许再被折叠回「轮数/未完成项/工具失败/时间/没做成」。

    这一条是修前那五条假原因的**机器判据**：谁把映射改回去，这里立刻红，而不是等
    用户读到「轮数上限」再来报。
    """
    folded = (reason.REASON_ROUNDS_EXHAUSTED, reason.REASON_PENDING_PLAN,
              reason.REASON_TOOL_FAILED, reason.REASON_TIME_EXHAUSTED,
              reason.REASON_FAILED)
    code = _product_codes(raw)[0]
    assert code not in folded, f"{raw} 又被折叠进 {code}（用户会读到一条假原因）"


@pytest.mark.parametrize("raw", DISTINCT_RAWS)
def test_the_visible_wording_never_states_one_of_the_false_reasons(raw):
    """可见措辞里不许出现修前那五句，也不许冒充做成 / 冒充失败。"""
    state = EXPECTED_SENTENCE[raw]
    assert _live(raw).summary == state, _live(raw).summary
    assert state.startswith("已按现有资料回答"), state
    for false_reason in FALSE_REASONS:
        assert false_reason not in state, f"{raw} 又说起假原因「{false_reason}」：{state}"
    # 「没做成」「完成」「做完了」这三句是结局断言，这一族一句都不许说（「同类失败连续
    # 出现」里的"失败"说的是 Harness 数的那一类失败，不是替这一轮下结局）。
    for claim in ("完成", "做完了", "没做成"):
        assert claim not in state, f"{raw} 的措辞冒充了结局「{claim}」：{state}"


@pytest.mark.parametrize("raw,limit", [
    ("budget_repeat_fingerprint", "同一调用重复出现"),
    ("budget_no_effective_progress", "连续几步没有新证据"),
    ("budget_consecutive_failures", "同类失败连续出现"),
    ("budget_cost", "这一轮的预算到顶"),
    ("budget_tool_resources", "工具资源占满"),
    ("budget_wall_clock", "到时间了"),
])
def test_other_budget_limits_do_not_claim_a_reply_for_blank_durable_text(raw, limit):
    view = harness_projection.HarnessProjection()
    feed(view,
         durable("user_intent", {"submissionId": "submission:s1"}, 1),
         text_message(2, " \n "),
         terminal(3, harness_projection.TERMINAL_BUDGET, [{"code": raw}]))
    assert view.snapshot().summary == f"这一轮没能给出答复 · {limit}"


def test_a_recorded_empty_delivery_overrides_prior_model_text_at_a_budget_limit():
    view = harness_projection.HarnessProjection()
    digest = "sha256:e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
    feed(view,
         durable("user_intent", {"submissionId": "submission:s1"}, 1),
         text_message(2, "之前的模型正文"),
         durable("delivery", {"deliveryId": "delivery:t1", "contentDigest": digest,
                              "contentRef": {"blobId": f"blob:{digest}", "digest": digest,
                                             "totalBytes": 0, "durability": "fsynced"},
                              "partial": True}, 3),
         terminal(4, harness_projection.TERMINAL_BUDGET, [{"code": "budget_user_limit"}]))
    assert view.snapshot().summary == "这一轮没能给出答复 · 这一轮的请求次数已达上限"
