# -*- coding: utf-8 -*-
"""目标自动续作被本地暂拒：留在有界等待区，等真实事件再按 goal.read 重试。

Astra P1-05：本地提交被暂拒（`retry_after`）后，`_advance_one` 把目标放回 `_deferred`，
`_advance` 的 `finally` 当场又 `_drain_deferred` → `goal.read` → 再次暂拒，不需要任何
新的用户事件就会持续读取和提交；带基准回合时还会对任意失败立即再 submit 一次。

这里不需要真实引擎进程：用最小面板 + 固定 GoalCard，保留真实的
`_advance / _advance_one / _after_decision / _drain_deferred` 与队列判据，只替换
`goal.read` 和 `submit` 两个边界。
"""

from __future__ import annotations

import os
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication  # noqa: E402

from pet.assistant import goal_autocontinue as auto  # noqa: E402
from pet.assistant import goal_continue  # noqa: E402
from pet.assistant.goal_continue import Refusal  # noqa: E402
from tests import test_goal_records_product_regressions as regr  # noqa: E402

GOAL = "goal:a"
BASIS = "turn:basis"
_REPLY = {
    "goalId": GOAL, "storedRevision": 3, "status": "active",
    "decision": "continue", "uncovered": ["check"],
}


def _close(app, panel):
    panel.close()
    app.processEvents()


def _scenario():
    app, panel, goal, lane = regr._scenario(config=regr._Switch(True))
    # 先排掉建面板时 `panel.show()` 留下的 Show 事件（它是真实的明确事件）。
    for _ in range(3):
        QApplication.processEvents()
    return app, panel, goal, lane


@contextmanager
def _transient_refusal(panel):
    """把读与提交替换成边界：每次读取计一次，每次提交只返回本地暂拒。"""
    work, reads, attempts = [], [], []
    reply = dict(_REPLY)

    def read(method, params):
        assert method == "goal.read"
        reads.append(params["goalId"])
        return dict(reply, goalId=params["goalId"])

    def submit(owner, connection, card, **kwargs):
        attempts.append((card.goal_id, kwargs.get("after_turn")))
        return False, Refusal("当前对话还在处理上一轮，请等它结束后再继续目标。",
                              retry_after=True)

    panel.client.call = read
    with patch.object(auto, "goal_connection", return_value=panel.connection), \
            patch.object(auto, "run_action",
                         side_effect=lambda action, receive: work.append((action, receive))), \
            patch.object(auto, "submit", side_effect=submit):
        yield work, reads, attempts


def _drain(work, limit=8):
    """有界地执行 run_action 排下的工作并排空 GUI；返回执行了几轮。"""
    rounds = 0
    while work and rounds < limit:
        action, receive = work.pop(0)
        receive(action(), "")
        QApplication.processEvents()
        rounds += 1
    return rounds


def _start_waiting(goal, lane):
    view = regr._view(BASIS)
    lane.last_view = view
    goal._defer(GOAL, BASIS, 0)
    goal.reconsider()
    return view


def test_transient_refusal_does_not_busy_read_or_submit_until_an_event():
    app, panel, goal, lane = _scenario()
    try:
        with _transient_refusal(panel) as (work, reads, attempts):
            _start_waiting(goal, lane)
            assert len(work) == 1, "reconsider 应当按当前事实发起一次 goal.read"
            _drain(work, limit=8)
            assert reads == [GOAL], f"暂拒后在无任何事件时仍自动重读：{len(reads)} 次"
            assert attempts == [(GOAL, BASIS)], (
                f"暂拒后立即二次提交或反复提交：{len(attempts)} 次 {attempts}")
            assert work == [], "暂拒后还自动排着下一次读取"
            assert goal._pending is None
            assert GOAL in goal._deferred, "暂拒的目标必须留在有界等待区"
            assert getattr(goal, "_awaiting_event", set()) == {GOAL}
            for _ in range(7):
                QApplication.processEvents()
            assert _drain(work) == 0
            assert reads == [GOAL] and attempts == [(GOAL, BASIS)]
            assert goal.parked_state(GOAL), "等待中的目标必须有一句可见等待原因"
    finally:
        _close(app, panel)


def test_an_explicit_event_unlocks_one_fresh_read_and_attempt():
    app, panel, goal, lane = _scenario()
    try:
        with _transient_refusal(panel) as (work, reads, attempts):
            _start_waiting(goal, lane)
            _drain(work)
            assert reads == [GOAL] and attempts == [(GOAL, BASIS)]
            QApplication.processEvents()
            assert work == []

            goal.reconsider()                       # Show / reconsider 同一条现有事件路径
            assert len(work) == 1, "明确事件必须重新发起一次 goal.read"
            _drain(work)
            assert reads == [GOAL, GOAL], "重试前必须先按当前事实读回目标"
            assert attempts == [(GOAL, BASIS), (GOAL, BASIS)]
            assert work == [] and goal._pending is None
            # 这一次同样被暂拒：没有新事件时还是不许自转
            QApplication.processEvents()
            assert _drain(work) == 0
            assert reads == [GOAL, GOAL]
            assert attempts == [(GOAL, BASIS), (GOAL, BASIS)]
    finally:
        _close(app, panel)


def test_a_new_terminal_event_unlocks_the_waiting_goal():
    app, panel, goal, lane = _scenario()
    try:
        with _transient_refusal(panel) as (work, reads, attempts):
            _start_waiting(goal, lane)
            _drain(work)
            assert reads == [GOAL] and attempts == [(GOAL, BASIS)]

            goal._seen.append("turn:next")          # 白盒：不让普通回合的绑定发现抢这一拍
            regr._finish(lane, goal, regr._view("turn:next"))
            assert len(work) == 1, "新终态应当重读等待区里的目标"
            _drain(work)
            assert reads == [GOAL, GOAL]
            assert attempts == [(GOAL, BASIS), (GOAL, BASIS)]
    finally:
        _close(app, panel)


