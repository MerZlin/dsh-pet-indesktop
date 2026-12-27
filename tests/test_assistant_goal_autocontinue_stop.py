# -*- coding: utf-8 -*-
"""自动续作在**装配准备中**被停止：目标必须当场落进停止决定，不能再被事件复活。

缺陷原状（2026-12-14，Astra F4）：`_advance` 一进门先清 `_pending`，`_advance_one`
在 submit 前把目标从等待区摘掉，而 `_active` 要等到受理之后才登记。于是
`send_text` 的准备阶段泵事件循环时用户按停止，`user_stop` 三个地方都找不到这条目标。
准备被中断后 `lane.send_text` 只返回 `False`（没有 rejection、也没有 ACK），
`goal_continue.submit` 把它归为 `retry_after=True`；下一次 Show / `reconsider` /
用户回合就把这条已经被叫停的目标重新排回来提交一次。

这些用例用真正的面板装配路径（`_run_on_worker` 的嵌套事件循环）和线程屏障停在
`harness_context.build` 上：屏障由 worker 线程发排队信号回到 GUI 线程，由用例在
"装配正在进行"这一刻替用户按停止，不靠固定 sleep 猜时序。
"""

from __future__ import annotations

import os
import threading
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402
from PySide6.QtCore import QObject, Signal  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from pet.assistant import goal_autocontinue as auto  # noqa: E402
from pet.assistant import harness_context  # noqa: E402
from pet.assistant.harness_session import Submission  # noqa: E402
from tests import test_assistant_goal_continue_window as store  # noqa: E402
from tests import test_goal_records_product_regressions as regr  # noqa: E402
from tests.test_assistant_fail_closed_dispatch import (  # noqa: E402
    _harness_panel, _plan_lane, _release,
)

GOAL = store.GOAL
TURN = store.TURN
_REPLY = {
    "goalId": GOAL, "storedRevision": 3, "status": "active",
    "decision": "continue", "uncovered": ["check"],
}


class _AssemblyBarrier(QObject):
    """把 `harness_context.build` 卡在装配中；`entered` 从 worker 排队回 GUI 线程。"""

    entered = Signal()

    def __init__(self) -> None:
        super().__init__()
        self.release = threading.Event()
        self.calls = 0

    def wait_in_assembly(self, original):
        def build(*args, **kwargs):
            self.calls += 1
            self.entered.emit()
            if not self.release.wait(10.0):
                raise AssertionError("装配屏障没有被放行")
            return original(*args, **kwargs)
        return build


class _GuiAction(QObject):
    """在 GUI 线程里（装配的嵌套事件循环中）执行用例替用户做的那一下。"""

    def __init__(self, action) -> None:
        super().__init__()
        self._action = action
        self.ran = False

    def run(self) -> None:
        self.ran = True
        self._action()


@pytest.fixture
def dispatch(tmp_path, monkeypatch):
    panel, _, _ = _harness_panel(tmp_path)
    lane, assistant = _plan_lane(panel, tmp_path)
    lane.session_id = store.SESSION
    lane._bound_panel_session_id = panel._current_session_id()
    assistant._client = assistant.client()
    assistant.refuse_next = False
    assistant.client().hello = SimpleNamespace(
        instance_facts=SimpleNamespace(workspace_id="ws:window"))
    connection = SimpleNamespace(
        client=assistant.client, store_root=str(store._store(tmp_path, long=False)))
    original = assistant.submit_turn

    def prepare(text, **kwargs):
        turn = original(text, **kwargs)
        turn.submission = Submission(
            assistant.identity(kwargs["session_id"]), "submission:test",
            kwargs.get("payload_extra"))
        turn.submit = lambda: None
        return turn

    assistant.submit_turn = prepare
    panel.config.set("assistant_goal_autocontinue", True)
    read_reply = dict(_REPLY)

    def read(method, params):
        if method == "goal.read":
            return dict(read_reply, goalId=params["goalId"])
        if method == "goal.list":
            return {"goals": []}
        if method == "history.memorySources":
            return {"kind": "historyMemorySources", "sources": []}
        if method == "history.invalidate":
            return {"kind": "historyInvalidated", "invalidated": True}
        raise AssertionError(method)

    assistant.client().call = read
    work = []
    monkeypatch.setattr(auto, "goal_connection", lambda owner: connection)
    monkeypatch.setattr(auto, "run_action",
                        lambda action, receive: work.append((action, receive)))
    lane.last_view = regr._view(TURN)
    lane.turn = None
    try:
        yield panel, lane, assistant, connection, work
    finally:
        try:
            lane_mod = __import__("pet.assistant.harness_lane", fromlist=["close_lane"])
            lane_mod.close_lane(panel)
        except Exception:
            pass
        _release(panel)


def _drain(work, rounds=8):
    """有界执行 `run_action` 排下的工作并排空 GUI；返回执行轮数。"""
    done = 0
    while work and done < rounds:
        action, receive = work.pop(0)
        receive(action(), "")
        QApplication.processEvents()
        done += 1
    return done


def _queue_goal(controller):
    controller._defer(GOAL, TURN, 0)


