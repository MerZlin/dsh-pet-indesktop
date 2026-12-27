# -*- coding: utf-8 -*-
"""D1.5-3 回合作用域：一份投影上"本回合"的终态、等待与取消都按本回合 turnId 判。

缺陷现场（`evidence/45/d15-3-turn-lifecycle.md` §1/§6）：同一 `(session, branch)` 上
第 1 个回合落 `turn_terminal` 之后，投影把**分支级**最新终态一直当成"当前终态"：

* 第 2 个回合的第一条事件就被算成"迟到"，正文/终态都不更新；
* `HarnessTurn.wait()` 因此立刻返回**上一个回合**的视图（实测 `elapsedSeconds=0.01`、
  `answerText` 与上一回合逐字相同）；
* `turn.cancel` 只带会话四元组，于是"停旧回合"可能打到新回合上。

这四条是同一个作用域缺失的四种表现，判据都写在这里（先红后绿）。**不**放宽"终态之后
同回合的迟到事件只入审计"这条既有口径——第 2 条用例钉住它。
"""
from __future__ import annotations

import pytest

from pet.assistant import harness_projection as view_mod
from pet.assistant import harness_session as session_mod
from pet.harness_client import client as client_mod
from pet.harness_client.projection import (ApprovalRequest, EventIdentity, SessionProjection,
                                           durable_from_envelope)
from pet.harness_client.identity import SessionIdentity, Submission

PROFILE = "profile:p1"
BACKEND = "backend:local-harness"
SESSION = "session:scope"
BRANCH = "branch:main"
FIRST = "turn:scope-a-1"
SECOND = "turn:scope-b-2"

FIRST_ANSWER = "第一个回合的回答"
SECOND_ANSWER = "第二个回合的回答"


def _identity() -> SessionIdentity:
    return SessionIdentity(
        profile_id=PROFILE, backend_id=BACKEND, session_id=SESSION, branch_id=BRANCH
    )


def _wire(turn_id: str) -> dict:
    return {
        "profileId": PROFILE,
        "instanceId": "instance:i1",
        "instanceEpoch": 7,
        "backendId": BACKEND,
        "sessionId": SESSION,
        "branchId": BRANCH,
        "turnId": turn_id,
    }


def _durable(turn_id, sequence, category, payload) -> dict:
    return {
        "eventId": f"event:e{sequence}-{category}",
        "schemaVersion": "g1-events-v1",
        "category": category,
        "identity": _wire(turn_id),
        "sequence": sequence,
        "watermark": {"stage": "published"},
        "recordedAt": "2026-11-13T10:00:00Z",
        "payload": payload,
    }


def _user_intent(turn_id, sequence) -> dict:
    return _durable(turn_id, sequence, "user_intent", {
        "submissionId": f"submission:{turn_id.split(':')[-1]}",
        "intentKind": "user_message",
        "sourceKind": "panel",
    })


def _answer(turn_id, sequence, text) -> dict:
    return _durable(turn_id, sequence, "model_message", {
        "requestId": "request:r1",
        "providerId": "provider-a",
        "modelId": "model-a-1",
        "finishReason": "stop",
        "blocks": [{"kind": "text", "text": text, "truncated": False}],
    })


def _terminal(turn_id, sequence, state, codes) -> dict:
    return _durable(turn_id, sequence, "turn_terminal", {
        "turnId": turn_id,
        "terminalState": state,
        "reasonCodes": codes,
        "quiescence": {
            "cancelRequested": False,
            "logicalResultSettled": True,
            "executionQuiescent": True,
            "sideEffectUnknown": False,
        },
        "finalizationAttempts": 0,
    })


def _first_turn(projection) -> None:
    projection.apply_durable(
        durable_from_envelope(_user_intent(FIRST, 1)))
    projection.apply_durable(
        durable_from_envelope(_answer(FIRST, 2, FIRST_ANSWER)))
    projection.apply_durable(durable_from_envelope(
        _terminal(FIRST, 3, "completed", [{"code": "completed_verified"}])))


