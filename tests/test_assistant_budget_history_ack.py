# -*- coding: utf-8 -*-
"""Astra P2-01 / P2-02 修前红回归：ACK pending 的恢复入口与历史分页核对。

P2-01：追加预算写后 ACK 不确定留下 `_pending_submissions` 后，预算卡仍可点。
`grant_budget_top_up()` 与 `_continue_from_last()`（「不加预算，新开一轮」按钮走它）
会先创建 streaming 气泡并 `_set_busy(True)`，随后 `_dispatch()` 因 `_submit_blocked()`
直接返回 False，留下无 turn / 无线程的永久忙态。本文件用真实面板、真实 lane、
真实按钮点击与真实 `HarnessClient` 的写后超时固定该状态，断言再次点击两个按钮都：
无第二提交、无新增悬空气泡、busy 恢复、active request 清空、预算授权次数不增加。

P2-02：`_submit_blocked(page)` 只核对传入 page 的最近窗口（200 条事件）。
唯一匹配 intent 落在 seq=1 时，199/200 条窗口能命中，201 条窗口会把它挤出；
之后用户按「载入更早的消息」合并早页，`HistoryPager._apply()` 只更新事件和控件，
不重新核对 pending，拦截永久不去。本文件走真实 `refresh_transcript` /
`older_transcript` 与真实 `HistoryPager.start` / `_apply`，覆盖 199/200/201 边界、
跨页找到原 submission 解除拦截、错 submissionId / 错分支仍保持拦截。
"""
from __future__ import annotations

import os
import types
from types import SimpleNamespace

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication  # noqa: E402

from pet.assistant import harness_lane as lane_mod  # noqa: E402
from pet.assistant import harness_sessions  # noqa: E402
from pet.assistant.harness_session import Submission  # noqa: E402
from pet.harness_client import HarnessClient  # noqa: E402
from pet.harness_client.projection import durable_from_envelope  # noqa: E402

from tests.test_assistant_budget_top_up import _view  # noqa: E402
from tests.test_assistant_fail_closed_dispatch import (  # noqa: E402
    _harness_panel,
    _plan_lane,
)
from tests.test_assistant_panel import _pump_deferred  # noqa: E402

app = QApplication.instance() or QApplication([])


def _release(panel) -> None:
    lane_mod.close_lane(panel)
    panel.deleteLater()
    _pump_deferred()


# ---------------------------------------------------------------- P2-01
def _top_up_case(tmp_path, monkeypatch):
    """真实面板 + lane + 预算卡；第一次 action 提交走真 HarnessClient 写后超时。"""
    monkeypatch.setenv("PET_HARNESS_BIN", str(tmp_path / "no-harness.exe"))
    panel, _service, _cfg = _harness_panel(tmp_path)
    lane, assistant = _plan_lane(panel, tmp_path)
    assistant.refuse_next = False
    lane.last_view = _view()
    lane._last = {"user_text": "把文件读完", "display_text": "把文件读完"}
    lane._show_budget_top_up_card(lane.last_view)
    card = lane._top_up_card
    assert card is not None and card.action_button.isEnabled()

    writes: list[bytes] = []
    client = HarnessClient(SimpleNamespace(write=writes.append), request_timeout=0)
    client.hello = SimpleNamespace(instance_id="instance:test", instance_epoch=1)
    original = assistant.submit_turn
    first_submissions: list[Submission] = []

    def first(text, **kwargs):
        turn = original(text, **kwargs)
        assistant.submit_turn = original
        submission = Submission(
            assistant.identity(kwargs["session_id"]),
            "submission:topup-first",
            {"text": text},
        )
        first_submissions.append(submission)
        turn.submission = submission
        turn.submit = lambda: client.submit(submission)
        return turn

    assistant.submit_turn = first
    return panel, lane, assistant, card, writes, first_submissions


def _first_top_up_times_out(panel, lane, assistant, card, writes, submissions):
    """点第一次追加预算：请求写出但 ACK 超时，得到真实 pending 状态。"""
    card.action_button.click()
    assert len(writes) == 1, "第一次追加预算必须写出恰好一条 session.submit"
    assert len(submissions) == 1
    identity = submissions[0].identity
    assert getattr(panel, "_pending_submissions", {}).get(identity) == submissions[0].submission_id
    assert getattr(panel, "_harness_submit_uncertain", False) is True
    assert lane.turn is None
    assert lane.top_up_grant() is None
    assert panel._busy is False, "首次 ACK 未确认后必须先回到非忙态"
    assert lane._top_up_card is card, "未受理时预算卡仍在（用户可再次操作）"
    return identity


