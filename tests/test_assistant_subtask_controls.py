# -*- coding: utf-8 -*-
"""W69-D1：子任务的两条边界收口后的产品侧守卫（单停一个 child + child 自己的工具行）。

修前（`H0-W68-D1D2` 自己列的边界）：① 产品侧没有 `task.cancel` 的 RPC，行上的「取消」
只能停**整个回合**；② child 自己的工具日志看不到，展开只有摘要与引用。

四条判据：

1. **写出的字节**对了：`task.cancel` / `task.read` 的方法名与参数键逐个断言（身份里必须有
   父回合 `turnId`，否则服务端没法核对所有权）；
2. **只停这一个**：行上的取消走 `task.cancel`，一次只点名一个 `taskId`，绝不碰 `turn.cancel`；
3. **拒绝可读**：`already_settled`（结果里的原因）、`-32042 not_attached`（跨回合）、
   未知 id、以及排空超时四种，各有各的一句人话，不许合成一句"取消失败"；
4. **工具行可见且不带参数正文**：展开读 `task.read` 的 `toolCalls`，画出「工具 · 目标 ·
   结果 · 耗时」；`toolCallsKnown=false` 时说"读不到"，不说"一次都没调"。
"""
from __future__ import annotations

import json
import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from pet.harness_client import client as client_mod  # noqa: E402
from pet.harness_client.errors import HarnessRpcError  # noqa: E402

from tests.test_harness_client_support import make_identity  # noqa: E402

PROFILE = "profile:local"
SESSION = "session:w69-task"
PRODUCT_TURN_ID = "4129a7e1c8b34f6d9a0e2c7b8d1f5a63"

_APP: list = []


def _qapp():
    from PySide6.QtWidgets import QApplication

    if _APP:
        return _APP[0]
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    _APP.append(app)
    return app


# --------------------------------------------------------------- 线上替身
class _WireTransport:
    """替身 transport：抓写出的字节，并按需当场回一帧（真实 `encode_request` 出来的一行）。"""

    kind = "fake"
    started = True

    def __init__(self) -> None:
        self.written: list[bytes] = []
        self.respond = None

    def start(self) -> None:
        return None

    def read_available(self, size: int) -> bytes:
        return b""

    def write(self, data: bytes) -> None:
        self.written.append(bytes(data))
        if self.respond is not None:
            frame = json.loads(bytes(data).decode("utf-8").strip().splitlines()[-1])
            self.respond(frame)

    def close(self) -> None:
        return None

    def sent(self) -> dict:
        assert self.written, "一个字节都没写出去"
        return json.loads(self.written[-1].decode("utf-8").strip().splitlines()[-1])


_HELLO = {
    "kind": "hello",
    "protocolVersion": "ipc/1",
    "minProtocolVersion": "ipc/1",
    "maxProtocolVersion": "ipc/1",
    "instanceId": "instance:w69",
    "instanceEpoch": 1,
    "profileId": PROFILE,
    "featuresAccepted": [],
    "featuresRejected": [],
    "limits": {},
}


def _client(answer) -> tuple[client_mod.HarnessClient, _WireTransport]:
    """一个握过手的客户端：替身 transport 当场回帧，方法名与参数就是真写出的字节。"""
    transport = _WireTransport()

    def reply(frame: dict) -> None:
        payload = _HELLO if frame.get("method") == "hello" else answer
        if callable(payload):
            payload = payload(frame)
        pending = client._pending.get(str(frame["id"]))  # noqa: SLF001
        if pending is not None:
            pending.result = payload
            pending.event.set()

    transport.respond = reply
    client = client_mod.HarnessClient(
        transport, profile_id=PROFILE, heartbeat_interval=None)
    # 只走握手，不起读线程：替身的读端永远是 EOF，起了线程连接就会被判死。
    client.hello = client._handshake(expect_instance=None)  # noqa: SLF001
    transport.written.clear()
    return client, transport


def _identity():
    return make_identity(SESSION)


def _task_cancel_answer(**overrides) -> dict:
    payload = {
        "kind": "taskCancel",
        "taskId": "task:7-0001",
        "parentTurnId": "turn:t1",
        "accepted": True,
        "reason": "cancel_requested",
        "phaseBefore": "running",
        "phase": "settled",
        "cancelRequested": True,
        "settled": True,
        "drained": True,
        "quiescent": True,
        "processesStillRunning": [],
        "note": "the cancel was requested and the child settled within the drain",
    }
    payload.update(overrides)
    return payload


def _task_read_answer(**overrides) -> dict:
    payload = {
        "kind": "taskRead",
        "taskId": "task:7-0001",
        "parentTurnId": "turn:t1",
        "childSessionId": "session:child-1",
        "workspaceMode": "read_only",
        "phase": "running",
        "reservedRequests": 2,
        "wallClockMs": 600_000,
        "toolTimeMs": 300_000,
        "toolTimeSpentMs": 42,
        "toolTimeExhausted": False,
        "toolCalls": [
            {"tool": "fs.read", "targetKind": "file", "target": "notes.txt",
             "outcome": "succeeded", "errorClass": None, "durationMs": 30,
             "arguments": {"secret": "never show this"}},
        ],
        "toolCallsKnown": True,
        "toolCallsTruncated": False,
        "result": None,
    }
    payload.update(overrides)
    return payload


