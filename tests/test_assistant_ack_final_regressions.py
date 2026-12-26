# -*- coding: utf-8 -*-
"""ACK 最终复核修前红回归：DS P3-1 / P3-3 与 Astra P2-02。

只新增测试，不修改生产代码；不连接真实 provider / pet-harness 进程。

覆盖：
1. DS P3-1：写前失败（已有 failure / 协议编码错误 / 一般编码异常）必须确定未发送，
   transport writes=[]、不记 pending、不置 uncertain、可立即再发；写后超时与写后断连
   仍属于回执不确定并继续拦截。
2. DS P3-3：历史早页合并解除 pending 后，状态行旧“尚未核对”文案必须同步消失；
   错 submissionId / 错分支保持 pending 与旧状态行。
3. Astra P2-02：插话 ACK 不确定留下 pending 后，同 session/branch/submissionId/
   targetTurn 的 durable ``steering_receipt`` ``status=undelivered`` 应解除对应 pending，
   显示未送达、保留输入、不自动补发；错 target / 缺 target / 错 branch / 错 session /
   错 submissionId / 过程态（accepted/deferred）/ 普通提交 pending 均不得解锁。
   首屏（最近窗口）与早页（HistoryPager._apply 合并）两种路径均覆盖。
"""
from __future__ import annotations

import os
from dataclasses import replace
from types import SimpleNamespace

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication  # noqa: E402

from pet.assistant import harness_sessions  # noqa: E402
from pet.assistant import harness_lane as lane_mod  # noqa: E402
from pet.assistant.harness_session import Submission  # noqa: E402
from pet.harness_client import HarnessClient  # noqa: E402
from pet.harness_client import client as client_mod  # noqa: E402
from pet.harness_client.errors import (  # noqa: E402
    HarnessProtocolError,
    HarnessTransportClosed,
)
from pet.harness_client.projection import durable_from_envelope  # noqa: E402

from tests.test_assistant_budget_history_ack import (  # noqa: E402
    _HistoryClient,
    _HistoryProjection,
)
from tests.test_assistant_fail_closed_dispatch import (  # noqa: E402
    _harness_panel,
    _plan_lane,
)
from tests.test_assistant_harness_attachments import (  # noqa: E402
    _release as _release_panel,
)
from tests.test_assistant_steering_uncertain import (  # noqa: E402
    _STEER_TEXT,
    _case as _steering_case,
    _steer,
    _wire_submissions,
)
from tests.test_assistant_steer_plan import _receipt_rows  # noqa: E402

app = QApplication.instance() or QApplication([])


def _release_lane(panel) -> None:
    lane_mod.close_lane(panel)
    panel.deleteLater()
    from tests.test_assistant_panel import _pump_deferred

    _pump_deferred()


# ---------------------------------------------------------------- 共享历史工具
def _history_event(identity, sequence, *, category, payload, turn_id,
                   branch_id: str | None = None, session_id: str | None = None):
    return durable_from_envelope({
        "eventId": f"{session_id or identity.session_id}/{branch_id or identity.branch_id}/{sequence}",
        "schemaVersion": "g1-events-v1",
        "category": category,
        "identity": {
            "profileId": identity.profile_id,
            "backendId": identity.backend_id,
            "sessionId": session_id or identity.session_id,
            "branchId": branch_id or identity.branch_id,
            "turnId": turn_id,
        },
        "sequence": int(sequence),
        "watermark": {"stage": "published"},
        "recordedAt": "2026-12-14T00:00:00Z",
        "payload": dict(payload),
    })


def _filler_events(identity, high: int, *, start: int = 2):
    return tuple(
        _history_event(
            identity, seq, category="model_message",
            payload={"blocks": [{"kind": "text", "text": "后续消息"}]},
            turn_id="turn:filler")
        for seq in range(int(start), int(high) + 1)
    )