@pytest.mark.parametrize("button", ["action", "keep"])
def test_recovery_buttons_after_lost_topup_ack_do_not_create_dangling_busy_or_bubble(
        tmp_path, monkeypatch, button):
    panel, lane, assistant, card, writes, submissions = _top_up_case(tmp_path, monkeypatch)
    try:
        identity = _first_top_up_times_out(
            panel, lane, assistant, card, writes, submissions)

        bubbles_before = list(panel._bubbles)
        states_before = [bubble.state() for bubble in bubbles_before]
        bubbles_before = len(bubbles_before)
        attempts_before = len(assistant.attempts)

        target = card.action_button if button == "action" else card.keep_button
        target.click()

        assert len(writes) == 1, "pending 未核对时不许写出第二条 session.submit"
        assert len(assistant.attempts) == attempts_before, "拒绝出口不许再创建回合"
        assert lane.turn is None
        assert panel._busy is False, "被 pending 拒绝的恢复入口必须保持/恢复非忙态"
        assert getattr(panel, "_active_request_id", None) is None
        assert len(panel._bubbles) == bubbles_before, (
            "被拒绝的恢复动作不得留下新的悬空气泡")
        assert [bubble.state() for bubble in panel._bubbles] == states_before, (
            "被拒绝的恢复动作不得把既有气泡改回 streaming 或追加 streaming 气泡")
        assert lane.top_up_grant() is None, "没有受理就不许记成预算已追加"
        assert getattr(panel, "_pending_submissions", {}).get(identity) == submissions[0].submission_id
        assert getattr(panel, "_harness_submit_uncertain", False) is True
    finally:
        _release(panel)


# ---------------------------------------------------------------- P2-02
class _HistoryProjection:
    history_revision = (0, -1)

    def __init__(self, high: int) -> None:
        self.high_watermark = int(high)


class _HistoryClient:
    """只读历史缝：真实 `refresh_transcript` / `older_transcript` 使用的 fetch/projection。"""

    failure = None

    def __init__(self, events, high: int) -> None:
        self._events = tuple(events)
        self._projection = _HistoryProjection(high)
        self.fetched: list[tuple[int, int]] = []

    def projection(self, _identity):
        return self._projection

    def fetch_range(self, _identity, first, last, **_kwargs):
        self.fetched.append((int(first), int(last)))
        return tuple(event for event in self._events
                     if int(first) <= event.sequence <= int(last))

    def fetch(self, _identity, first, *, limit_events=200, **_kwargs):
        events = tuple(event for event in self._events
                       if event.sequence >= int(first))[:int(limit_events)]
        return SimpleNamespace(events=events)


def _history_event(identity, sequence, *, category, payload, turn_id,
                   branch_id: str | None = None):
    return durable_from_envelope({
        "eventId": f"{identity.session_id}/{branch_id or identity.branch_id}/{sequence}",
        "schemaVersion": "g1-events-v1",
        "category": category,
        "identity": {
            "profileId": identity.profile_id,
            "backendId": identity.backend_id,
            "sessionId": identity.session_id,
            "branchId": branch_id or identity.branch_id,
            "turnId": turn_id,
        },
        "sequence": int(sequence),
        "watermark": {"stage": "published"},
        "recordedAt": "2026-12-14T00:00:00Z",
        "payload": dict(payload),
    })


def _history_events(identity, high: int, *, submission_id: str,
                    branch_id: str | None = None):
    """seq=1 是待核对的 user_intent，其后 seq=2..high 是同轮后续事件。"""
    events = [
        _history_event(
            identity, 1, category="user_intent",
            payload={
                "text": "原来的请求",
                "submissionId": submission_id,
                "intentKind": "user_message",
            },
            turn_id="turn:old", branch_id=branch_id),
    ]
    events.extend(
        _history_event(
            identity, seq, category="model_message",
            payload={"blocks": [{"kind": "text", "text": "后续消息"}]},
            turn_id="turn:new")
        for seq in range(2, int(high) + 1)
    )
    return tuple(events)