# --------------------------------------------------------------- ① 写出的字节
def test_cancel_child_names_the_parent_turn_and_one_task_id():
    client, transport = _client(_task_cancel_answer())
    result = client.cancel_child(_identity(), "task:7-0001", turn_id="turn:t1")
    frame = transport.sent()
    assert frame["method"] == "task.cancel", frame
    params = frame["params"]
    assert params["taskId"] == "task:7-0001", params
    assert params["reason"] == "user_stop_child", params
    assert params["identity"]["turnId"] == "turn:t1", (
        "父回合 id 是所有权凭据，必须随请求发出去", params["identity"])
    assert params["identity"]["sessionId"] == SESSION
    assert params["identity"]["branchId"] == "branch:main"
    assert result.accepted and result.settled and result.quiescent


def test_a_cancel_without_a_parent_turn_is_refused_before_it_is_sent():
    client, transport = _client(_task_cancel_answer())
    with pytest.raises(Exception) as caught:
        client.cancel_child(_identity(), "task:7-0001")
    assert "parent turn" in str(caught.value), caught.value
    assert transport.written == [], "没有回合 id 就不许把请求发出去"


def test_read_child_carries_the_parent_turn_too():
    client, transport = _client(_task_read_answer())
    view = client.read_child(_identity(), "task:7-0001", turn_id="turn:t1")
    frame = transport.sent()
    assert frame["method"] == "task.read", frame
    assert frame["params"]["taskId"] == "task:7-0001"
    assert frame["params"]["identity"]["turnId"] == "turn:t1"
    assert view.tool_calls[0].tool == "fs.read"
    assert view.tool_calls[0].target == "notes.txt"
    assert view.tool_calls[0].duration_ms == 30
    assert view.tool_calls_known


def test_the_three_cancel_outcomes_have_three_different_sentences():
    from pet.assistant import task_tree

    stopped = task_tree.CancelOutcome(accepted=True, drained=True, settled=True)
    timed_out = task_tree.CancelOutcome(accepted=True, drained=False, settled=True,
                                        phase="settled")
    refused = task_tree.CancelOutcome(reason=task_tree.CANCEL_ALREADY_SETTLED,
                                      phase="settled")
    unknown = task_tree.CancelOutcome(reason=task_tree.CANCEL_UNKNOWN_TASK)
    texts = {stopped.row_text, timed_out.row_text, refused.row_text, unknown.row_text}
    assert len(texts) == 4, texts
    assert timed_out.timed_out and not stopped.timed_out
    assert refused.refused and unknown.refused
    assert "排空" in timed_out.row_text, timed_out.row_text
    assert "不认识" in unknown.row_text, unknown.row_text


# --------------------------------------------------------------- ④ 工具行可见
def _rows(*, live=True):
    from pet.assistant import task_tree

    rows = task_tree.fold([
        {"tool_name": "task.spawn",
         "summary": ("child task:7-0001 is spawned (2 request(s) reserved, "
                     "600000 ms wall clock, 300000 ms tool time)"),
         "outcome": "succeeded", "operation_id": "op-spawn", "turn_id": "turn:t1"},
    ])
    if live:
        return rows
    return task_tree.fold([
        {"tool_name": "task.spawn",
         "summary": ("child task:7-0001 is spawned (2 request(s) reserved, "
                     "600000 ms wall clock, 300000 ms tool time)"),
         "outcome": "succeeded", "operation_id": "op-spawn", "turn_id": "turn:t1"},
        {"tool_name": "task.read", "summary": "task task:7-0001: committed",
         "outcome": "succeeded", "operation_id": "op-read", "turn_id": "turn:t1"},
    ])


def _expand_and_wait(row, *, timeout_ms=20_000):
    """展开这一行，并真等到 `task.read` 的回音落地。

    `task.read` 在**工作线程**里跑（客户端超时 45 s，同步跑等于冻住界面），所以明细
    不是 `toggle()` 一返回就写好的：先挂上那根信号再点，用真事件循环等它（宽预算，
    不猜时序）。
    """
    from PySide6.QtCore import QEventLoop, QTimer

    loop = QEventLoop()
    received: list = []

    def stop(result) -> None:
        received.append(result)
        loop.quit()

    row.childReadResolved.connect(stop)
    timer = QTimer()
    timer.setSingleShot(True)
    timer.timeout.connect(loop.quit)
    timer.start(timeout_ms)
    try:
        row.toggle()
        if not received:      # 万一同线程当场就到：不要再去等一个已经过去的回音
            loop.exec()
    finally:
        timer.stop()
        row.childReadResolved.disconnect(stop)
    assert received, "这一行的工作线程没有回音（超时）"
    return received[0]


def _settle_row(widget, *, timeout=10.0):
    """等这一行真的拿到结局：真的工作线程 + 真的事件循环，宽预算轮询（不猜时序）。"""
    import time

    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or _qapp()
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        app.processEvents()
        if widget.cancel_outcome() is not None:
            return widget.cancel_outcome()
        time.sleep(0.01)
    raise AssertionError("这一行没有拿到取消结局")


def _spawn_row():
    return {
        "tool_name": "task.spawn",
        "summary": ("child task:7-0001 is spawned (2 request(s) reserved, "
                    "600000 ms wall clock, 300000 ms tool time)"),
        "outcome": "succeeded", "operation_id": "op-spawn", "turn_id": "turn:t1",
    }


def _fake_lane_panel():
    import types

    from PySide6.QtWidgets import QLabel, QVBoxLayout, QWidget

    from pet.assistant.activity_dock import ActivityDock

    body = QWidget()
    layout = QVBoxLayout(body)
    layout.addWidget(QLabel("tail", body))
    states = []
    panel = types.SimpleNamespace(
        conversation_body=body,
        conversation_layout=layout,
        activity_dock=ActivityDock(),
        _sync_empty_state=lambda: None,
        _set_state=lambda text, **kwargs: states.append((text, kwargs)),
        states=states,
    )
    return panel, states