def test_a_new_user_turn_is_an_explicit_event_and_does_not_jump_ahead_of_it():
    app, panel, goal, lane = _scenario()
    try:
        with _transient_refusal(panel) as (work, reads, attempts):
            _start_waiting(goal, lane)
            _drain(work)
            assert reads == [GOAL] and attempts == [(GOAL, BASIS)]

            goal.user_message()
            assert work == [], "用户刚发送时不能抢在用户回合之前自动提交"
            assert getattr(goal, "_awaiting_event", set()) == set()
            goal._seen.append("turn:user")
            regr._finish(lane, goal, regr._view("turn:user"))
            assert len(work) == 1, "用户这一轮收口后按当前事实重读"
            _drain(work)
            assert reads == [GOAL, GOAL]
            assert attempts == [(GOAL, BASIS), (GOAL, BASIS)]
    finally:
        _close(app, panel)


def test_stopping_a_waiting_goal_clears_the_event_gate_and_does_not_retry():
    app, panel, goal, lane = _scenario()
    try:
        with _transient_refusal(panel) as (work, reads, attempts):
            _start_waiting(goal, lane)
            _drain(work)
            assert reads == [GOAL] and attempts == [(GOAL, BASIS)]
            goal.stop_goal(GOAL)
            assert getattr(goal, "_awaiting_event", set()) == set()
            QApplication.processEvents()
            assert _drain(work) == 0
            assert reads == [GOAL] and attempts == [(GOAL, BASIS)]
            assert goal.status(GOAL)[1] == auto._USER_STOPPED
    finally:
        _close(app, panel)


def test_a_plain_local_failure_with_a_basis_does_not_resubmit():
    app, panel, goal, lane = _scenario()
    try:
        view = regr._view(BASIS)
        lane.last_view = view
        lane.turn = None
        attempts = []

        def submit(owner, connection, card, **kwargs):
            attempts.append((card.goal_id, kwargs.get("after_turn")))
            return False, "读不到执行引擎的会话库：database is locked"

        with patch.object(auto, "goal_connection", return_value=panel.connection), \
                patch.object(auto, "submit", side_effect=submit):
            pending = (GOAL, lane, view, panel.client, 0, BASIS)
            goal._advance_one(pending, dict(_REPLY), "")
        assert attempts == [(GOAL, BASIS)], "非基准变化的本地失败不得立即二次提交"
        assert GOAL in goal._stop_reasons
    finally:
        _close(app, panel)


def test_a_confirmed_basis_change_retries_once_without_the_stale_basis():
    app, panel, goal, lane = _scenario()
    try:
        view = regr._view(BASIS)
        lane.last_view = view
        lane.turn = None
        attempts = []

        def submit(owner, connection, card, **kwargs):
            attempts.append((card.goal_id, kwargs.get("after_turn")))
            if len(attempts) == 1:
                return False, Refusal(goal_continue._NO_SETTLED_TURN, basis_changed=True)
            return True, ""

        with patch.object(auto, "goal_connection", return_value=panel.connection), \
                patch.object(auto, "submit", side_effect=submit):
            pending = (GOAL, lane, view, panel.client, 0, BASIS)
            goal._advance_one(pending, dict(_REPLY), "")
        assert attempts == [(GOAL, BASIS), (GOAL, None)], (
            "只有基准确实变化时才按目标自己的已结算回合再试一次")
    finally:
        _close(app, panel)


class _Lane:
    turn = None

    def __init__(self, client, accepted=False):
        self.client = client
        self.accepted = accepted
        self.sent = []

    def composer_owner(self):
        return regr._SCOPE

    def assistant(self):
        return SimpleNamespace(_client=self.client, root="")

    def send_text(self, body, **kwargs):
        self.sent.append((body, kwargs))
        return self.accepted


class _Owner:
    _busy = False
    goal_action_history = None

    def __init__(self, lane):
        self._harness_lane = lane

    def preparing_attachments(self):
        return False

    def state_text(self):
        return "本地准备失败"

    def _answer_bubble(self):
        return None


def _goal():
    return SimpleNamespace(
        goal_id=GOAL, revision=3, status="active", objective="复核差异",
        objective_label="", uncovered=["check"],
        criteria=lambda: [{"id": "check", "statement": "命令成功", "required": True}])


def test_submit_flags_basis_changed_only_when_the_settled_turn_differs(monkeypatch, tmp_path):
    client = SimpleNamespace()
    connection = SimpleNamespace(client=lambda: client, store_root=str(tmp_path))
    monkeypatch.setattr(goal_continue, "continuation_text", lambda view: "")
    current = {"view": regr._view('turn:new')}
    monkeypatch.setattr(goal_continue, "_previous_view",
                        lambda root, card, why=None: current["view"])

    lane = _Lane(client)
    accepted, reason = goal_continue.submit(
        _Owner(lane), connection, _goal(), automatic_number=1, after_turn=BASIS)
    assert not accepted and lane.sent == []
    assert reason == goal_continue._NO_SETTLED_TURN
    assert getattr(reason, "basis_changed", False) is True

    current["view"] = regr._view(BASIS)
    current["view"].body = '上一轮'
    lane = _Lane(client, accepted=False)
    accepted, reason = goal_continue.submit(
        _Owner(lane), connection, _goal(), automatic_number=1, after_turn=BASIS)
    assert not accepted and len(lane.sent) == 1
    assert getattr(reason, "retry_after", False) is True
    assert getattr(reason, "basis_changed", False) is False
