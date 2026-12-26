# -*- coding: utf-8 -*-
"""F2 回归：批准的持久事实与普通发送/重试/目标续作必须读同一 owner 与版本。

缺陷原状：A 批准落在共用的本地会话 P 上（`executing`），切到同 P 的线上会话 B
或 fork 分支后，B 的普通回合仍从 P 读 `executing`，却从 B 的投影取步骤，上下文
因此把未经批准的 B 步骤称为"已获用户批准"。
"""

from __future__ import annotations

import os
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication  # noqa: E402

from pet.assistant import harness_context as context_mod  # noqa: E402
from pet.assistant import harness_lane as lane_mod  # noqa: E402
from pet.assistant import harness_session as session_mod  # noqa: E402
from pet.assistant import message_recall  # noqa: E402
from pet.assistant import plan_mode as pm  # noqa: E402
from pet.assistant.harness_projection import PlanItem, PlanSnapshot as ProjectionPlan  # noqa: E402
from pet.assistant.turn_queue import ComposerOwner  # noqa: E402
from tests.test_assistant_panel import _panel, _pump_deferred  # noqa: E402

app = QApplication.instance() or QApplication([])

A_STEPS = ("A-step-1", "A-step-2")


class _OwnerLane:
    """面板接线替身：只提供归属与发送记录。"""

    def __init__(self, online: str = "session:A", branch: str = "branch:main") -> None:
        self.online = online
        self.branch = branch
        self._context_epoch = 0
        self.sent: list = []
        self._assistant = None
        self.turn = None
        self._history_pager = None

    def harness_session_id(self) -> str:
        return self.online

    def composer_owner(self) -> ComposerOwner:
        return ComposerOwner(self.online, self.branch)

    def clear_turn_context(self) -> None:
        self._context_epoch += 1

    def clear_history_pager(self) -> None:
        pass

    def clear_steer_receipts(self) -> None:
        pass

    def can_keep_running_on_close(self) -> bool:
        return False

    def plan_items(self) -> tuple:
        return ()

    def assistant(self):
        return None

    def owns_session(self, _session_id, **_kwargs) -> bool:
        return False

    def can_reconnect(self) -> bool:
        return False

    def session_metas(self) -> list:
        return []

    def send_text(self, text, *, approved_plan=None, queue_owner=None, **_kwargs) -> bool:
        self.sent.append({
            "online": self.online,
            "branch": self.branch,
            "text": str(text),
            "approved_plan": approved_plan,
            "queue_owner": queue_owner,
        })
        return True


def _projection(steps, *, event_id: str = "event:plan", sequence: int = 4,
                turn_id: str = "turn:plan") -> ProjectionPlan:
    return ProjectionPlan(
        items=tuple(PlanItem(str(index), text, "pending")
                    for index, text in enumerate(steps, start=1)),
        event_id=event_id,
        sequence=sequence,
        turn_id=turn_id,
    )


def _approved_panel(tmp_path):
    panel, _service, cfg = _panel(tmp_path)
    cfg.set("assistant_harness_engine", "pipe")
    lane = _OwnerLane("session:A", "branch:main")
    panel._harness_lane = lane
    session_id = panel._current_session_id()
    pm.enter(cfg, session_id)
    pm.submit(cfg, session_id, A_STEPS)
    said = panel.approve_plan()
    assert "计划已批准" in said, said
    assert pm.snapshot(cfg, session_id).state == pm.STATE_EXECUTING
    return panel, cfg, session_id, lane


def _context(cfg, panel, plan_mode_text, plan=None):
    return context_mod.build(
        cfg, session=panel.session, user_text="普通问题",
        plan=plan, plan_mode_text=plan_mode_text)


def _cleanup(panel) -> None:
    panel.deleteLater()
    _pump_deferred()


def test_approval_binding_persists_owner_version_and_checks_projection(tmp_path):
    panel, cfg, session_id, _lane = _approved_panel(tmp_path)
    try:
        stored = pm.snapshot(cfg, session_id)
        assert stored.approval is not None
        assert (stored.approval.revision, stored.approval.owner_session,
                stored.approval.owner_branch) == (1, "session:A", "branch:main")
        assert pm.approval_matches(
            stored, owner=ComposerOwner("session:A", "branch:main")) is True
        assert pm.approval_matches(
            stored, owner=ComposerOwner("session:B", "branch:main")) is False
        assert pm.approval_matches(
            stored, owner=ComposerOwner("session:A", "branch:fork")) is False
        assert pm.projection_matches_approval(stored, _projection(A_STEPS)) is True
        assert pm.projection_matches_approval(stored, _projection(("B-step",))) is False
        assert pm.projection_matches_approval(stored, None) is False
        artifact = stored.path.read_text(encoding="utf-8")
        assert '"approval"' in artifact and '"owner_session": "session:A"' in artifact
    finally:
        _cleanup(panel)