def _open_history(lane, identity, events):
    high = max(event.sequence for event in events)
    client = _HistoryClient(events, high)
    floor = _HistoryProjection.history_revision[1]
    page = harness_sessions.refresh_transcript(client, identity, floor)
    pager = lane._history_surface()
    assert pager.start(page) is True
    lane.accept_history_page(page)
    return client, page, pager


def _merge_older(lane, client, identity, pager):
    older_events, older_turns = harness_sessions.older_transcript(
        client, identity, pager.events, root="")
    assert [event.sequence for event in older_events] == [1]
    generation = (pager.generation, client.projection(identity).history_revision)
    pager._apply(generation, older_events, older_turns, "")
    return older_events


def _visible_text(panel) -> str:
    parts = [panel.state_text(), panel.attachment_notice_text()]
    for value in getattr(panel, "_problems", {}).values():
        if isinstance(value, (tuple, list)):
            if value:
                parts.append(str(value[0]))
        elif value:
            parts.append(str(value))
    parts.extend(row.text() for row in _receipt_rows(panel))
    return "\n".join(part for part in parts if str(part or "").strip())


# ================================================================ DS P3-1
def _dispatch_case(tmp_path, *, write_raises=None):
    panel, _service, _cfg = _harness_panel(tmp_path)
    lane, assistant = _plan_lane(panel, tmp_path)
    assistant.refuse_next = False
    original = assistant.submit_turn
    writes = []
    submissions = []

    def write(frame):
        writes.append(frame)
        if write_raises is not None:
            raise write_raises

    client = HarnessClient(SimpleNamespace(write=write), request_timeout=0)
    client.hello = SimpleNamespace(instance_id="instance:test", instance_epoch=1)

    def first(text, **kwargs):
        turn = original(text, **kwargs)
        assistant.submit_turn = original
        submission = Submission(
            assistant.identity(kwargs["session_id"]),
            "submission:test",
            {"text": text},
        )
        submissions.append(submission)
        turn.submission = submission
        turn.submit = lambda: client.submit(submission)
        return turn

    assistant.submit_turn = first
    return panel, lane, assistant, client, writes, submissions


@pytest.mark.parametrize(
    "fault",
    ["existing-failure", "protocol-error-before-write", "encoding-error-before-write"],
)
def test_prewrite_non_transport_failure_is_definite_unsent(tmp_path, monkeypatch, fault):
    panel, lane, assistant, client, writes, submissions = _dispatch_case(tmp_path)
    try:
        if fault == "existing-failure":
            client._publish_failure(HarnessProtocolError("malformed frame from engine"))
        elif fault == "protocol-error-before-write":
            def bad_encode(*_args, **_kwargs):
                raise HarnessProtocolError("request cannot be encoded")

            monkeypatch.setattr(client_mod.protocol, "encode_request", bad_encode)
        else:
            def bad_encode(*_args, **_kwargs):
                raise UnicodeEncodeError(
                    "utf-8", "bad\ud800frame", 3, 4, "surrogates not allowed")

            monkeypatch.setattr(client_mod.protocol, "encode_request", bad_encode)

        assert lane.send_text("first") is False
        assert writes == [], "写前失败必须一个字节都没有进入 transport.write"
        identity = submissions[0].identity
        assert identity not in (getattr(panel, "_pending_submissions", None) or {}), (
            "写前失败被误记成 ACK pending，会凭空锁住会话")
        assert lane._submit_blocked() is False
        assert getattr(panel, "_harness_submit_uncertain", False) is False
        assert "未确认" not in panel.state_text()

        assert lane.send_text("next") is True, "确定未发送后应允许立即再发"
        assert len(assistant.turns) == 2
        assert writes == []
    finally:
        _release_lane(panel)