# --------------------------------------------------------------- 投影作用域
def test_a_second_turn_is_scoped_to_its_own_terminal():
    """第 2 个回合的事件不许被当成"迟到"：终态与正文都换成它自己的。"""
    projection = SessionProjection(_identity())
    _first_turn(projection)
    assert projection.terminal_state == "completed"
    assert projection.turn_id == FIRST

    projection.apply_durable(
        durable_from_envelope(_user_intent(SECOND, 4)))
    projection.apply_durable(
        durable_from_envelope(_answer(SECOND, 5, SECOND_ANSWER)))
    projection.apply_durable(durable_from_envelope(
        _terminal(SECOND, 6, "cancelled", [{"code": "user_cancelled"}])))

    assert projection.turn_id == SECOND, "投影的当前回合必须换成新回合"
    assert projection.terminal_turn_id == SECOND, "终态要说出它是哪个回合的"
    assert projection.terminal_state == "cancelled"
    assert projection.model_text == SECOND_ANSWER
    assert projection.terminal_sequence == 6

    view = view_mod.HarnessProjection(projection).snapshot()
    assert view.terminal_state == view_mod.TERMINAL_CANCELLED
    assert view.body == SECOND_ANSWER, "面板/气泡/任务中心读到的必须是新回合的正文"


def test_a_running_second_turn_has_no_terminal_yet():
    """新回合的事件到了、它自己还没终态：这里没有终态，不许拿上一个充数。"""
    projection = SessionProjection(_identity())
    _first_turn(projection)

    projection.apply_durable(
        durable_from_envelope(_user_intent(SECOND, 4)))
    projection.apply_durable(
        durable_from_envelope(_answer(SECOND, 5, SECOND_ANSWER)))

    assert projection.turn_id == SECOND
    assert projection.terminal_state is None, "新回合在跑的时候它没有终态"
    assert projection.terminal_turn_id is None
    assert view_mod.HarnessProjection(projection).snapshot().terminal_state == ""


def _approval(turn_id, request_id: str) -> "ApprovalRequest":
    return ApprovalRequest(
        identity=EventIdentity.from_wire(_wire(turn_id)),
        request_id=request_id,
        approval_revision=1,
        expires_at="2026-11-13T10:05:00Z",
        target_digest="sha256:" + "c" * 64,
        summary="fs.write: note.txt",
        options=("allow", "deny"),
        notification_id=f"notification:{request_id.replace(':', '-')}",
    )


def test_the_turns_first_event_survives_the_scope_switch():
    """换回合作用域不许把**本回合**的第一条事件一起清掉。

    `_begin_turn` 要清的是上一个回合的结论，而"哪条事件是换回合信号"恰恰是本回合的
    第一条：先追加再切作用域，等于切完把刚追加的那条从 `events` 里删掉，于是每个回合的
    `user_intent` 永远进不了视图——`blob.read` 拿不到 `contentRef`
    （`tests/test_harness_client_history.py`）、面板也剩不下用户那句话。
    """
    projection = SessionProjection(_identity())
    projection.apply_durable(durable_from_envelope(_user_intent(FIRST, 1)))
    assert [event.category for event in projection.events] == ["user_intent"], (
        "第一个回合的第一条事件必须在事件表里")

    projection.apply_durable(durable_from_envelope(_user_intent(SECOND, 2)))
    assert projection.turn_id == SECOND
    assert [(event.sequence, event.category) for event in projection.events] == [
        (2, "user_intent")], "换回合只清上一个回合的行，本回合的第一条必须留着"


def test_an_approval_that_overtakes_the_turns_first_event_is_still_pending():
    """审批帧可以比本回合的第一条 durable 事件**先到**（control 与 durable 是两条通道）。

    `_begin_turn` 要清的是上一个回合的待批，不是本回合刚收到的那张：一律 `clear()`
    会让这张卡在用户看到之前就消失（`pending_approvals()` 空、面板上永远填不完）。
    """
    projection = SessionProjection(_identity())
    projection.apply_durable(durable_from_envelope(_user_intent(FIRST, 1)))
    projection.note_approval(_approval(FIRST, "request:old"))
    projection.note_approval(_approval(SECOND, "request:new"))

    projection.apply_durable(durable_from_envelope(_user_intent(SECOND, 2)))
    assert [item.request_id for item in projection.pending_approvals()] == ["request:new"], (
        "本回合的审批必须还在；上一个回合的必须被清掉")

    # 第一个回合也一样：待批先到，回合的第一条事件后到。
    fresh = SessionProjection(_identity())
    fresh.note_approval(_approval(SECOND, "request:first"))
    fresh.apply_durable(durable_from_envelope(_user_intent(SECOND, 1)))
    assert [item.request_id for item in fresh.pending_approvals()] == ["request:first"]