def _pending_history_case(tmp_path, monkeypatch, *, high: int, submission_id: str,
                          branch_id: str | None = None):
    monkeypatch.setenv("PET_HARNESS_BIN", str(tmp_path / "no-harness.exe"))
    panel, _service, _cfg = _harness_panel(tmp_path)
    lane, assistant = _plan_lane(panel, tmp_path)
    identity = assistant.identity(panel._current_session_id())
    pending_id = "submission:pending-history"
    vars(panel).setdefault("_pending_submissions", {})[identity] = pending_id
    panel._harness_submit_uncertain = True
    events = _history_events(
        identity, high, submission_id=submission_id or pending_id,
        branch_id=branch_id)
    client = _HistoryClient(events, high)
    floor = _HistoryProjection.history_revision[1]
    page = harness_sessions.refresh_transcript(client, identity, floor)
    pager = lane._history_surface()
    assert pager.start(page) is True
    lane.accept_history_page(page)
    return panel, lane, assistant, client, identity, pending_id, page, pager


@pytest.mark.parametrize("high, blocked_after_recent", [
    (199, False),
    (200, False),
    (201, True),
])
def test_recent_window_boundary_and_older_page_reconcile_pending(
        tmp_path, monkeypatch, high, blocked_after_recent):
    panel, lane, assistant, client, identity, pending_id, _page, pager = (
        _pending_history_case(
            tmp_path, monkeypatch, high=high,
            submission_id="submission:pending-history"))
    try:
        pending = panel._pending_submissions
        if not blocked_after_recent:
            assert identity not in pending, (
                f"high={high} 的最近 200 条窗口已含原 intent，应解除拦截")
            assert lane._submit_blocked() is False
            assert getattr(panel, "_harness_submit_uncertain", False) is False
            return

        assert identity in pending and pending[identity] == pending_id
        assert lane._submit_blocked() is True, (
            "high=201 时 seq=1 已被挤出最近 200 条窗口，初始仍应拦截")
        assert getattr(panel, "_harness_submit_uncertain", False) is True
        assert pager.events[0].sequence == 2, (
            f"初始页应为最近 200 条：{pager.events[0].sequence}..{pager.events[-1].sequence}")

        older_events, older_turns = harness_sessions.older_transcript(
            client, identity, pager.events, root="")
        assert [event.sequence for event in older_events] == [1]
        generation = (pager.generation, client.projection(identity).history_revision)
        pager._apply(generation, older_events, older_turns, "")

        assert any(event.sequence == 1 for event in pager.events), "早页没有合并进 pager"
        assert identity not in pending, (
            "历史早页合并后已看见原 submissionId，必须解除 pending 拦截")
        assert lane._submit_blocked() is False
        assert getattr(panel, "_harness_submit_uncertain", False) is False
    finally:
        _release(panel)


@pytest.mark.parametrize("mismatch", ["wrong-submission", "wrong-branch"])
def test_older_page_with_wrong_identity_or_submission_keeps_pending_blocked(
        tmp_path, monkeypatch, mismatch):
    pending_id = "submission:pending-history"
    submission_id = "submission:other" if mismatch == "wrong-submission" else pending_id
    branch_id = "branch:other" if mismatch == "wrong-branch" else None
    panel, lane, assistant, client, identity, pending_id, _page, pager = (
        _pending_history_case(
            tmp_path, monkeypatch, high=201,
            submission_id=submission_id, branch_id=branch_id))
    try:
        pending = panel._pending_submissions
        assert pending.get(identity) == pending_id
        assert lane._submit_blocked() is True

        older_events, older_turns = harness_sessions.older_transcript(
            client, identity, pager.events, root="")
        assert [event.sequence for event in older_events] == [1]
        generation = (pager.generation, client.projection(identity).history_revision)
        pager._apply(generation, older_events, older_turns, "")

        assert pending.get(identity) == pending_id, (
            f"{mismatch} 的早页事件不得解除原 submission 的 pending")
        assert lane._submit_blocked() is True
        assert getattr(panel, "_harness_submit_uncertain", False) is True
    finally:
        _release(panel)