@pytest.mark.parametrize("fault", ["timeout-after-write", "closed-after-write"])
def test_postwrite_timeout_and_closed_remain_uncertain(tmp_path, fault):
    raises = HarnessTransportClosed("connection dropped after write") if (
        fault == "closed-after-write") else None
    panel, lane, assistant, client, writes, submissions = _dispatch_case(
        tmp_path, write_raises=raises)
    try:
        assert lane.send_text("first") is False
        assert len(writes) == 1, "写后失败必须确实写出过一帧"
        identity = submissions[0].identity
        assert identity in (getattr(panel, "_pending_submissions", None) or {})
        assert lane._submit_blocked() is True
        assert getattr(panel, "_harness_submit_uncertain", False) is True
        assert "未确认" in panel.state_text()

        assert lane.send_text("next") is False, "回执未确认时不得直接重发"
        assert len(writes) == 1
        assert len(assistant.turns) == 1
    finally:
        _release_lane(panel)


# ================================================================ DS P3-3
def _pending_history_events(identity, *, submission_id: str, branch_id: str | None = None,
                            high: int = 201):
    first = _history_event(
        identity, 1, category="user_intent",
        payload={
            "text": "原来的请求",
            "submissionId": submission_id,
            "intentKind": "user_message",
        },
        turn_id="turn:old", branch_id=branch_id)
    return (first,) + _filler_events(identity, high)


@pytest.mark.parametrize("mismatch", ["match", "wrong-submission", "wrong-branch"])
def test_older_page_status_row_updates_only_when_pending_reconciles(
        tmp_path, monkeypatch, mismatch):
    monkeypatch.setenv("PET_HARNESS_BIN", str(tmp_path / "no-harness.exe"))
    panel, _service, _cfg = _harness_panel(tmp_path)
    lane, assistant = _plan_lane(panel, tmp_path)
    pending_id = "submission:pending-history"
    identity = assistant.identity(panel._current_session_id())
    vars(panel).setdefault("_pending_submissions", {})[identity] = pending_id
    panel._harness_submit_uncertain = True
    submission_id = pending_id if mismatch != "wrong-submission" else "submission:other"
    branch_id = "branch:other" if mismatch == "wrong-branch" else None
    events = _pending_history_events(
        identity, submission_id=submission_id, branch_id=branch_id, high=201)
    try:
        client, page, pager = _open_history(lane, identity, events)
        assert pager.events[0].sequence == 2
        assert identity in panel._pending_submissions
        assert lane._submit_blocked() is True
        assert "尚未核对" in panel.state_text()

        _merge_older(lane, client, identity, pager)
        if mismatch == "match":
            assert identity not in panel._pending_submissions
            assert lane._submit_blocked() is False
            assert getattr(panel, "_harness_submit_uncertain", False) is False
            state = panel.state_text()
            assert "尚未核对" not in state, f"解锁后状态行仍显示旧 pending 文案：{state!r}"
            assert "原提交" not in state
        else:
            assert pending_id == panel._pending_submissions.get(identity)
            assert lane._submit_blocked() is True
            assert getattr(panel, "_harness_submit_uncertain", False) is True
            assert "尚未核对" in panel.state_text()
    finally:
        _release_lane(panel)


@pytest.mark.parametrize('action', ['send', 'retry', 'unrelated', 'same-copy'])
def test_older_page_retires_only_its_pending_status(tmp_path, monkeypatch, action):
    monkeypatch.setenv('PET_HARNESS_BIN', str(tmp_path / 'no-harness.exe'))
    panel, _, _ = _harness_panel(tmp_path)
    lane, assistant = _plan_lane(panel, tmp_path)
    identity = assistant.identity(panel.current_session_id())
    pending = 'submission:older'
    panel._pending_submissions = {identity: pending}
    try:
        events = _pending_history_events(identity, submission_id=pending)
        client, _, pager = _open_history(lane, identity, events)
        expected = ''
        if action == 'send':
            panel.set_input_text('next')
            panel.send_message()
            assert '上一轮提交未确认' in panel.state_text()
        elif action == 'retry':
            assert lane._recovery_submit_blocked()
        else:
            expected = panel.state_text() if action == 'same-copy' else '另一个操作失败'
            panel._set_state(expected, kind='failed')
        _merge_older(lane, client, identity, pager)
        assert not panel._pending_submissions and not assistant.turns
        assert panel.state_text() == expected
    finally:
        _release_lane(panel)


