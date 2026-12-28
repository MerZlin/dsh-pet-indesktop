# -*- coding: utf-8 -*-
"""N06-4：`question.request` 进产品客户端并挂上已经写好的提问卡（接线，不重写组件）。

三条判据（缺一条就等于"用户在界面上什么都没看到"复发）：

1. 客户端收到一条 `question.request` 控制帧 → 结构化 `QuestionRequest`，
   **不再**是 `ProtocolNotice("unknown notification …")`；
2. `question.respond` 写出的 method 名与参数键与契约一致（抓**实际写出的字节**逐键断言）；
3. 面板收到提问 → 一张卡；同一个 `questionId` 再投一条不会造出第二张，点选项真的
   走 `question.respond`。

字段名来源（不许猜）：
- 通知帧：`crates/pet-rpc/src/server.rs::question_frame`（`identity` / `questionId` /
  `questionRevision` / `requestId` / `operationId` / `expiresAt` / `question` /
  `options` / `defaultAnswer` / `notificationId`）；
- 应答参数：`crates/pet-rpc/src/server.rs::handle_question_respond`（`identity` +
  `questionId` / `questionRevision` / `answer`），方法名在
  `contracts/ipc.schema.json` 的 `methodName` 目录（`question.respond`）。

只替换网络边界（`Transport`）与回合把手（`lane.turn`），面板与卡都是产品原件。
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from pet.harness_client import client as client_mod  # noqa: E402
from pet.harness_client.projection import ProtocolNotice  # noqa: E402

from tests.test_harness_client_support import harness_binary  # noqa: E402

PROFILE = "profile:n06-question"
BACKEND = "backend:local-harness"
SESSION = "session:n06-question"
BRANCH = "branch:main"
TURN = "turn:n06-question-1"
QUESTION = "question:n06-1"
EXPIRES = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat().replace("+00:00", "Z")


class _WireTransport:
    """替身 transport：只抓写出的字节；需要时当场把一条应答喂回客户端。

    `respond` 在**写线程里同步**回一帧：`_request` 已经把 id 登记进 pending 表，
    所以这一点也不越过"真实字节"这条边界（帧照样是 `encode_request` 写出来的）。
    """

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


def _client() -> tuple[client_mod.HarnessClient, _WireTransport]:
    transport = _WireTransport()
    client = client_mod.HarnessClient(
        transport, profile_id=PROFILE, heartbeat_interval=None)
    return client, transport


def _identity() -> dict:
    """线上 `question.request` 的 identity —— **没有** `requestId`。

    这是真帧的形状（实测 `question:1-1-1` 的那一帧）：`requestId` 是同一帧的兄弟字段，
    `identity` 里只有 profile/backend/instance/session/branch/turn/operation。谁把答复的
    身份照抄这一份，服务端就按 `-32042` 拒（`identity.requestId` 缺一维）。
    """
    return {
        "profileId": PROFILE,
        "backendId": BACKEND,
        "instanceId": "instance:n06",
        "instanceEpoch": 1,
        "sessionId": SESSION,
        "branchId": BRANCH,
        "turnId": TURN,
        "operationId": "operation:n06-1",
    }


def _params() -> dict:
    """与服务端 `question_frame` 逐键同形的通知参数。"""
    return {
        "identity": _identity(),
        "questionId": QUESTION,
        "questionRevision": 2,
        "requestId": "request:n06-1",
        "operationId": "operation:n06-1",
        "expiresAt": EXPIRES,
        "question": "报告要用哪个文件名？",
        "options": ["report.md", "季度报告.md"],
        "defaultAnswer": "report.md",
        "notificationId": "notification:question-n06-1",
    }


def _frame() -> dict:
    return {"jsonrpc": "2.0", "method": "question.request", "params": _params()}


# --------------------------------------------------------- ① 收帧 → 结构化对象
def test_a_question_request_is_a_structured_prompt_not_an_unknown_notification():
    """修前：`question.request` 落在 `_dispatch` 最后一行，变成 unknown notification。"""
    client, _transport = _client()
    seen: list = []
    client.subscribe(seen.append)
    try:
        client._dispatch(_frame())  # noqa: SLF001 - 只走读线程那同一个入口
        notices = [item for item in seen if isinstance(item, ProtocolNotice)]
        assert [notice.message for notice in notices] == [], (
            "一条 question.request 仍被当成未知通知丢掉：用户在界面上什么都看不到"
        )
        requests = [item for item in seen if isinstance(item, client_mod.QuestionRequest)]
        assert len(requests) == 1, [type(item).__name__ for item in seen]
        request = requests[0]
        assert request.question_id == QUESTION
        assert request.question_revision == 2
        assert request.question == "报告要用哪个文件名？"
        assert request.options == ("report.md", "季度报告.md")
        assert request.default_answer == "report.md"
        assert request.expires_at == EXPIRES
        assert request.operation_id == "operation:n06-1"
        assert request.request_id == "request:n06-1"
        assert request.route_identity.session_id == SESSION
        assert request.route_identity.branch_id == BRANCH
        assert request.route_identity.turn_id == TURN
        # 也不许只到回调为止：消费队列里必须是同一份东西（回合靠它才能看见）。
        queued = client.next_event(timeout=1.0)
        assert isinstance(queued, client_mod.QuestionRequest)
        assert queued.question_id == QUESTION
    finally:
        client.close()


@pytest.mark.parametrize("field,value", [
    ("questionId", None),        # 没有 id：答复无从对应
    ("questionRevision", 0),     # 服务端比较交换的前提（>= 1）不成立
    ("question", ""),            # 只有 id 没有正文：画出来的是一张空卡
])
def test_a_malformed_question_request_is_a_visible_notice_not_a_silent_drop(field, value):
    """畸形帧仍走 `ProtocolNotice`：静默吞掉等于让回合等到 `expiresAt` 才动。"""
    client, _transport = _client()
    seen: list = []
    client.subscribe(seen.append)
    frame = _frame()
    frame["params"][field] = value
    try:
        client._dispatch(frame)  # noqa: SLF001
    finally:
        client.close()
    notices = [item for item in seen if isinstance(item, ProtocolNotice)]
    assert len(notices) == 1, [type(item).__name__ for item in seen]
    assert "question.request" in notices[0].message
    assert notices[0].raw == frame
    assert not [item for item in seen if isinstance(item, client_mod.QuestionRequest)]


# --------------------------------------------------------- ② 应答 → 线缆形状
def test_question_respond_writes_the_contract_params_byte_for_byte():
    """卡拼出来的那份参数 + `respond_question` = 契约里的四个键，逐键相等。"""
    from pet.chat import question_card as question_mod

    client, transport = _client()
    transport.respond = lambda frame: client._dispatch({  # noqa: SLF001
        "id": frame["id"],
        "result": {
            "kind": "question",
            "questionId": QUESTION,
            "questionRevision": 2,
            "resolved": True,
            "late": False,
            "answeredAt": "2026-11-16T11:00:00.000Z",
        },
    })
    prompt = question_mod.QuestionPrompt.from_notification(_params())
    assert prompt is not None
    params = prompt.respond_params("季度报告.md")
    try:
        result = client.respond_question(params)
    finally:
        client.close()

    frame = json.loads(transport.written[-1].decode("utf-8"))
    assert frame["method"] == question_mod.METHOD_RESPOND == "question.respond"
    assert frame["params"] == params, "发出去的参数与卡拼的那份不一致"
    assert set(frame["params"]) == {"identity", "questionId", "questionRevision", "answer"}
    assert frame["params"]["questionId"] == QUESTION
    assert frame["params"]["questionRevision"] == 2
    assert frame["params"]["answer"] == "季度报告.md"
    identity = frame["params"]["identity"]
    assert identity["requestId"] == _params()["requestId"], (
        "答复身份里少了 requestId：服务端拿它核对作用域，缺一维就是 -32042")
    for key in ("sessionId", "branchId", "turnId", "operationId"):
        assert identity[key] == _identity()[key], key
    assert result.question_id == QUESTION
    assert result.resolved is True and result.late is False


def test_question_respond_from_a_structured_request_keeps_the_full_identity():
    """结构化入口与卡入口写出的键相同：身份仍是那一问自己的五元组。"""
    client, transport = _client()
    transport.respond = lambda frame: client._dispatch({  # noqa: SLF001
        "id": frame["id"],
        "result": {"kind": "question", "questionId": QUESTION, "questionRevision": 2,
                   "resolved": True, "late": False,
                   "answeredAt": "2026-11-16T11:00:00.000Z"},
    })
    seen: list = []
    client.subscribe(seen.append)
    client._dispatch(_frame())  # noqa: SLF001
    request = [item for item in seen if isinstance(item, client_mod.QuestionRequest)][0]
    try:
        client.respond_question(request, "report.md")
    finally:
        client.close()

    frame = json.loads(transport.written[-1].decode("utf-8"))
    assert frame["method"] == "question.respond"
    assert set(frame["params"]) == {"identity", "questionId", "questionRevision", "answer"}
    assert frame["params"]["identity"] == {**_identity(), "requestId": "request:n06-1"}, (
        "结构化入口也要把 requestId 补进身份（线上 identity 里没有它）")
    assert frame["params"]["answer"] == "report.md"


def test_a_card_whose_identity_already_carries_the_request_id_answers_the_same_way():
    """引擎把 `requestId` 放进卡片 identity 之后，两种帧写出的身份必须逐键相同。

    `question_frame` 2026-12-12 起把这一维放进 `identity`（`question_scope_fault` 比的是
    五维，卡片只给四维等于要求每个客户端自己知道第五维在兄弟字段上）。产品仍保留从
    `params.requestId` 补一维的兼容层，好让旧引擎的帧照样答得回去 —— 所以这里钉的是
    **两条路收敛到同一份身份**：既不多一个键，也不因为两处都写而分叉。
    """
    from pet.chat import question_card as question_mod

    new_params = dict(_params())
    new_params["identity"] = {**_identity(), "requestId": "request:n06-1"}
    new_prompt = question_mod.QuestionPrompt.from_notification(new_params)
    old_prompt = question_mod.QuestionPrompt.from_notification(_params())
    assert new_prompt is not None and old_prompt is not None

    written = new_prompt.respond_params("report.md")
    assert set(written["identity"]) == set(_identity()) | {"requestId"}, (
        "答复身份就是卡片那一份五维作用域：不多一维也不少一维")
    assert written["identity"]["requestId"] == "request:n06-1"
    assert written["identity"] == old_prompt.respond_params("report.md")["identity"], (
        "旧帧（requestId 只在兄弟字段）与新帧必须写出同一份身份")


# --------------------------------------------------------- ③ 面板挂卡（一问一张）
class _FakeClient:
    """`question.respond` 那一跳的替身（只需要 `respond_question` 一个面）。"""

    def __init__(self) -> None:
        self.sent: list = []

    def respond_question(self, params):
        self.sent.append(dict(params))
        return None


class _FakeTurn:
    """回合把手的最小面：lane 只需要 `client`（收口路径要 `cancel`/`close`）。"""

    def __init__(self, client) -> None:
        self.client = client

    def cancel(self) -> None:
        return None

    def close(self) -> None:
        return None


def _pump(condition, budget: float = 120.0):
    """轮询等状态（事件同步，不猜固定时长；预算是 CI 慢 runner 的余量）。"""
    import time

    from PySide6.QtWidgets import QApplication

    app = QApplication.instance()
    deadline = time.monotonic() + budget
    while time.monotonic() < deadline:
        app.processEvents()
        if condition():
            return True
        time.sleep(0.02)
    app.processEvents()
    return condition()


# ------------------------------------------------- ④ 真 harness 端到端（没构建就跳过）
HARNESS_BINARY = harness_binary()

pytestmark_e2e = pytest.mark.skipif(
    HARNESS_BINARY is None, reason="pet-harness is not built on this machine"
)


def _option_buttons(card):
    from pet.chat import question_card as question_mod

    return [
        child for child in card.findChildren(question_mod.QPushButton)
        if child.objectName() == question_mod.OPTION_OBJECT
    ]
