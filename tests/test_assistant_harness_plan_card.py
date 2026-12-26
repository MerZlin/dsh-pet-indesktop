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
from tests.test_assistant_panel import _panel, _pump_deferred, _pump_until  # noqa: E402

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


def test_it_updates_drafts_but_never_overwrites_an_approved_plan(tmp_path):
    panel, _service, cfg = _panel(tmp_path)
    try:
        session_id = panel._current_session_id()
        plan_mode.enter(cfg, session_id)
        lane = _lane_with_plan(panel, ["第一步"])
        lane._adopt_harness_plan()
        first = plan_mode.snapshot(cfg, session_id)
        assert first.state == plan_mode.STATE_AWAITING_APPROVAL
        assert first.revision == 1

        lane2 = _lane_with_plan(panel, ["修订后的步骤"])
        lane2._adopt_harness_plan()
        second = plan_mode.snapshot(cfg, session_id)
        assert second.revision == first.revision + 1
        assert second.steps == ("修订后的步骤",)

        # 批准之后同样不覆盖（executing 不在采纳窗口里）。
        plan_mode.approve(cfg, session_id)
        lane3 = _lane_with_plan(panel, ["批准之后又冒出来的"])
        lane3._adopt_harness_plan()
        third = plan_mode.snapshot(cfg, session_id)
        assert third.state == plan_mode.STATE_EXECUTING
        assert third.steps == second.steps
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


# ------------------------------------------------------------------ 终态与投影的先后
def test_a_terminal_that_arrives_before_the_turns_plan_is_reread_once(tmp_path):
    """终态先到、投影还没折进本轮的 `plan.update`：排一拍重读，修订版本不许被静默丢掉。

    缺陷形态：终态那一拍里分支的"最新计划"还是上一轮的，`turn_id` 判据于是提前返回——
    卡上停在上一版，而模型以为已经改好了；"修订后那一版才是可批准的那一版"正是从这里
    掉出去的（`test_assistant_harness_plan_approval.py` 的 V2 用例）。
    """
    panel, _service, cfg = _panel(tmp_path)
    try:
        session_id = panel._current_session_id()
        plan_mode.enter(cfg, session_id)
        reads = []

        def snapshot():
            reads.append(1)
            if len(reads) == 1:                 # 第一拍：投影还停在上一轮
                return _PlanSnapshot(["上一轮的计划"], turn_id="turn-1")
            return _PlanSnapshot(["修订后的第一步", "修订后的第二步"], turn_id="turn-2")

        lane = lane_mod.HarnessLane(panel)
        lane.plan_snapshot = snapshot
        lane._adopt_harness_plan("turn-2", expects_plan=True)

        assert len(reads) == 1, "这一拍不该连读两次（重读排在下一拍）"
        assert plan_mode.snapshot(cfg, session_id).state == plan_mode.STATE_PLANNING

        assert _pump_until(lambda: len(reads) == 2, 2.0), "重读没有发生"

        adopted = plan_mode.snapshot(cfg, session_id)
        assert adopted.state == plan_mode.STATE_AWAITING_APPROVAL
        assert adopted.steps == ("修订后的第一步", "修订后的第二步")
        assert adopted.revision == 1
        assert lane_mod.PROBLEM_PLAN_ADOPT not in panel._problems, panel._problems
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_a_plan_that_never_belongs_to_the_turn_is_named_not_dropped_silently(
        tmp_path, caplog):
    """重读一次仍不是本轮：只重读一次（不轮询），并把"这一轮的计划没能上卡"说出来。"""
    panel, _service, cfg = _panel(tmp_path)
    try:
        session_id = panel._current_session_id()
        plan_mode.enter(cfg, session_id)
        reads = []

        def snapshot():
            reads.append(1)
            return _PlanSnapshot(["上一轮的计划"], turn_id="turn-1")

        lane = lane_mod.HarnessLane(panel)
        lane.plan_snapshot = snapshot
        lane._adopt_harness_plan("turn-2", expects_plan=True)

        assert _pump_until(lambda: len(reads) == 2, 2.0), "重读没有发生"
        _pump_deferred()
        assert len(reads) == 2, "重读只许一次，不许变成轮询"

        assert plan_mode.snapshot(cfg, session_id).state == plan_mode.STATE_PLANNING
        assert lane_mod.PROBLEM_PLAN_ADOPT in panel._problems, panel._problems
        assert "没进投影" in caplog.text
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_the_turns_own_plan_is_adopted_without_a_reread(tmp_path):
    """本轮的计划真的在：读一次就采纳，不排重读（健康路径没有多出来的那一拍）。"""
    panel, _service, cfg = _panel(tmp_path)
    try:
        session_id = panel._current_session_id()
        plan_mode.enter(cfg, session_id)
        reads = []

        def snapshot():
            reads.append(1)
            return _PlanSnapshot(["本轮的计划"], turn_id="turn-2")

        lane = lane_mod.HarnessLane(panel)
        lane.plan_snapshot = snapshot
        lane._adopt_harness_plan("turn-2")
        _pump_deferred()

        assert len(reads) == 1
        assert plan_mode.snapshot(cfg, session_id).steps == ("本轮的计划",)
    finally:
        panel.deleteLater()
        _pump_deferred()