@pytest.mark.parametrize('steering', [False, True])
@pytest.mark.parametrize('result', ['recent', 'older', 'other-branch', 'offline'])
def test_clear_checks_pending_before_invalidation(tmp_path, monkeypatch, steering, result):
    monkeypatch.setenv('PET_HARNESS_BIN', str(tmp_path / 'no-harness.exe'))
    panel, _, _ = _harness_panel(tmp_path)
    lane, assistant = _plan_lane(panel, tmp_path)
    identity = assistant.identity(panel.current_session_id())
    key = replace(identity, branch_id='branch:fork') if result == 'other-branch' else identity
    pending = 'submission:pending-clear'
    target = 'turn:old'
    record = lane_mod.PendingSubmission(pending, kind='steering', target_turn_id=target) if steering else pending
    events = (_steering_events(SimpleNamespace(identity=identity, submission_id=pending,
                                                target_turn=target), 'older-page') if steering else
              _pending_history_events(identity, submission_id=pending))
    invalidated = []
    try:
        client, page, pager = _open_history(lane, identity, events)
        panel._pending_submissions = {key: record}
        panel._harness_submit_uncertain = True
        panel.set_input_text('keep')

        def read(*args, **kwargs):
            if result == 'offline':
                raise ConnectionError('offline')
            if result == 'older':
                return page
            return replace(page, events=events[:1])

        def invalidate(session, mode):
            invalidated.append((session, mode, bool(panel._pending_submissions)))
            return True

        monkeypatch.setattr(harness_sessions, 'open_transcript', read)
        monkeypatch.setattr(lane, 'invalidate_history', invalidate)
        message = panel.clear_current_conversation()
        if result == 'recent':
            assert invalidated == [(identity.session_id, 'clear', False)]
            assert not lane._submit_blocked()
            if steering:
                assert '未送达' in _visible_text(panel) + message
        else:
            assert not invalidated and '核对' in message
            assert panel._pending_submissions == {key: record}
            assert pager.events and not pager.button.isHidden()
            if result == 'older':
                _merge_older(lane, client, identity, pager)
                assert not lane._submit_blocked()
        assert panel.input_text() == 'keep' and not assistant.turns
    finally:
        _release_lane(panel)


# ================================================================ Astra P2-02
def _steering_pending(tmp_path, monkeypatch):
    panel, lane, turn, transport, _client, identity = _steering_case(
        tmp_path, monkeypatch, lambda _frame: None)
    assert _steer(panel, lane) is False
    submissions = _wire_submissions(transport)
    assert len(submissions) == 1, "首次插话必须写出恰好一条 steering 提交"
    submission = submissions[0]
    assert submission["payload"]["intentKind"] == "steering"
    target_turn = submission["payload"]["turnId"]
    assert target_turn == turn.harness_turn_id
    assert identity in (getattr(panel, "_pending_submissions", None) or {})
    assert lane._submit_blocked() is True
    assert panel.input_text() == _STEER_TEXT
    return SimpleNamespace(
        panel=panel, lane=lane, turn=turn, transport=transport,
        identity=identity, submission_id=submission["submissionId"],
        target_turn=target_turn,
    )


def _steering_events(case, path: str, *, status: str = "undelivered",
                     branch_id: str | None = None, session_id: str | None = None,
                     payload_submission_id: str | None = None,
                     payload_target: str | None = "__same__",
                     omit_target: bool = False,
                     reason: str = "这一轮已经结束"):
    high = 2 if path == "first-screen" else 201
    payload = {
        "submissionId": payload_submission_id or case.submission_id,
        "acceptedAt": "2026-12-14T00:00:00Z",
        "status": status,
        "reason": reason,
    }
    if not omit_target:
        payload["targetTurnId"] = (
            case.target_turn if payload_target == "__same__" else payload_target)
    event_turn = case.target_turn
    if payload_target not in ("__same__", None):
        event_turn = payload_target
    first = _history_event(
        case.identity, 1, category="steering_receipt", payload=payload,
        turn_id=event_turn, branch_id=branch_id, session_id=session_id)
    return (first,) + _filler_events(case.identity, high)