def test_b_ordinary_send_on_shared_p_never_claims_execution(tmp_path):
    panel, cfg, _session_id, lane = _approved_panel(tmp_path)
    try:
        lane.online = "session:B"
        assert panel.plan_state() != pm.STATE_EXECUTING
        b_plan = _projection(("B-step",))
        context = _context(
            cfg, panel, pm.harness_instruction(panel.plan_state()), b_plan)
        assert "计划已获用户批准" not in context.text
        assert "B-step" in context.text
        # 即使状态读取被旧路径/探针判成 executing，未获批准的 B 投影也不得带执行说明。
        forged = _context(
            cfg, panel, pm.harness_instruction(pm.STATE_EXECUTING), b_plan)
        assert "计划已获用户批准" not in forged.text
        assert "B-step" in forged.text
    finally:
        _cleanup(panel)


def test_fork_ordinary_send_never_inherits_executing(tmp_path):
    panel, cfg, session_id, lane = _approved_panel(tmp_path)
    try:
        lane.branch = "branch:fork"
        assert panel.plan_state() != pm.STATE_EXECUTING
        message_recall.remember_branch(
            cfg, session_mod.session_token(session_id), "branch:fork")
        a_plan = _projection(A_STEPS)
        context = _context(
            cfg, panel, pm.harness_instruction(pm.STATE_EXECUTING), a_plan)
        assert "计划已获用户批准" not in context.text
        assert "A-step-1" in context.text
    finally:
        _cleanup(panel)


def test_same_owner_approved_execution_is_preserved(tmp_path):
    panel, cfg, _session_id, _lane = _approved_panel(tmp_path)
    try:
        assert panel.plan_state() == pm.STATE_EXECUTING
        a_plan = _projection(A_STEPS)
        context = _context(
            cfg, panel, pm.harness_instruction(panel.plan_state()), a_plan)
        assert "计划已获用户批准" in context.text
        assert all(step in context.text for step in A_STEPS)
        snapshot = panel._plan_snapshot()
        assert snapshot is not None and snapshot.can_execute_plan
        explicit = context_mod.build(
            cfg, session=panel.session, user_text="按已批准计划开始执行。",
            plan=None,
            plan_mode_text=pm.render_for_prompt(snapshot, harness=True))
        assert "计划已获用户批准" in explicit.text
        assert all(step in explicit.text for step in A_STEPS)
    finally:
        _cleanup(panel)


def test_b_awaiting_or_off_projection_has_no_execution_instruction(tmp_path):
    for state in (pm.STATE_AWAITING_APPROVAL, pm.STATE_OFF):
        panel, _service, cfg = _panel(tmp_path / state)
        try:
            cfg.set("assistant_harness_engine", "pipe")
            panel._harness_lane = _OwnerLane("session:B", "branch:main")
            session_id = panel._current_session_id()
            if state == pm.STATE_AWAITING_APPROVAL:
                pm.enter(cfg, session_id)
                pm.submit(cfg, session_id, ("B-step",))
            assert panel.plan_state() == state
            instruction = pm.harness_instruction(panel.plan_state())
            assert "计划已获用户批准" not in instruction
            b_plan = _projection(("B-step",))
            context = _context(cfg, panel, instruction, b_plan)
            assert "计划已获用户批准" not in context.text
            forged = _context(
                cfg, panel, pm.harness_instruction(pm.STATE_EXECUTING), b_plan)
            assert "计划已获用户批准" not in forged.text
            assert "B-step" in forged.text
        finally:
            _cleanup(panel)


class _SendAssistant:
    workspace = ""

    def available(self) -> bool:
        return True

    def unavailable_reason(self) -> str:
        return ""

    def submit_refusal(self) -> str:
        return ""

    def client(self):
        return None

    def identity(self, _session_id):
        return None


def test_send_retry_and_goal_continuation_read_same_branch_version(tmp_path):
    panel, cfg, session_id, _lane = _approved_panel(tmp_path)
    try:
        lane = lane_mod.HarnessLane(panel)
        lane._assistant = _SendAssistant()
        lane.session_id = "session:B"
        lane._bound_panel_session_id = session_id
        panel._harness_lane = lane
        lane._plan_for_context = lambda: _projection(("B-step",))
        captured = []

        def capture(context, display_text, **kwargs):
            captured.append((context, kwargs))
            return False

        lane._dispatch = capture

        lane._last = {"user_text": "B question", "display_text": "B question",
                      "original_user_text": None}
        lane._last_origin = lane._context_token()
        assert lane.retry_turn() is False
        retry_context = captured[-1][0]
        assert "计划已获用户批准" not in retry_context.text
        assert "B-step" in retry_context.text
        panel._set_busy(False)

        lane.send_text("B ordinary")
        send_context = captured[-1][0]
        assert "计划已获用户批准" not in send_context.text
        assert "B-step" in send_context.text
        panel._set_busy(False)

        lane.send_text(
            "继续目标", goal_continuation={"goalId": "goal:1", "expectedRevision": 1})
        goal_context = captured[-1][0]
        assert "计划已获用户批准" not in goal_context.text
        assert "B-step" in goal_context.text
    finally:
        _cleanup(panel)