# ------------------------------------------------------------------ F2：没有计划 ≠ 计划丢了
def test_a_turn_without_a_plan_update_is_silent(tmp_path, caplog):
    """普通计划模式回合本来就没写 `plan.update`：不重读、不挂问题行、不 WARNING。

    修前这一拍把"分支里没有计划 / 最新一份还是上一轮的"都读成"本轮的计划丢了"，
    于是每一轮只调研不改计划的普通回合都会挂一条「这一轮的计划没能上卡」的常显问题行。
    """
    panel, _service, cfg = _panel(tmp_path)
    try:
        session_id = panel._current_session_id()
        plan_mode.enter(cfg, session_id)

        for holder in (lambda: None,
                       lambda: _PlanSnapshot(["上一轮的计划"], turn_id="turn-1")):
            reads = []

            def snapshot():
                reads.append(1)
                return holder()

            lane = lane_mod.HarnessLane(panel)
            lane.plan_snapshot = snapshot
            lane._adopt_harness_plan("turn-9", expects_plan=False)
            _pump_deferred()

            assert len(reads) == 1, "没有计划可认领时连重读都不该发生"
            assert lane_mod.PROBLEM_PLAN_ADOPT not in panel._problems, panel._problems
            assert plan_mode.snapshot(cfg, session_id).state == plan_mode.STATE_PLANNING
        assert "没进投影" not in caplog.text, caplog.text
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_a_plan_the_projection_never_claimed_is_still_named(tmp_path, caplog):
    """终态说"本轮写了计划"、投影却一直认不出本轮：重读一次后必须 fail-visible。"""
    panel, _service, cfg = _panel(tmp_path)
    try:
        session_id = panel._current_session_id()
        plan_mode.enter(cfg, session_id)
        reads = []

        def snapshot():
            reads.append(1)
            return _PlanSnapshot(["上一轮的计划"], turn_id="turn-1")

        lane = lane_mod.HarnessLane(panel)
        lane.plan_snapshot = snapshot
        lane._adopt_harness_plan("turn-2", expects_plan=True)

        assert _pump_until(lambda: len(reads) == 2, 2.0), "重读没有发生"
        _pump_deferred()
        assert len(reads) == 2, "重读只许一次，不许变成轮询"
        assert lane_mod.PROBLEM_PLAN_ADOPT in panel._problems, panel._problems
        assert "没进投影" in caplog.text
    finally:
        panel.deleteLater()
        _pump_deferred()


# ------------------------------------------------------------------ F3：排队的一拍重读也要关得掉
def test_a_reread_queued_before_close_does_nothing(tmp_path, caplog):
    """`close()` 之前排进去的那一拍重读：关掉之后必须变成空操作，不许写假问题行。"""
    panel, _service, cfg = _panel(tmp_path)
    try:
        session_id = panel._current_session_id()
        plan_mode.enter(cfg, session_id)
        reads = []

        def snapshot():
            reads.append(1)
            return _PlanSnapshot(["上一轮的计划"], turn_id="turn-1")

        lane = lane_mod.HarnessLane(panel)
        lane.plan_snapshot = snapshot
        lane._adopt_harness_plan("turn-2", expects_plan=True)
        assert len(reads) == 1 and lane._closed is False

        lane.close()
        assert lane._closed is True

        _pump_until(lambda: False, 0.4)          # 给了它足够的机会去跑
        _pump_deferred()

        assert len(reads) == 1, "关掉之后那一拍还在读"
        assert lane_mod.PROBLEM_PLAN_ADOPT not in panel._problems, panel._problems
        assert "没进投影" not in caplog.text, caplog.text
    finally:
        panel.deleteLater()
        _pump_deferred()


# ------------------------------------------------------------------ F4：采纳失败不许打断终态收口
def test_adoption_never_raises_even_when_the_panel_cannot_answer(tmp_path):
    """读状态就炸的面板：`_adopt_harness_plan` 必须自己收住，且按证据决定报不报。"""
    panel, _service, cfg = _panel(tmp_path)
    try:
        plan_mode.enter(cfg, panel._current_session_id())
        lane = lane_mod.HarnessLane(panel)

        def boom():
            raise RuntimeError("plan_state 炸了")

        original = panel.plan_state
        panel.plan_state = boom
        try:
            lane._adopt_harness_plan("turn-2", expects_plan=False)   # 不许抛
            assert lane_mod.PROBLEM_PLAN_ADOPT not in panel._problems
            lane._adopt_harness_plan("turn-2", expects_plan=True)    # 也不许抛
            assert lane_mod.PROBLEM_PLAN_ADOPT in panel._problems, panel._problems
        finally:
            panel.plan_state = original
            panel._clear_problem(lane_mod.PROBLEM_PLAN_ADOPT)
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_the_terminal_tail_still_runs_when_adoption_cannot_read_state(tmp_path):
    """采纳那一段炸掉，`on_terminal` 的尾部（门铃/记忆页/目标续作）照样跑完（F4）。"""
    from pet.assistant import harness_session as session_mod
    from tests.test_assistant_harness_attachments import _terminal_view

    panel, _service, cfg = _panel(tmp_path)
    try:
        cfg.set("assistant_harness_engine", session_mod.ENGINE_STDIO)
        plan_mode.enter(cfg, panel._current_session_id())
        lane = lane_mod.HarnessLane(panel)
        reached = []
        panel.goal_autocontinue.terminal = lambda _lane, view: reached.append(view)

        def boom():
            raise RuntimeError("plan_state 炸了")

        panel.plan_state = boom
        lane.on_terminal(_terminal_view(lane))       # 不许抛
        assert reached, "终态尾部的目标续作被采纳那一段拖死了"
    finally:
        panel.deleteLater()
        _pump_deferred()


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