def _deliver_steering(case, path: str, **event_kwargs):
    events = _steering_events(case, path, **event_kwargs)
    client, _page, pager = _open_history(case.lane, case.identity, events)
    if path == "older-page":
        assert not any(event.sequence == 1 for event in pager.events)
        _merge_older(case.lane, client, case.identity, pager)


def test_older_undelivered_keeps_newer_status(tmp_path, monkeypatch):
    case = _steering_pending(tmp_path, monkeypatch)
    try:
        client, _, pager = _open_history(case.lane, case.identity, _steering_events(case, 'older-page'))
        case.panel._set_state('新的提示')
        _merge_older(case.lane, client, case.identity, pager)
        assert not case.panel._pending_submissions
        assert case.panel.state_text() == '新的提示'
        assert '未送达' in _visible_text(case.panel)
    finally:
        _release_panel(case.panel)


@pytest.mark.parametrize("path", ["first-screen", "older-page"])
def test_steering_undelivered_receipt_reconciles_pending_and_keeps_input(
        tmp_path, monkeypatch, path):
    case = _steering_pending(tmp_path, monkeypatch)
    try:
        _deliver_steering(case, path)
        panel, lane, identity, transport = (
            case.panel, case.lane, case.identity, case.transport)
        assert identity not in (getattr(panel, "_pending_submissions", None) or {})
        assert lane._submit_blocked() is False
        assert getattr(panel, "_harness_submit_uncertain", False) is False
        assert panel.input_text() == _STEER_TEXT, "未送达回执必须保留输入"
        visible = _visible_text(panel)
        assert "未送达" in visible, f"未送达回执没有显示在界面上：{visible!r}"
        state = panel.state_text()
        assert "回执未确认" not in state
        assert "尚未核对" not in state
        assert len(_wire_submissions(transport)) == 1, "核对回执不得自动补发插话"
    finally:
        _release_panel(case.panel)


@pytest.mark.parametrize("path", ["first-screen", "older-page"])
@pytest.mark.parametrize(
    "mismatch",
    [
        "wrong-target",
        "missing-target",
        "wrong-branch",
        "wrong-session",
        "wrong-submission",
        "status-accepted",
        "status-deferred",
    ],
)
def test_steering_receipt_mismatch_or_process_state_keeps_pending(
        tmp_path, monkeypatch, path, mismatch):
    case = _steering_pending(tmp_path, monkeypatch)
    kwargs = {}
    if mismatch == "wrong-target":
        kwargs["payload_target"] = "turn:other"
    elif mismatch == "missing-target":
        kwargs["omit_target"] = True
    elif mismatch == "wrong-branch":
        kwargs["branch_id"] = "branch:other"
    elif mismatch == "wrong-session":
        kwargs["session_id"] = "session:other"
    elif mismatch == "wrong-submission":
        kwargs["payload_submission_id"] = "submission:other"
    elif mismatch == "status-accepted":
        kwargs["status"] = "accepted"
    elif mismatch == "status-deferred":
        kwargs["status"] = "deferred"
    try:
        _deliver_steering(case, path, **kwargs)
        panel, lane, identity, transport = (
            case.panel, case.lane, case.identity, case.transport)
        pending = getattr(panel, "_pending_submissions", None) or {}
        assert identity in pending, f"{mismatch} 误解除了插话 pending"
        assert lane._submit_blocked() is True
        assert getattr(panel, "_harness_submit_uncertain", False) is True
        assert panel.input_text() == _STEER_TEXT
        assert "未送达" not in _visible_text(panel)
        assert len(_wire_submissions(transport)) == 1
    finally:
        _release_panel(case.panel)


