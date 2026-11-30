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
from pet.assistant import plan_card  # noqa: E402
from pet.assistant import plan_mode  # noqa: E402
from pet.assistant.harness_projection import PlanItem  # noqa: E402
from tests.test_assistant_panel import _panel, _pump_deferred  # noqa: E402

app = QApplication.instance() or QApplication([])


class _PlanSnapshot:
    def __init__(self, texts):
        self.items = tuple(
            PlanItem(id=f"step-{index}", text=text, status="pending")
            for index, text in enumerate(texts, start=1))
        self.error = ""


def _lane_with_plan(panel, texts):
    lane = lane_mod.HarnessLane(panel)
    lane.plan_snapshot = lambda: _PlanSnapshot(texts)      # 只替换读日志那一格
    return lane


def test_the_harness_plan_becomes_the_plan_card(tmp_path):
    panel, _service, cfg = _panel(tmp_path)
    try:
        session_id = panel._current_session_id()
        assert session_id
        plan_mode.enter(cfg, session_id)
        assert panel.plan_state() == plan_mode.STATE_PLANNING

        lane = _lane_with_plan(panel, ["读一遍项目结构", "把方案写出来"])
        lane._adopt_harness_plan()

        # 交给的是**同一个**状态机动作：状态从 planning 走到 awaiting_approval。
        snapshot = plan_mode.snapshot(cfg, session_id)
        assert snapshot.state == plan_mode.STATE_AWAITING_APPROVAL
        assert snapshot.steps == ("读一遍项目结构", "把方案写出来")
        # 计划卡在这一刻真的可以出现（`card_visible` 要求有步骤）。
        assert plan_card.card_visible(snapshot)
        assert panel.plan_card() is not None
        assert plan_mode.READONLY_STEP_TEXT  # 同一个文件里的措辞源
        # 批准之前动手的判据仍然是"不能"。
        assert snapshot.may_execute is False
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_it_submits_once_and_never_overwrites_an_approved_plan(tmp_path):
    panel, _service, cfg = _panel(tmp_path)
    try:
        session_id = panel._current_session_id()
        plan_mode.enter(cfg, session_id)
        lane = _lane_with_plan(panel, ["第一步"])
        lane._adopt_harness_plan()
        first = plan_mode.snapshot(cfg, session_id)
        assert first.state == plan_mode.STATE_AWAITING_APPROVAL
        assert first.revision == 1

        # 再来一轮：已经不在规划态，一次提交都不做（版本号不动、步骤不换）。
        lane2 = _lane_with_plan(panel, ["被丢弃的第二份"])
        lane2._adopt_harness_plan()
        second = plan_mode.snapshot(cfg, session_id)
        assert second.revision == first.revision
        assert second.steps == ("第一步",)

        # 批准之后同样不覆盖（executing 不在采纳窗口里）。
        plan_mode.approve(cfg, session_id)
        lane3 = _lane_with_plan(panel, ["批准之后又冒出来的"])
        lane3._adopt_harness_plan()
        third = plan_mode.snapshot(cfg, session_id)
        assert third.state == plan_mode.STATE_EXECUTING
        assert third.steps == ("第一步",)
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_an_empty_or_unreadable_harness_plan_adopts_nothing(tmp_path):
    panel, _service, cfg = _panel(tmp_path)
    try:
        session_id = panel._current_session_id()
        plan_mode.enter(cfg, session_id)

        lane = _lane_with_plan(panel, [])
        lane._adopt_harness_plan()
        assert plan_mode.snapshot(cfg, session_id).state == plan_mode.STATE_PLANNING

        class _Broken:
            items = ()

        lane2 = lane_mod.HarnessLane(panel)
        lane2.plan_snapshot = lambda: (_ for _ in ()).throw(RuntimeError("读不到"))
        lane2._adopt_harness_plan()      # 不许抛：采纳是旁路
        assert plan_mode.snapshot(cfg, session_id).state == plan_mode.STATE_PLANNING
    finally:
        panel.deleteLater()
        _pump_deferred()
