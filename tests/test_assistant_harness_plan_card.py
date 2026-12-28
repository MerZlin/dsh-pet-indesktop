# -*- coding: utf-8 -*-
"""计划卡在默认引擎上真的出现（H0-W76 缺陷 1 的第 2 个观测点）。

真机观测（`H0-W75-G5-LEGACY-14` §3.1 第 2 点）：「计划卡（`assistant-plan-card`）一次都
没出现，`assistant-plan-meta` 读不到」。原因是默认引擎的工具面里没有 `submit_plan`（那是
产品的工具），于是 `plan-mode/<sid>.json` 永远是空稿，而
`plan_card.card_visible` 要求"至少有一步"。

定案（本批）——**计划只有一份**：

* 状态机与批准门只有产品一份（`plan_mode` 的四态 + `approve/revise/void`），闸门的输入
  也是它；
* 计划**正文**的落点也只有一份（`plan-mode/<sid>.json`）。旧引擎由 `submit_plan` 工具喂
  它，默认引擎由 harness 的 `plan.update` 快照喂它——喂的是**同一个** `plan_mode.submit`。
  harness 的 todo 因此不是"另一份计划"，而是这台引擎上计划稿的来源。

因此"批准前不许动手"在两台引擎上是同一个判据（`plan_mode.may_execute`），默认引擎那边
由 Rust 的 `HG-PLAN-READONLY` 强制执行（`crates/pet-harness/tests/plan_mode_gate.rs`）。
"""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402

from PySide6.QtWidgets import QApplication  # noqa: E402

from pet.assistant import harness_lane as lane_mod  # noqa: E402
from pet.assistant import plan_mode  # noqa: E402
from pet.assistant.harness_projection import PlanItem  # noqa: E402
from tests.test_assistant_panel import _pump_deferred, _pump_until  # noqa: E402

app = QApplication.instance() or QApplication([])


class _PlanSnapshot:
    def __init__(self, texts, *, turn_id=""):
        self.items = tuple(
            PlanItem(id=f"step-{index}", text=text, status="pending")
            for index, text in enumerate(texts, start=1))
        self.error = ""
        #: 这份计划稿属于哪一轮（`_adopt_harness_plan(turn_id)` 按它判"是不是本轮"）。
        self.turn_id = str(turn_id or "")


def _lane_with_plan(panel, texts):
    lane = lane_mod.HarnessLane(panel)
    lane.plan_snapshot = lambda: _PlanSnapshot(texts)      # 只替换读日志那一格
    return lane


# ------------------------------------------------------------------ 终态证据：本轮到底写没写计划
def test_the_turn_wrote_plan_reads_the_terminals_tool_rows():
    """`_turn_wrote_plan` 只看一条事实：终态展示窗口里有没有**本轮**的 `plan.update`。"""
    from types import SimpleNamespace

    from pet.assistant.harness_projection import ToolRow

    def view(turn_id, *rows):
        return SimpleNamespace(turn_id=turn_id, tools=tuple(rows))

    plan = ToolRow(operation_id="op-plan", tool_name="plan.update", turn_id="turn-2")
    other = ToolRow(operation_id="op-plan-1", tool_name="plan.update", turn_id="turn-1")
    write = ToolRow(operation_id="op-write", tool_name="fs.write", turn_id="turn-2")
    untagged = ToolRow(operation_id="op-plan-x", tool_name="plan.update", turn_id="")

    assert lane_mod.HarnessLane._turn_wrote_plan(view("turn-2", plan)) is True
    assert lane_mod.HarnessLane._turn_wrote_plan(view("turn-2", other, write)) is False
    assert lane_mod.HarnessLane._turn_wrote_plan(view("turn-2")) is False
    # 行上没写回合：无法排除，按"本轮可能用过"处理（宁可重读一次，也不吞掉修订）
    assert lane_mod.HarnessLane._turn_wrote_plan(view("turn-2", untagged)) is True
