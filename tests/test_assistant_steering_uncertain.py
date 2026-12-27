# -*- coding: utf-8 -*-
"""Astra P2-04 修前红回归：插话 ACK 丢失不能被报成“执行引擎未受理”。

静态链（当前生产代码）：

``HarnessLane.offer_steering`` → 真 ``HarnessTurn.steer`` →
真 ``HarnessClient.steer``（``intentKind=steering`` + ``turnId``）→ ``client.submit`` →
``_request`` 写出帧后等待 ACK。服务端在 ``queue.offer`` 成功之后才回包，所以“已经写入、
已经受理，但 ACK 丢失/连接断开”是合法时序。

普通提交（``HarnessLane._dispatch``）已经把异常分成两类：

* ``HarnessRpcError`` / ``SubmitNotSent``：明确拒绝或写前失败，可以再次发送；
* 其余异常（如 ``HarnessTimeout``、写出后 ``HarnessTransportClosed``）：回执未确认，
  记入 ``panel._pending_submissions`` 并置 ``_harness_submit_uncertain``，由
  ``_submit_blocked`` 拦住重复发送，直到匹配的 durable ``user_intent`` 事件核对到原
  ``submissionId``。

本文件要求 steering 入口复用同一套语义，而不是另造一份状态机；对照覆盖：

1. 已写出但 ACK 丢失（超时 / 写后断连）→ 不得报“未受理”，必须记 pending、保留输入，
   再次插话不得写出第二条新 UUID 的提交；匹配 durable 事件后解除并允许新插话；
2. 写前失败（客户端已关闭，无字节写出）→ 明确失败，不记 pending，可重试；
3. 明确 RPC 拒绝（无 undelivered 回执）→ 明确失败，不记 pending，可重试；
4. 明确 ``undelivered``（-32042 带回执）→ 保持既有未送达留痕路径，不误判为 uncertain；
5. 正常受理 → 仍只发一条 steering 提交并清空输入。
"""
from __future__ import annotations

import json
import os
import types
from types import SimpleNamespace

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication  # noqa: E402

from pet.assistant import problem_notice  # noqa: E402
from pet.assistant.harness_session import HarnessTurn  # noqa: E402
from pet.assistant.harness_sessions import TranscriptPage  # noqa: E402
from pet.harness_client import (  # noqa: E402
    HarnessClient,
    HarnessTransportClosed,
)
from pet.harness_client.projection import EventIdentity  # noqa: E402

from tests.test_assistant_harness_attachments import (  # noqa: E402
    _panel,
    _release,
    _send,
)
from tests.test_assistant_steer_plan import _receipt_rows  # noqa: E402

app = QApplication.instance() or QApplication([])

_WIRE_PROFILE = "profile:local"
_HELLO = {
    "kind": "hello",
    "protocolVersion": "ipc/1",
    "minProtocolVersion": "ipc/1",
    "maxProtocolVersion": "ipc/1",
    "instanceId": "instance:steering-ack",
    "instanceEpoch": 1,
    "profileId": _WIRE_PROFILE,
    "featuresAccepted": [],
    "featuresRejected": [],
    "limits": {},
}
_STEER_TEXT = "改成先做第一条，其余照旧"


class _ScriptedTransport:
    """给真 ``HarnessClient`` 用的可控回环传输。

    ``write`` 收到真实编码帧后由 ``answer`` 决定回包或不回包；回包直接交给客户端
    真实的 ``_dispatch``，因此 ``HarnessRpcError`` / ``SubmitResult`` 都走生产解析路径。
    """

    kind = "loopback-script"
    started = True

    def __init__(self) -> None:
        self.written: list[dict] = []
        self.client = None
        self.answer = None
        self.raise_after_write = None

    def start(self) -> None:
        return None

    def read_available(self, size):
        return b""

    def close(self) -> None:
        return None

    def write(self, data) -> None:
        frame = json.loads(bytes(data).decode("utf-8").strip().splitlines()[-1])
        self.written.append(frame)
        if self.raise_after_write is not None:
            raise self.raise_after_write
        if self.answer is not None:
            reply = self.answer(frame)
            if reply is not None:
                reply = dict(reply)
                reply.setdefault("jsonrpc", "2.0")
                reply.setdefault("id", frame["id"])
                self.client._dispatch(reply)


