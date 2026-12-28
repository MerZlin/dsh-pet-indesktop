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


def _notice(outcome, code):
    return notify.build_notice(
        instance_id="inst", session_id="sess", turn_id="turn",
        outcome=outcome, code=code).body


def _drop(bubble) -> None:
    bubble.deleteLater()
    app.processEvents()


LEGACY_PARENT_DETAIL = (
    "RequestRejected: parent budget: the task budget is spent: "
    "1 more request(s) were wanted, 0 left in the pool"
)


# ================================================================ 1. 三面同源（P1-3）


# ================================================================ 2. 负例：真失败仍是失败


def test_a_generic_failure_code_still_says_the_turn_did_not_work_out():
    """没有更具体的码时，通知仍是那句通用失败话（不许被"具体码优先"改成中性）。"""
    body = _notice(journal_mod.OUTCOME_FAILED, journal_mod.REASON_FAILED)
    assert body == "这一轮没做成" + notify._FAILED_TAIL, body