def test_same_turn_events_after_its_terminal_stay_audit_only():
    """既有的口径不许被放宽：**同一回合**终态之后到达的仍只入审计。"""
    projection = SessionProjection(_identity())
    _first_turn(projection)
    before = projection.model_text

    projection.apply_durable(durable_from_envelope(
        _answer(FIRST, 4, "迟到的覆盖")))
    assert projection.model_text == before
    assert projection.terminal_state == "completed"
    assert projection.terminal_turn_id == FIRST
    assert projection.late_events == 1


# ----------------------------------------------------------------- 等待作用域
class _ScopeClient:
    """`HarnessTurn._pump` 需要的最小客户端：投影、占用闸、队列、提交、取消。"""

    def __init__(self, identity, *, receipt_turn_id=SECOND):
        self.identity = identity
        self.projection_obj = SessionProjection(identity)
        self.receipt_turn_id = receipt_turn_id
        self.cancels: list[dict] = []
        self.submits: list = []

    def projection(self, identity):
        return self.projection_obj

    def claim_consumer(self, owner) -> bool:
        return True

    def release_consumer(self, owner) -> None:
        return None

    def next_event(self, timeout=None):
        from pet.harness_client import HarnessTimeout
        import time

        if timeout:
            time.sleep(min(float(timeout), 0.02))
        raise HarnessTimeout("no event arrived in time")

    def repair_gaps(self, identity) -> int:
        return 0

    def submit(self, submission):
        self.submits.append(submission)
        return client_mod.SubmitResult(
            receipt={
                "receiptId": "receipt:scope-2",
                "acceptedSequence": 4,
                "acceptedAt": "2026-11-13T10:00:04Z",
                "payloadDigest": "sha256:" + "a" * 64,
                "status": "accepted",
                "turnId": self.receipt_turn_id,
            },
            duplicate_of=None,
            submission_id=submission.submission_id,
        )

    def cancel(self, identity, *, reason="user_stop", turn_id="", timeout=None):
        self.cancels.append({"reason": reason, "turnId": turn_id})
        return client_mod.CancelResult(
            turn_id=turn_id or self.receipt_turn_id,
            cancel_requested=True,
            ack_sequence=4,
            quiescent=False,
        )


class _TimedScopeClient(_ScopeClient):
    def __init__(self, *, progress_until):
        super().__init__(_identity())
        self.now = 0.0
        self.progress_until = progress_until
        self.sequence = 0
        self.released = False

    def next_event(self, timeout=None):
        if self.cancels:
            self.now += 0.5
            self.sequence += 1
            item = durable_from_envelope(_terminal(SECOND, self.sequence, "cancelled", []))
            self.projection_obj.apply_durable(item)
            return item
        self.now += timeout
        if self.progress_until is None or self.now > self.progress_until:
            raise session_mod.HarnessTimeout("poll expired")
        self.sequence += 1
        wire = (
            _terminal(SECOND, self.sequence, "completed", [])
            if self.now == self.progress_until
            else _answer(SECOND, self.sequence, SECOND_ANSWER)
        )
        item = durable_from_envelope(wire)
        self.projection_obj.apply_durable(item)
        return item

    def release_consumer(self, owner):
        self.released = True

    def cancel(self, identity, *, reason, turn_id, timeout=None):
        self.cancelled_at = self.now
        self.cancel_rpc_timeout = timeout
        return super().cancel(identity, reason=reason, turn_id=turn_id, timeout=timeout)


def _timed_turn(monkeypatch, *, progress_until, terminal_timeout=None):
    from types import SimpleNamespace

    client = _TimedScopeClient(progress_until=progress_until)
    monkeypatch.setattr(session_mod, "time", SimpleNamespace(monotonic=lambda: client.now))
    turn = session_mod.HarnessTurn(
        client, client.identity,
        submission=Submission(client.identity, "submission:scope-b", {"text": "继续"}),
        terminal_timeout=terminal_timeout,
        poll_interval=200,
    )
    turn.submit()
    return client, turn


def test_progress_keeps_turn_alive_past_old_wall_limit(monkeypatch):
    """默认没有墙钟：跑过旧 7200 s 上限的进展回合照常等到自己的终态。"""
    client, turn = _timed_turn(monkeypatch, progress_until=8000)
    view = turn.wait()
    assert view.terminal_state == "completed"
    assert client.now == 8000
    assert not client.cancels