def _reply_result(result):
    return lambda _frame: {"result": result}


def _reply_error(code: int, name: str, message: str, data=None):
    error = {"code": code, "errorName": name, "message": message}
    if data is not None:
        error["data"] = data
    return lambda _frame: {"error": error}


def _submit_answer(submit_handler):
    def answer(frame):
        if frame.get("method") == "hello":
            return {"result": _HELLO}
        if frame.get("method") == "session.submit":
            return submit_handler(frame)
        return None

    return answer


def _wire_client():
    transport = _ScriptedTransport()
    transport.answer = _submit_answer(lambda _frame: None)
    client = HarnessClient(
        transport,
        profile_id=_WIRE_PROFILE,
        heartbeat_interval=None,
        request_timeout=0,
    )
    transport.client = client
    client.hello = client._handshake(expect_instance=None)
    transport.written.clear()
    return client, transport


def _case(tmp_path, monkeypatch, submit_handler=None):
    monkeypatch.setenv("PET_HARNESS_BIN", str(tmp_path / "no-harness.exe"))
    panel, lane, fake, _workspace = _panel(tmp_path)
    _send(panel, lane, text="先跑着这一轮")
    identity = fake.identity(panel._current_session_id())
    client, transport = _wire_client()
    if submit_handler is not None:
        transport.answer = _submit_answer(submit_handler)
    turn = SimpleNamespace(
        identity=identity,
        client=client,
        harness_turn_id="turn:live-1",
        cancel=lambda: None,
        close=lambda: None,
    )
    # 真 HarnessTurn.steer（当前签名为 (text, *, message_id="", nonce="")）。
    turn.steer = types.MethodType(HarnessTurn.steer, turn)
    lane.turn = turn
    return panel, lane, turn, transport, client, identity


def _steer(panel, lane, text=_STEER_TEXT) -> bool:
    panel.set_input_text(text)
    return lane.offer_steering()


def _wire_submissions(transport) -> list[dict]:
    return [
        frame["params"]["submission"]
        for frame in transport.written
        if frame.get("method") == "session.submit"
    ]


def _visible_text(panel) -> str:
    parts = [panel.state_text(), panel.attachment_notice_text()]
    for value in getattr(panel, "_problems", {}).values():
        if isinstance(value, (tuple, list)):
            if value:
                parts.append(str(value[0]))
        elif value:
            parts.append(str(value))
    return "\n".join(part for part in parts if str(part or "").strip())


def _mentions_uncertain(text: str) -> bool:
    return any(word in text for word in ("未确认", "结果未知", "无法确认", "不确定"))


def _mentions_definite_failure(text: str) -> bool:
    return any(word in text for word in (
        "未受理", "没有插进去", "没有发出", "未发送", "拒绝", "没送"))


def _pending(panel) -> dict:
    return getattr(panel, "_pending_submissions", {}) or {}


def _matching_page(client, identity, submission_id: str, *, branch_id: str | None = None):
    event_identity = EventIdentity(
        identity.profile_id,
        identity.backend_id,
        identity.session_id,
        branch_id or identity.branch_id,
        client.instance_id,
        client.instance_epoch,
        "turn:test",
    )
    event = SimpleNamespace(
        category="user_intent",
        payload={"submissionId": submission_id},
        identity=event_identity,
    )
    return TranscriptPage(
        (event,),
        (),
        None,
        1,
        client,
        identity,
        client.projection(identity).history_revision,
    )