def test_the_terminal_hands_the_plan_fact_to_adoption(tmp_path):
    """`on_terminal` 把这条事实交给 adopt，而不是让 adopt 去猜（F2 的边界）。"""
    from types import SimpleNamespace

    from pet.assistant import harness_session as session_mod
    from pet.assistant.harness_projection import ToolRow
    from tests.test_assistant_harness_attachments import _terminal_view

    panel, _service, cfg = _panel(tmp_path)
    try:
        cfg.set("assistant_harness_engine", session_mod.ENGINE_STDIO)
        plan_mode.enter(cfg, panel._current_session_id())
        panel.goal_autocontinue.terminal = lambda *_args: None
        lane = lane_mod.HarnessLane(panel)
        seen = []
        lane._adopt_harness_plan = lambda turn_id="", **options: seen.append(
            (turn_id, options.get("expects_plan")))

        lane.turn = SimpleNamespace(harness_turn_id="turn-2")
        view = _terminal_view(lane)
        view.tools = (ToolRow(operation_id="op-plan", tool_name="plan.update",
                              turn_id="turn-2"),)
        lane.on_terminal(view)

        assert seen == [("turn-2", True)], seen
    finally:
        panel.deleteLater()
        _pump_deferred()


# ------------------------------------------------------------------ F2 续：问题行不许常驻
def test_a_turn_without_a_plan_update_clears_the_problem_left_by_an_earlier_turn(tmp_path):
    """上一轮留下的「计划没能上卡」不许常驻到下一轮：本轮没有 `plan.update` 证据就收掉。

    现场：第一轮真的写了计划却没进投影 → 常显问题行；之后用户每发一轮普通对话，那一行
    都还在屏上——它说的是**上一轮**的事，本轮一个字都没写过计划。
    """
    panel, _service, cfg = _panel(tmp_path)
    try:
        session_id = panel._current_session_id()
        plan_mode.enter(cfg, session_id)
        lane = lane_mod.HarnessLane(panel)
        lane.plan_snapshot = lambda: _PlanSnapshot(["上一轮的计划"], turn_id="turn-1")
        lane._adopt_harness_plan("turn-2", expects_plan=True)
        assert _pump_until(
            lambda: lane_mod.PROBLEM_PLAN_ADOPT in panel._problems, 2.0), panel._problems
        _pump_deferred()

        # 第二轮：终态说这一轮没有 `plan.update`。
        lane2 = lane_mod.HarnessLane(panel)
        lane2.plan_snapshot = lambda: _PlanSnapshot(["上一轮的计划"], turn_id="turn-1")
        lane2._adopt_harness_plan("turn-3", expects_plan=False)
        _pump_deferred()

        assert lane_mod.PROBLEM_PLAN_ADOPT not in panel._problems, (
            "本轮没有 plan.update 证据，上一轮那条问题行还常驻在屏上", panel._problems)
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_a_plan_that_is_still_missing_is_not_cleared_by_that_cleanup(tmp_path):
    """反向：本轮真的写了计划、投影却一直认不出 —— 问题行必须还在（不许借收口洗掉真丢失）。"""
    panel, _service, cfg = _panel(tmp_path)
    try:
        session_id = panel._current_session_id()
        plan_mode.enter(cfg, session_id)
        lane = lane_mod.HarnessLane(panel)
        lane.plan_snapshot = lambda: _PlanSnapshot(["上一轮的计划"], turn_id="turn-1")
        lane._adopt_harness_plan("turn-2", expects_plan=True)
        assert _pump_until(
            lambda: lane_mod.PROBLEM_PLAN_ADOPT in panel._problems, 2.0), panel._problems

        lane2 = lane_mod.HarnessLane(panel)
        lane2.plan_snapshot = lambda: _PlanSnapshot(["上一轮的计划"], turn_id="turn-1")
        lane2._adopt_harness_plan("turn-3", expects_plan=True)
        assert _pump_until(lambda: True, 0.3)
        _pump_deferred()

        assert lane_mod.PROBLEM_PLAN_ADOPT in panel._problems, panel._problems
    finally:
        panel.deleteLater()
        _pump_deferred()