@pytest.mark.parametrize(("progress_until", "limit"), [(None, 300), (7400, 7200)])
def test_explicit_wall_timeout_cancels_owned_turn_and_returns_confirmed_terminal(
    monkeypatch, progress_until, limit,
):
    client, turn = _timed_turn(monkeypatch, progress_until=progress_until, terminal_timeout=limit)
    view = turn.wait()
    assert client.now == limit + 0.5
    assert view.terminal_state == "cancelled"
    assert view.terminal_turn_id == SECOND
    assert view.quiescence["executionQuiescent"]
    assert client.cancels == [{"reason": "system_timeout", "turnId": SECOND}]
    assert client.cancelled_at == limit
    assert client.cancel_rpc_timeout == 5.0
    assert client.released
    assert turn.fault is None


def _new_turn(client) -> session_mod.HarnessTurn:
    return session_mod.HarnessTurn(
        client,
        client.identity,
        submission=Submission(client.identity, "submission:scope-b", {"text": "第二个回合"}),
        terminal_timeout=0.3,
        poll_interval=0.01,
    )


def test_wait_does_not_return_the_previous_turns_terminal():
    """提交了新回合就必须等**它**的终态：不许把上一个回合的视图当结论返回。"""
    client = _ScopeClient(_identity())
    _first_turn(client.projection_obj)
    turn = _new_turn(client)
    turn.submit()

    with pytest.raises(session_mod.HarnessTimeout):
        turn.wait(timeout=0.3)

    assert turn.harness_turn_id == SECOND, "提交回执里的 turnId 是本回合的作用域"


def test_wait_returns_once_the_own_turns_terminal_arrives():
    """对照：本回合的终态一到就返回，终态/正文都是本回合的。"""
    client = _ScopeClient(_identity())
    _first_turn(client.projection_obj)
    turn = _new_turn(client)
    turn.submit()
    with pytest.raises(session_mod.HarnessTimeout):
        turn.wait(timeout=0.2)

    client.projection_obj.apply_durable(
        durable_from_envelope(_user_intent(SECOND, 4)))
    client.projection_obj.apply_durable(
        durable_from_envelope(_answer(SECOND, 5, SECOND_ANSWER)))
    client.projection_obj.apply_durable(durable_from_envelope(
        _terminal(SECOND, 6, "completed", [{"code": "completed_verified"}])))

    view = turn.wait(timeout=5.0)
    assert view.terminal_state == view_mod.TERMINAL_COMPLETED
    assert view.body == SECOND_ANSWER


def test_a_resumed_turn_still_reads_an_existing_terminal():
    """恢复（不提交、只 attach）要的是"这个分支现在是什么"，旧行为不变。"""
    client = _ScopeClient(_identity())
    _first_turn(client.projection_obj)
    turn = session_mod.HarnessTurn(
        client, client.identity, submission=None, terminal_timeout=0.3, poll_interval=0.01
    )
    view = turn.wait(timeout=0.3)
    assert view.terminal_state == view_mod.TERMINAL_COMPLETED


# ----------------------------------------------------------------- 取消作用域
def _started_client() -> client_mod.HarnessClient:
    """一个握过手的客户端替身：只为了看 `turn.cancel` 的线缆形状（不连服务）。"""
    client = client_mod.HarnessClient(_FakeTransport(), profile_id=PROFILE)
    client.hello = client_mod.HelloResult(
        protocol_version="ipc/1",
        min_protocol_version="ipc/1",
        max_protocol_version="ipc/1",
        instance_id="instance:i1",
        instance_epoch=7,
        profile_id=PROFILE,
        endpoint_id="endpoint:e1",
        endpoint_mode="windows-named-pipe",
        features_accepted=(),
        features_rejected=(),
    )
    return client


class _FakeTransport:
    kind = "fake"
    started = True

    def __init__(self):
        self.frames: list = []

    def start(self) -> None:
        return None

    def send(self, payload) -> None:
        self.frames.append(payload)

    def close(self) -> None:
        return None


def test_the_wire_cancel_names_the_turn_when_one_is_known():
    """`turn.cancel` 带上本回合 turnId：服务端的守卫才可能拦住"停旧回合打到新回合"。"""
    client = _started_client()
    seen: dict = {}

    def fake_request(method, params, timeout=None):
        seen["method"] = method
        seen["params"] = dict(params)
        return {"kind": "cancel", "turnId": SECOND, "cancelRequested": True,
                "ackSequence": 4, "quiescent": False}

    client._request = fake_request  # noqa: SLF001 - 只替换一次网络边界
    client.cancel(_identity(), turn_id=SECOND)

    assert seen["method"] == "turn.cancel"
    assert seen["params"]["identity"].get("turnId") == SECOND