@pytest.mark.parametrize("path", ["first-screen", "older-page"])
def test_stale_steering_receipt_page_does_not_unlock_pending(
        tmp_path, monkeypatch, path):
    case = _steering_pending(tmp_path, monkeypatch)
    try:
        events = _steering_events(case, path)
        high = max(event.sequence for event in events)
        client = _HistoryClient(events, high)
        floor = _HistoryProjection.history_revision[1]
        page = harness_sessions.refresh_transcript(client, case.identity, floor)
        if path == "first-screen":
            stale = replace(
                page, history_revision=(page.history_revision[0], page.history_revision[1] + 1))
            case.lane.accept_history_page(stale)
        else:
            pager = case.lane._history_surface()
            assert pager.start(page) is True
            case.lane.accept_history_page(page)
            older_events, older_turns = harness_sessions.older_transcript(
                client, case.identity, pager.events, root="")
            assert [event.sequence for event in older_events] == [1]
            pager._apply(
                (pager.generation, (page.history_revision[0], page.history_revision[1] + 1)),
                older_events, older_turns, "")
        panel, lane, identity = case.panel, case.lane, case.identity
        assert identity in (getattr(panel, "_pending_submissions", None) or {}), (
            "过期页不得解除插话 pending")
        assert lane._submit_blocked() is True
        assert getattr(panel, "_harness_submit_uncertain", False) is True
        assert "未送达" not in _visible_text(panel)
    finally:
        _release_panel(case.panel)


def _ordinary_pending_case(tmp_path):
    panel, _service, _cfg = _harness_panel(tmp_path)
    lane, assistant = _plan_lane(panel, tmp_path)
    assistant.refuse_next = False
    original = assistant.submit_turn
    writes = []
    submissions = []
    client = HarnessClient(SimpleNamespace(write=writes.append), request_timeout=0)
    client.hello = SimpleNamespace(instance_id="instance:test", instance_epoch=1)

    def first(text, **kwargs):
        turn = original(text, **kwargs)
        assistant.submit_turn = original
        submission = Submission(
            assistant.identity(kwargs["session_id"]),
            "submission:ordinary",
            {"text": text},
        )
        submissions.append(submission)
        turn.submission = submission
        turn.submit = lambda: client.submit(submission)
        return turn

    assistant.submit_turn = first
    assert lane.send_text("first") is False
    assert len(writes) == 1
    submission = submissions[0]
    assert submission.identity in (getattr(panel, "_pending_submissions", None) or {})
    assert lane._submit_blocked() is True
    return panel, lane, submission.identity, submission.submission_id


@pytest.mark.parametrize("path", ["first-screen", "older-page"])
def test_steering_receipt_does_not_unlock_ordinary_pending(tmp_path, path):
    panel, lane, identity, submission_id = _ordinary_pending_case(tmp_path)
    try:
        high = 2 if path == "first-screen" else 201
        first = _history_event(
            identity, 1, category="steering_receipt",
            payload={
                "submissionId": submission_id,
                "acceptedAt": "2026-12-14T00:00:00Z",
                "targetTurnId": "turn:live-1",
                "status": "undelivered",
                "reason": "这一轮已经结束",
            },
            turn_id="turn:live-1")
        events = (first,) + _filler_events(identity, high)
        client, _page, pager = _open_history(lane, identity, events)
        if path == "older-page":
            assert not any(event.sequence == 1 for event in pager.events)
            _merge_older(lane, client, identity, pager)
        assert identity in (getattr(panel, "_pending_submissions", None) or {}), (
            "steering_receipt 误解除了普通提交的 pending")
        assert lane._submit_blocked() is True
        assert getattr(panel, "_harness_submit_uncertain", False) is True
        assert "未送达" not in _visible_text(panel)
    finally:
        _release_lane(panel)
