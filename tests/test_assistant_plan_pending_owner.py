# -*- coding: utf-8 -*-
"""延迟计划派发的归属：批准属于哪一个线上会话/分支/上下文代次。

复审 P1-04：待派发槽位原先只记 `(本地会话 id, revision)`。同一本地会话下切到另一个
线上会话 B 时，本地 id 与版本都没有变，A 的批准会在收口后的零延迟回调里派发到 B。
"""

from __future__ import annotations

import os
from types import SimpleNamespace

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication  # noqa: E402

from pet.assistant import harness_lane as lane_mod  # noqa: E402
from pet.assistant import harness_session as session_mod  # noqa: E402
from pet.assistant import plan_mode  # noqa: E402
from pet.assistant.panel import APPROVED_PLAN_INSTRUCTION  # noqa: E402
from pet.assistant.turn_queue import ComposerOwner  # noqa: E402
from pet.harness_client import SessionIdentity  # noqa: E402
from tests.test_assistant_panel import _panel, _pump_deferred, _pump_until  # noqa: E402


app = QApplication.instance() or QApplication([])


class _FakeLane:
    """面板接线替身：只替换发送边界，记录收到的 owner 与线上目标。"""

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

    def restore_recent_on_startup(self) -> bool:
        """接管启动恢复（替身不自动导航，与真 lane 的"已接手"返回值同形）。"""
        return True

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

    def has_active_dispatch(self) -> bool:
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


def _awaiting_plan_panel(tmp_path):
    panel, _service, cfg = _panel(tmp_path)
    cfg.set("assistant_harness_engine", "pipe")
    lane = _FakeLane()
    panel._harness_lane = lane
    session_id = panel._current_session_id()
    plan_mode.enter(cfg, session_id)
    snapshot = plan_mode.submit(cfg, session_id, ("读取现有说明", "核对目录清单"))
    assert snapshot.state == plan_mode.STATE_AWAITING_APPROVAL
    return panel, lane, cfg, session_id


def _approve_while_busy(panel) -> None:
    panel._set_busy(True)
    said = panel.approve_plan()
    assert "等它收口" in said, said
    assert panel._pending_plan_start is not None


def _drain_zero_delay_callbacks() -> None:
    app.processEvents()
    _pump_until(lambda: False, 0.05)


def test_switching_online_session_while_pending_never_submits_to_b(tmp_path):
    panel, lane, cfg, session_id = _awaiting_plan_panel(tmp_path)
    try:
        _approve_while_busy(panel)
        panel._set_busy(False)          # 自然收口，排定零延迟回调
        lane.online = "session:B"       # 回调执行前切到同本地会话 P 下的 B
        lane._context_epoch += 1
        slot_after_switch = panel._pending_plan_start
        _drain_zero_delay_callbacks()

        assert lane.sent == [], f"A 的批准被发到了 B：{lane.sent}"
        assert slot_after_switch is None, "换线上会话后待派发槽位没有撤掉"
        stored = plan_mode.snapshot(cfg, session_id)
        assert (stored.state, stored.status, stored.revision) == (
            plan_mode.STATE_EXECUTING, plan_mode.STATUS_APPROVED, 1)
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_same_session_fork_while_pending_never_submits(tmp_path):
    panel, lane, _cfg, _session_id = _awaiting_plan_panel(tmp_path)
    try:
        _approve_while_busy(panel)
        panel._set_busy(False)
        lane.branch = "branch:fork"
        slot_after_switch = panel._pending_plan_start
        _drain_zero_delay_callbacks()

        assert lane.sent == [], f"A 分支的批准被发到了 fork 分支：{lane.sent}"
        assert slot_after_switch is None
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_context_generation_change_with_same_owner_never_submits(tmp_path):
    panel, lane, _cfg, _session_id = _awaiting_plan_panel(tmp_path)
    try:
        _approve_while_busy(panel)
        panel._set_busy(False)
        panel._load_session()           # 同一 owner 重读：上下文代次前进
        lane._context_epoch += 1
        slot_after_reload = panel._pending_plan_start
        _drain_zero_delay_callbacks()

        assert lane.sent == [], f"旧上下文代次的批准被派发了：{lane.sent}"
        assert slot_after_reload is None
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_stopped_or_reentered_old_callback_never_submits(tmp_path):
    panel, lane, _cfg, _session_id = _awaiting_plan_panel(tmp_path)
    try:
        _approve_while_busy(panel)
        panel._set_busy(False)
        panel._drop_pending_plan_start()
        _drain_zero_delay_callbacks()
        panel._start_pending_plan()     # 旧回调重入
        panel._start_pending_plan()

        assert lane.sent == []
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_same_owner_same_version_starts_once_and_carries_owner(tmp_path):
    panel, lane, _cfg, _session_id = _awaiting_plan_panel(tmp_path)
    try:
        _approve_while_busy(panel)
        panel._set_busy(False)
        assert _pump_until(lambda: len(lane.sent) == 1), panel.state_text()
        first = lane.sent[0]
        assert first["text"] == APPROVED_PLAN_INSTRUCTION
        assert first["online"] == "session:A"
        assert first["queue_owner"] == ComposerOwner("session:A", "branch:main")

        panel._start_pending_plan()
        panel._start_pending_plan()
        panel._set_busy(False)
        _drain_zero_delay_callbacks()
        assert len(lane.sent) == 1, f"同一 owner 同一版本启动了多次：{lane.sent}"
    finally:
        panel.deleteLater()
        _pump_deferred()