def test_the_wire_cancel_without_a_turn_id_keeps_the_branch_scope():
    """老语义不变：不带 turnId 就是"停这个分支上正在跑的那一个"。"""
    client = _started_client()
    seen: dict = {}

    def fake_request(method, params, timeout=None):
        seen["params"] = dict(params)
        return {"kind": "cancel", "turnId": FIRST, "cancelRequested": True,
                "ackSequence": 4, "quiescent": False}

    client._request = fake_request  # noqa: SLF001
    client.cancel(_identity())

    assert "turnId" not in seen["params"]["identity"]


def test_the_turn_stop_passes_its_own_wire_turn_id():
    """回合的"停止"用的是自己回执里的 turnId，而不是"现在分支上是哪一个"。"""
    client = _ScopeClient(_identity())
    _first_turn(client.projection_obj)
    turn = _new_turn(client)
    turn.submit()
    turn.cancel()
    assert client.cancels == [{"reason": "user_stop", "turnId": SECOND}]


def test_wait_falls_back_to_the_turn_generation_without_a_receipt_turn_id():
    """回执没有 turnId（老二进制 / 载荷已受理但还没有回合接手）时不许瞎猜。

    退回"本回合的第一条事件让投影代次前移过"这条判据：它同样能把"上一个回合的
    终态"挡在外面，又不需要任何回执字段。
    """
    client = _ScopeClient(_identity(), receipt_turn_id="")
    _first_turn(client.projection_obj)
    turn = _new_turn(client)
    turn.submit()
    assert turn.harness_turn_id == ""
    with pytest.raises(session_mod.HarnessTimeout):
        turn.wait(timeout=0.2)

    client.projection_obj.apply_durable(
        durable_from_envelope(_user_intent(SECOND, 4)))
    assert client.projection_obj.turn_generation > turn._baseline_generation
    with pytest.raises(session_mod.HarnessTimeout):
        turn.wait(timeout=0.2)

    client.projection_obj.apply_durable(
        durable_from_envelope(_answer(SECOND, 5, SECOND_ANSWER)))
    client.projection_obj.apply_durable(durable_from_envelope(
        _terminal(SECOND, 6, "completed", [{"code": "completed_verified"}])))
    view = turn.wait(timeout=5.0)
    assert view.terminal_state == view_mod.TERMINAL_COMPLETED
    assert view.body == SECOND_ANSWER


def test_a_terminal_from_the_previous_turn_never_fires_the_finished_callback():
    """`on_terminal` 也不许把"构造时投影里压着的旧终态"当完成通知出去。"""
    client = _ScopeClient(_identity())
    _first_turn(client.projection_obj)
    seen: list = []
    turn = session_mod.HarnessTurn(
        client,
        client.identity,
        submission=Submission(client.identity, "submission:scope-b", {"text": "第二个回合"}),
        terminal_timeout=0.2,
        poll_interval=0.01,
        on_terminal=lambda view: seen.append(view.terminal_state),
    )
    turn.submit()
    with pytest.raises(session_mod.HarnessTimeout):
        turn.wait(timeout=0.2)
    assert seen == [], "上一个回合的终态不是这一轮的完成通知"


def test_a_full_resync_does_not_lose_the_turn_that_is_waiting():
    """全量重同步（`reset()` + 重放）之后，本回合的代次必须继续往前走。

    清零代次会让基线永远是"最前"，正在等终态的回合就永远等不到——断线重连把回合
    弄丢。这里钉的是 `reset()` 不清代次。
    """
    client = _ScopeClient(_identity(), receipt_turn_id="")
    _first_turn(client.projection_obj)
    turn = _new_turn(client)
    turn.submit()
    with pytest.raises(session_mod.HarnessTimeout):
        turn.wait(timeout=0.2)

    # 服务端要求全量重同步：投影作废并从 1 重放，其中包含本回合的事件。
    client.projection_obj.reset()
    assert client.projection_obj.turn_generation >= turn._baseline_generation, (
        "reset() 不许把回合代次清零")
    client.projection_obj.apply_durable(durable_from_envelope(_user_intent(SECOND, 1)))
    assert client.projection_obj.turn_generation > turn._baseline_generation, (
        "重放绑定本回合之后，代次必须前移（否则正在等的那个回合永远等不到）")
    client.projection_obj.apply_durable(durable_from_envelope(
        _terminal(SECOND, 2, "completed", [{"code": "completed_verified"}])))
    view = turn.wait(timeout=5.0)
    assert view.terminal_state == view_mod.TERMINAL_COMPLETED