def test_stop_during_goal_assembly_is_persistent_and_never_requeued(dispatch, monkeypatch):
    panel, lane, assistant, _connection, work = dispatch
    controller = panel.goal_autocontinue
    original_build = harness_context.build
    barrier = _AssemblyBarrier()
    seen = {}

    def stop_while_assembling():
        seen["preparing"] = panel.preparing_attachments()
        seen["stop_ran"] = True
        panel.stop_message()
        seen["pending_after_stop"] = controller._pending
        seen["stop_reason"] = controller._stop_reasons.get(GOAL)
        barrier.release.set()

    action = _GuiAction(stop_while_assembling)
    barrier.entered.connect(action.run)
    monkeypatch.setattr(harness_context, "build", barrier.wait_in_assembly(original_build))

    _queue_goal(controller)
    try:
        controller.reconsider()
        assert work, "reconsider 应当先按当前事实读回目标"
        _drain(work)
        assert action.ran and seen.get("stop_ran"), "装配没有被屏障拦住或没有执行停止"
        assert seen["preparing"] is True, "停止应当发生在装配进行中"
        assert barrier.calls == 1
        assert assistant.attempts == [], "停止后的准备被中断，没有进入引擎提交"
        assert seen["stop_reason"] == auto._USER_STOPPED
        assert controller._pending is None
        assert GOAL not in controller._deferred
        assert GOAL not in controller._overflow and GOAL not in controller._refused
        assert controller.status(GOAL) == ("", auto._USER_STOPPED, False)

        # 跨 Show / reconsider / 下一用户回合都保持停止，不得复排。
        controller.reconsider()
        _drain(work)
        panel.hide()
        panel.show()
        QApplication.processEvents()
        controller.user_message()
        controller.reconsider()
        QApplication.processEvents()
        _drain(work)
        assert assistant.attempts == []
        assert controller.status(GOAL) == ("", auto._USER_STOPPED, False)
        assert GOAL not in controller._deferred and GOAL not in controller._overflow
    finally:
        barrier.release.set()


def test_stop_before_assembly_also_stays_stopped(dispatch):
    panel, lane, assistant, _connection, work = dispatch
    controller = panel.goal_autocontinue
    _queue_goal(controller)
    panel.stop_message()
    assert controller.status(GOAL) == ("", auto._USER_STOPPED, False)
    assert GOAL not in controller._deferred
    controller.reconsider()
    QApplication.processEvents()
    _drain(work)
    assert assistant.attempts == []
    controller.user_message()
    controller.reconsider()
    QApplication.processEvents()
    _drain(work)
    assert assistant.attempts == []
    assert controller.status(GOAL) == ("", auto._USER_STOPPED, False)


def test_stop_after_acceptance_ends_the_active_goal_and_persists(dispatch):
    panel, lane, assistant, _connection, work = dispatch
    controller = panel.goal_autocontinue
    _queue_goal(controller)
    controller.reconsider()
    _drain(work)
    assert len(assistant.turns) == 1, "未停止的自动续作应被受理一次"
    assert controller._active is not None and controller._active[0] == GOAL
    panel.stop_message()
    assert controller._stopped is True
    assert lane.turn is controller._active[1]
    cancelled = regr._view(controller._active[1].harness_turn_id)
    cancelled.terminal_state = auto.TERMINAL_CANCELLED
    lane.turn = None
    lane.last_view = cancelled
    controller.terminal(lane, cancelled)
    assert controller.status(GOAL) == ("", auto._INTERRUPTED, False)
    before = len(assistant.attempts)
    controller.reconsider()
    QApplication.processEvents()
    _drain(work)
    panel.hide()
    panel.show()
    controller.user_message()
    controller.reconsider()
    QApplication.processEvents()
    _drain(work)
    assert len(assistant.attempts) == before
    assert controller.status(GOAL) == ("", auto._INTERRUPTED, False)


def test_transient_prepare_failure_without_stop_still_retries_on_event(dispatch, monkeypatch):
    """对照：没有用户停止的本地装配失败仍是暂拒，Show/reconsider 后允许重试。"""
    panel, lane, assistant, _connection, work = dispatch
    controller = panel.goal_autocontinue
    original_build = harness_context.build
    failed = {"count": 0}

    def flaky(*args, **kwargs):
        if failed["count"] == 0:
            failed["count"] += 1
            raise RuntimeError("临时装配失败")
        return original_build(*args, **kwargs)

    monkeypatch.setattr(harness_context, "build", flaky)
    _queue_goal(controller)
    controller.reconsider()
    _drain(work)
    assert failed["count"] == 1
    assert GOAL not in controller._stop_reasons, "暂拒不能被写成永久停因"
    assert GOAL in controller._deferred and GOAL in controller._awaiting_event
    assert assistant.attempts == []

    controller.reconsider()          # Show/reconsider 解锁等事件闸，重读后重试
    _drain(work)
    assert len(assistant.turns) == 1, "连接/本地暂拒仍应在下一次真实事件后重试"
    assert controller.status(GOAL) == (auto._IN_TURN, "", True)