@pytest.mark.parametrize("fault", ["timeout", "closed-after-write"])
def test_lost_ack_steering_is_uncertain_and_blocks_duplicate_until_reconciled(
        tmp_path, monkeypatch, fault):
    """已写出但 ACK 丢失：不得报未受理，且重复插话不能生成第二份新 UUID 提交。"""

    def submit_handler(_frame):
        return None  # 写出成功，ACK 永不回来

    panel, lane, turn, transport, client, identity = _case(
        tmp_path, monkeypatch, submit_handler)
    if fault == "closed-after-write":
        transport.raise_after_write = HarnessTransportClosed(
            "connection dropped after session.submit was written")
    try:
        assert _steer(panel, lane) is False
        submissions = _wire_submissions(transport)
        assert len(submissions) == 1, "第一次插话必须写出恰好一条 session.submit"
        first = submissions[0]
        assert first["payload"]["intentKind"] == "steering"
        assert first["payload"]["turnId"] == "turn:live-1"
        assert first["payload"]["text"] == _STEER_TEXT
        first_id = first["submissionId"]

        visible = _visible_text(panel)
        assert "未受理" not in visible, (
            "帧已经写出、引擎可能已经受理，却被报成执行引擎未受理：" + visible)
        assert "没有插进去" not in visible, (
            "ACK 丢失不能断言这句话没进去：" + visible)
        assert _mentions_uncertain(visible), (
            "必须明确说回执未确认/结果未知：" + visible)
        assert panel.input_text() == _STEER_TEXT, "结果未知时输入必须原样保留"
        assert _pending(panel).get(identity) == first_id, (
            "必须复用普通提交的 pending submission 记录（按原 submissionId 核对）")
        assert getattr(panel, "_harness_submit_uncertain", False) is True
        assert lane._steer_mark is None, "未确认受理不能建立计划改写义务"

        # 用户再次按 Ctrl+Enter：不得生成新 UUID 的第二条指令。
        assert _steer(panel, lane) is False
        submissions = _wire_submissions(transport)
        assert len(submissions) == 1, (
            f"ACK 未确认后重复插话写出了第二条 submission：{submissions}")
        assert panel.input_text() == _STEER_TEXT
        assert _pending(panel).get(identity) == first_id
        visible = _visible_text(panel)
        assert "未受理" not in visible, (
            f"被拦截时又误报未受理：{visible}")

        # 无关 submissionId / 另一分支的 durable 事件不能解除拦截（与普通提交同一判据）。
        wrong = _matching_page(client, identity, "submission:someone-else")
        lane.accept_history_page(wrong)
        assert _pending(panel).get(identity) == first_id
        other_branch = _matching_page(client, identity, first_id, branch_id="branch:other")
        lane.accept_history_page(other_branch)
        assert _pending(panel).get(identity) == first_id

        # 匹配的 durable user_intent 到达：清掉 pending，允许下一次新插话。
        lane.accept_history_page(_matching_page(client, identity, first_id))
        assert identity not in _pending(panel)
        assert getattr(panel, "_harness_submit_uncertain", False) is False

        transport.raise_after_write = None
        transport.answer = _submit_answer(
            _reply_result({
                "kind": "submit",
                "receipt": {
                    "turnId": "turn:live-1",
                    "deliveryStatus": {"status": "accepted"},
                },
                "duplicateOf": None,
            }))
        assert _steer(panel, lane, "核对后再补一句") is True
        assert len(_wire_submissions(transport)) == 2, "核对之后的新插话才允许再写一条"
        assert panel.input_text() == ""
    finally:
        _release(panel)


def test_pre_write_failure_is_definite_and_can_steer_again(tmp_path, monkeypatch):
    """写前失败（无任何字节写出）：明确未发送，不记 uncertain，可立即重试。"""
    panel, lane, turn, transport, client, identity = _case(
        tmp_path, monkeypatch, lambda _frame: None)
    try:
        client.close()
        assert _steer(panel, lane) is False
        assert _wire_submissions(transport) == [], "写前失败不许出现任何 session.submit 帧"
        visible = _visible_text(panel)
        assert _mentions_definite_failure(visible), visible
        assert not _mentions_uncertain(visible), (
            "明确的写前失败不该说成回执未确认：" + visible)
        assert identity not in _pending(panel)
        assert getattr(panel, "_harness_submit_uncertain", False) is False
        assert panel.input_text() == _STEER_TEXT

        retry_client, retry_transport = _wire_client()
        retry_transport.answer = _submit_answer(
            _reply_result({
                "kind": "submit",
                "receipt": {
                    "turnId": "turn:live-1",
                    "deliveryStatus": {"status": "accepted"},
                },
                "duplicateOf": None,
            }))
        turn.client = retry_client
        assert lane.offer_steering() is True
        assert len(_wire_submissions(retry_transport)) == 1
        assert panel.input_text() == ""
    finally:
        _release(panel)


