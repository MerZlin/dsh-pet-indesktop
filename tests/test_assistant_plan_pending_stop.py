# -*- coding: utf-8 -*-
"""停止之后，已批准计划的「等收口再派发」不许自己开出去（2026-12-10 P 修复）。

修前：忙时批准只把派发排到 `_set_busy(False)` 的 `singleShot` 上，槽位
`_pending_plan_start` 在停止路径里没人清。用户按下停止、这一轮收口，那个定时器
照旧把已批准计划派发出去。现在停止路径统一清槽位并留一条可见说明；计划本身、
批准状态与版本号一个字都不动（revision 不伪造）。
"""

from __future__ import annotations

from pet.assistant import harness_lane as lane_mod
from pet.assistant import plan_mode
from pet.assistant.panel import APPROVED_PLAN_INSTRUCTION
from pet.assistant.problem_notice import PROBLEM_PLAN_START
from tests.test_assistant_panel import _panel, _send, _pump_deferred, _pump_until, app


def _awaiting_plan(cfg, session_id):
    plan_mode.enter(cfg, session_id)
    snapshot = plan_mode.submit(cfg, session_id, ("读取现有说明", "核对目录清单"))
    assert snapshot.state == plan_mode.STATE_AWAITING_APPROVAL
    return snapshot


def _applied_contents(service):
    return [message.get("content") for messages, _config, _rid in service.sent
            for message in messages]


def test_stopping_the_turn_drops_the_pending_approved_plan_start(tmp_path):
    panel, service, cfg = _panel(tmp_path)
    try:
        session_id = panel._current_session_id()
        _awaiting_plan(cfg, session_id)
        rid = _send(panel, service, "先跑这一轮")

        said = panel.approve_plan()
        assert "等它收口" in said
        assert panel._pending_plan_start == (session_id, 1)

        panel.stop_message()
        assert panel._pending_plan_start is None
        assert PROBLEM_PLAN_START in panel._problems
        assert "没有自动开始" in panel.attachment_notice.text()

        service.stopped.emit(rid)
        assert _pump_until(lambda: not panel._busy)
        app.processEvents()
        _pump_until(lambda: False, 0.05)

        assert len(service.sent) == 1, "the stopped turn must not dispatch the approved plan"
        assert APPROVED_PLAN_INSTRUCTION not in _applied_contents(service)
        stored = plan_mode.snapshot(cfg, session_id)
        assert (stored.state, stored.status, stored.revision) == (
            plan_mode.STATE_EXECUTING, plan_mode.STATUS_APPROVED, 1)
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_the_stop_signal_alone_drops_the_pending_plan_start(tmp_path):
    panel, service, cfg = _panel(tmp_path)
    try:
        session_id = panel._current_session_id()
        _awaiting_plan(cfg, session_id)
        rid = _send(panel, service, "先跑这一轮")
        panel.approve_plan()
        assert panel._pending_plan_start is not None

        # 引擎侧停止只送来 `stopped(request_id)`：没有经过 `stop_message`。
        panel._on_stopped(rid)
        app.processEvents()

        assert panel._pending_plan_start is None
        assert PROBLEM_PLAN_START in panel._problems
        assert len(service.sent) == 1
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_lane_cancel_drops_the_pending_plan_start_only_after_it_is_sent(tmp_path):
    panel, service, cfg = _panel(tmp_path)
    try:
        session_id = panel._current_session_id()
        _awaiting_plan(cfg, session_id)
        _send(panel, service, "先跑这一轮")
        panel.approve_plan()
        assert panel._pending_plan_start == (session_id, 1)

        lane = lane_mod.HarnessLane(panel)

        class _Turn:
            harness_turn_id = "turn:live"

            def cancel(self):
                raise RuntimeError("引擎没收到")

        lane.turn = _Turn()
        assert lane.cancel() is True
        assert panel._pending_plan_start is None, (
            "once cancellation is dispatched, the approved plan must not auto-start")
        assert _pump_until(lambda: "取消失败" in panel.state_text())

        class _Accepted(_Turn):
            def cancel(self):
                self.called = True

        lane.turn = _Accepted()
        assert lane.cancel() is True
        assert panel._pending_plan_start is None
        assert PROBLEM_PLAN_START in panel._problems
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_an_approved_plan_still_starts_when_the_turn_settles_normally(tmp_path):
    panel, service, cfg = _panel(tmp_path)
    try:
        session_id = panel._current_session_id()
        _awaiting_plan(cfg, session_id)
        rid = _send(panel, service, "先跑这一轮")
        panel.approve_plan()
        assert panel._pending_plan_start == (session_id, 1)

        service.finished.emit(rid, "办好了")
        assert _pump_until(lambda: len(service.sent) == 2), panel.state_text()

        assert APPROVED_PLAN_INSTRUCTION in _applied_contents(service)
        assert panel._approved_plan_turn == (session_id, 1)
        assert PROBLEM_PLAN_START not in panel._problems
        stored = plan_mode.snapshot(cfg, session_id)
        assert (stored.status, stored.revision) == (plan_mode.STATUS_APPROVED, 1)
    finally:
        panel.deleteLater()
        _pump_deferred()