class _ClientStub:
    instance_id = "instance:plan-owner"
    instance_epoch = 1
    failure = None

    def __init__(self) -> None:
        self.routes: list = []

    def subscribe(self, callback):
        self.routes.append(callback)

        def unsubscribe():
            if callback in self.routes:
                self.routes.remove(callback)

        return unsubscribe

    def call(self, method, _params):
        if method == "history.memorySources":
            return {"kind": "historyMemorySources", "sources": []}
        raise AssertionError(method)

    def list_all_sessions(self, **_kwargs):
        return []


class _TurnStub:
    def __init__(self, text, kwargs, client, identity) -> None:
        self.text = str(text)
        self.kwargs = dict(kwargs)
        self.context = kwargs.get("context")
        self.client = client
        self.identity = identity
        self.submission = SimpleNamespace(payload={})
        self.harness_turn_id = f'turn:{kwargs["turn_id"]}'
        self.submitted = False
        self.started = False

    def submit(self):
        self.submitted = True

    def start(self):
        self.started = True

    def close(self):
        pass

    def cancel(self):
        pass


class _AssistantStub:
    def __init__(self, workspace, identity) -> None:
        self.workspace = str(workspace)
        self.model_limits = {}
        self.identity_result = identity
        self.client_obj = _ClientStub()
        self.turns: list = []

    def client(self):
        return self.client_obj

    def identity(self, session_id):
        return self.identity_result

    def available(self):
        return True

    def unavailable_reason(self):
        return ""

    def submit_refusal(self):
        return ""

    def submit_turn(self, text, **kwargs):
        turn = _TurnStub(text, kwargs, self.client_obj, self.identity_result)
        self.turns.append(turn)
        return turn

    def close(self):
        pass


@pytest.mark.parametrize("identity_override", ["session", "branch"])
def test_send_boundary_rechecks_turn_identity(tmp_path, identity_override):
    panel, _service, cfg = _panel(tmp_path)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    cfg.set("assistant_harness_engine", "pipe")
    cfg.set("assistant_harness_root", str(tmp_path / "harness-store"))
    cfg.set("chat_agent_write_root", str(workspace))
    cfg.set("chat_memory_enabled", False)
    session_id = panel._current_session_id()
    plan_mode.enter(cfg, session_id)
    plan_mode.submit(cfg, session_id, ("读取现有说明",))
    lane = lane_mod.HarnessLane(panel)
    owner_session = session_mod.session_token(session_id)
    if identity_override == "session":
        wrong = SessionIdentity("profile:plan", "backend:plan", "session:B",
                                session_mod.BRANCH_DEFAULT)
    else:
        wrong = SessionIdentity("profile:plan", "backend:plan", owner_session,
                                "branch:fork")
    assistant = _AssistantStub(workspace, wrong)
    lane._assistant = assistant
    panel._harness_lane = lane
    try:
        said = panel.approve_plan()
        assert "这一轮没有启动" in said, said
        assert panel._approved_plan_turn is None
        assert all(not turn.submitted for turn in assistant.turns)
        assert all(not turn.started for turn in assistant.turns)
        stored = plan_mode.snapshot(cfg, session_id)
        assert (stored.state, stored.status) == (
            plan_mode.STATE_EXECUTING, plan_mode.STATUS_APPROVED)
    finally:
        lane_mod.close_lane(panel)
        panel.deleteLater()
        _pump_deferred()