def test_explicit_rpc_rejection_is_definite_and_can_steer_again(tmp_path, monkeypatch):
    """明确 RPC 拒绝（非 undelivered）：照旧说未受理，不记 pending，可重试。"""
    panel, lane, _turn, transport, _client, identity = _case(
        tmp_path,
        monkeypatch,
        _reply_error(-32602, "invalid_params", "steering payload rejected"),
    )
    try:
        assert _steer(panel, lane) is False
        assert len(_wire_submissions(transport)) == 1
        visible = _visible_text(panel)
        assert _mentions_definite_failure(visible), visible
        assert not _mentions_uncertain(visible), (
            "明确拒绝不该被归类为 ACK 不确定：" + visible)
        assert identity not in _pending(panel)
        assert getattr(panel, "_harness_submit_uncertain", False) is False
        assert panel.input_text() == _STEER_TEXT

        transport.answer = _submit_answer(
            _reply_result({
                "kind": "submit",
                "receipt": {
                    "turnId": "turn:live-1",
                    "deliveryStatus": {"status": "accepted"},
                },
                "duplicateOf": None,
            }))
        assert lane.offer_steering() is True
        assert len(_wire_submissions(transport)) == 2
    finally:
        _release(panel)


def test_closed_turn_local_refusal_is_definite(tmp_path, monkeypatch):
    """回合关闭/无线上 turnId 时 HarnessTurn.steer 在写前抛 HarnessUnavailable：明确拒绝。"""
    panel, lane, turn, transport, _client, identity = _case(
        tmp_path, monkeypatch, lambda _frame: None)
    try:
        turn._closed = True
        assert _steer(panel, lane) is False
        assert _wire_submissions(transport) == []
        visible = _visible_text(panel)
        assert _mentions_definite_failure(visible), visible
        assert not _mentions_uncertain(visible), (
            "写前的本地拒绝不该被归类为 ACK 不确定：" + visible)
        assert identity not in _pending(panel)
        assert getattr(panel, "_harness_submit_uncertain", False) is False
        assert panel.input_text() == _STEER_TEXT
    finally:
        _release(panel)


def test_explicit_undelivered_receipt_keeps_existing_steering_path(tmp_path, monkeypatch):
    """-32042 + deliveryStatus=undelivered：保持既有未送达留痕路径，不误判 uncertain。"""
    data = {
        "requestedTurnId": "turn:live-1",
        "deliveryStatus": {"status": "undelivered", "reason": "这一轮已经结束"},
    }
    panel, lane, _turn, transport, _client, identity = _case(
        tmp_path,
        monkeypatch,
        _reply_error(-32042, "not_attached", "turn is no longer live", data),
    )
    try:
        assert _steer(panel, lane) is False
        assert len(_wire_submissions(transport)) == 1
        rows = _receipt_rows(panel)
        assert rows and "未送达" in rows[0].text(), [row.text() for row in rows]
        assert "这一轮已经结束" in rows[0].text()
        assert problem_notice.PROBLEM_STEER_DELIVERY in getattr(panel, "_problems", {})
        assert identity not in _pending(panel)
        assert getattr(panel, "_harness_submit_uncertain", False) is False
        assert panel.input_text() == _STEER_TEXT
    finally:
        _release(panel)


def test_accepted_steering_still_sends_one_steering_submission(tmp_path, monkeypatch):
    """正常受理路径不在回归范围外：仍是一条 steering 提交、清输入、上气泡。"""
    panel, lane, _turn, transport, _client, identity = _case(
        tmp_path,
        monkeypatch,
        _reply_result({
            "kind": "submit",
            "receipt": {
                "turnId": "turn:live-1",
                "deliveryStatus": {"status": "accepted"},
            },
            "duplicateOf": None,
        }),
    )
    try:
        bubbles = len(panel._bubbles)
        assert _steer(panel, lane) is True
        submissions = _wire_submissions(transport)
        assert len(submissions) == 1
        assert submissions[0]["payload"]["intentKind"] == "steering"
        assert submissions[0]["payload"]["turnId"] == "turn:live-1"
        assert submissions[0]["payload"]["text"] == _STEER_TEXT
        assert panel.input_text() == ""
        assert len(panel._bubbles) == bubbles + 1
        assert identity not in _pending(panel)
        assert getattr(panel, "_harness_submit_uncertain", False) is False
    finally:
        _release(panel)
