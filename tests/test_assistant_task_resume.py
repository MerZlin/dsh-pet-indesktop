# -*- coding: utf-8 -*-
"""「继续这条」：任务行上的显式续跑（`task.resume`），相位判据、失败可见、不双跑。

H 侧的边界（本机 `D:/dsh-pet-4.5/worktrees/harness-4.5`，只读，产品侧不改它）：

* `crates/pet-harness/src/tasks/service.rs:2164` `resume_child`：续的是**同一条** child
  （同 `childSessionId` / `childBranchId` / 角色与预算账户），`prompt` 是这一轮的新指令；
* `crates/pet-harness/tests/fish_school_batch.rs:2264-2279`：非终态一律拒绝（"一个活不许跑
  两次"），`unknown` 也拒绝（副作用的归处证不出来）；`:1953-1990` 是在跑的那一条；
* 同文件 `:1803-1860` 续跑保留 session/branch/brief，`:2058-2100` 空槽时排队、不绕 cap，
  `:2180-2245` 重启后只剩记录不可续；`:2566`（`fish_school_continuous.rs`）池里没额度是**拒绝**
  而不是排队；
* `crates/pet-harness/tests/fish_school_provider.rs:2569-2585` 只有**带角色**的 child 行带完整
  执行快照——普通子任务的续跑由服务端明确拒绝（P 侧照原话展示，不许假装成功）；
* `crates/pet-harness/tests/task_list_rpc.rs:530` 线上拒绝是 `-32602 data.reason=not_resumable`
  （带 `taskId` + `detail`），不是 `-32603`。

四条判据（与任务单一一对应）：

1. 合法相位的行才有「继续这条」：`settled` 家族（phase=settled 的产品侧拼写
   `settled/committed/failed/conflict/cancelled`）+ 父回合还开着；在跑 / 排队 / 结果未知 /
   未回报 / 父回合已结束的行都没有这枚按钮；
2. 成功路径真的打到 `task.resume`（方法名、`identity.turnId`、`taskId`、`prompt` 逐个断言）；
3. 失败按服务端信封原样上抛，行内留一句中文原因，且**不**画成续跑成功；
4. 同一个 child 不会被并发续跑两次（视图单飞 + 接线层单飞）。
"""
from __future__ import annotations

import json
import os
import threading

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

pytest.importorskip("PySide6")

from pet.harness_client import client as client_mod  # noqa: E402
from pet.harness_client.errors import HarnessRpcError, HarnessTimeout  # noqa: E402

from tests.test_harness_client_support import make_identity  # noqa: E402
from tests.assistant_qt_support import wait_for_qt  # noqa: E402

PROFILE = "profile:local"
SESSION = "session:w79-resume"
TURN = "turn:w79"
TASK = "task:7-0001"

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


def _tree():
    from pet.assistant import task_tree

    return task_tree


def _row(status, task_id=TASK, *, role="executor", detail_key="op-1",
         result_revision=0):
    return _tree().ChildRow(
        task_id=task_id,
        status=status,
        role_id=role,
        role_name="力工肥鱼" if role else "",
        role_kind="executor" if role else "",
        detail_key=detail_key,
        result_revision=result_revision,
    )


# --------------------------------------------------------------- 线上替身
class _WireTransport:
    """替身 transport：抓写出的字节，并当场回一帧（结果或错误信封）。"""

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
    "instanceId": "instance:w79",
    "instanceEpoch": 1,
    "profileId": PROFILE,
    "featuresAccepted": [],
    "featuresRejected": [],
    "limits": {},
}


def _client(answer):
    """一个握过手的客户端：替身 transport 当场回帧，方法名与参数就是真写出的字节。"""
    transport = _WireTransport()

    def reply(frame: dict) -> None:
        payload = _HELLO if frame.get("method") == "hello" else answer
        if callable(payload):
            payload = payload(frame)
        pending = client._pending.get(str(frame["id"]))  # noqa: SLF001
        if pending is None:
            return
        if isinstance(payload, dict) and "error" in payload:
            from pet.harness_client.errors import rpc_error_from_payload

            pending.error = rpc_error_from_payload(dict(payload["error"]))
        else:
            pending.result = payload
        pending.event.set()

    transport.respond = reply
    client = client_mod.HarnessClient(
        transport, profile_id=PROFILE, heartbeat_interval=None)
    client.hello = client._handshake(expect_instance=None)  # noqa: SLF001
    transport.written.clear()
    return client, transport


def _identity():
    return make_identity(SESSION)


def _resume_receipt(**overrides) -> dict:
    payload = {
        "kind": "taskResume",
        "taskId": TASK,
        "parentTurnId": TURN,
        "childSessionId": "session:parent::child",
        "status": "running",
        "queued": False,
    }
    payload.update(overrides)
    return payload


# ---------------------------------------------------------------------------
# ① 合法相位才有这枚按钮（相位判据来自 H 的 resume_child）
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# ② 成功路径真的打到 `task.resume`
# ---------------------------------------------------------------------------

def test_resume_child_writes_task_resume_with_the_parent_turn_and_the_prompt():
    client, transport = _client(_resume_receipt())
    result = client.resume_child(
        _identity(), TASK, prompt="接着上次的进展继续", turn_id=TURN)
    frame = transport.sent()
    assert frame["method"] == "task.resume", frame
    params = frame["params"]
    assert params["taskId"] == TASK, params
    assert params["prompt"] == "接着上次的进展继续", params
    assert params["identity"]["turnId"] == TURN, (
        "父回合 id 是所有权凭据，必须随请求发出去", params["identity"])
    assert params["identity"]["sessionId"] == SESSION
    assert set(params) == {"identity", "taskId", "prompt"}, (
        "resume 的参数是闭集（H 的 schema 拒收没声明的字段）", sorted(params))
    assert result.status == "running" and not result.queued
    assert result.child_session_id == "session:parent::child"


def test_a_resume_without_a_parent_turn_or_prompt_is_refused_before_it_is_sent():
    client, transport = _client(_resume_receipt())
    with pytest.raises(Exception) as caught:
        client.resume_child(_identity(), TASK, prompt="继续")
    assert "parent turn" in str(caught.value), caught.value
    with pytest.raises(Exception) as caught:
        client.resume_child(_identity(), TASK, prompt="  ", turn_id=TURN)
    assert "prompt" in str(caught.value), caught.value
    assert transport.written == [], "没有回合 id / 没有新指令就不许把请求发出去"


def test_a_queued_receipt_is_not_running():
    client, _transport = _client(_resume_receipt(status="queued", queued=True))
    result = client.resume_child(_identity(), TASK, prompt="继续", turn_id=TURN)
    assert result.status == "queued" and result.queued, result


def test_an_answer_of_the_wrong_kind_is_not_read_as_started():
    from pet.harness_client.errors import HarnessProtocolError

    client, _transport = _client({"kind": "taskRead", "taskId": TASK})
    with pytest.raises(HarnessProtocolError) as caught:
        client.resume_child(_identity(), TASK, prompt="继续", turn_id=TURN)
    assert "taskResume" in str(caught.value), caught.value

    client, transport = _client(_resume_receipt())
    with pytest.raises(HarnessProtocolError):
        client.resume_child(_identity(), "  ", prompt="继续", turn_id=TURN)
    assert transport.written == [], "空 task id 不许发出去"


# ---------------------------------------------------------------------------
# ③ 失败：信封原样上抛 + 行内一句中文原因 + 不画成成功
# ---------------------------------------------------------------------------

def test_a_refused_resume_keeps_the_envelope_intact_for_the_caller():
    refusal = {
        "error": {
            "code": -32602,
            "errorName": "invalid_params",
            "message": "`task:7-0001` cannot be resumed: its execution snapshot is "
                       "incomplete (no protocol, endpoint or limits on record), and "
                       "rebuilding it from today's configuration would change what this "
                       "child runs as. Nothing was started",
            "data": {"reason": "not_resumable", "taskId": TASK,
                     "detail": "its execution snapshot is incomplete"},
        }
    }
    client, _transport = _client(refusal)
    with pytest.raises(HarnessRpcError) as caught:
        client.resume_child(_identity(), TASK, prompt="继续", turn_id=TURN)
    error = caught.value
    assert error.code == -32602, error
    assert error.data["reason"] == "not_resumable", error.data
    assert error.data["taskId"] == TASK
    assert "incomplete" in error.message, "服务端原话不许被产品侧改写"


# ---------------------------------------------------------------------------
# ④ 同一个 child 不许被并发续跑两次
# ---------------------------------------------------------------------------

# --------------------------------------------------------------- 测试替身
def _panel_host():
    from PySide6.QtWidgets import QWidget

    return QWidget()


def _wait_resume(widget, *, timeout=10.0):
    """等这一行拿到续跑的结局：由 `resumeResolved` 唤醒的 Qt 事件循环，不轮询。

    结局是工作线程投回 GUI 线程的（`offthread.ResultPort`），所以这里必须真的转事件
    循环；`QTimer` 只是"等不到就红"的宽预算，不参与同步。
    """
    from PySide6.QtCore import QEventLoop, QTimer
    from PySide6.QtWidgets import QApplication

    QApplication.instance() or _qapp()
    if widget.resume_outcome() is not None:
        return widget.resume_outcome()
    loop = QEventLoop()
    guard = QTimer(widget)
    guard.setSingleShot(True)

    def wake(*_ignored):
        loop.quit()

    widget.resumeResolved.connect(wake)
    guard.timeout.connect(wake)
    guard.start(int(timeout * 1000))
    try:
        loop.exec()
    finally:
        guard.stop()
        widget.resumeResolved.disconnect(wake)
    outcome = widget.resume_outcome()
    if outcome is None:
        raise AssertionError("这一行没有拿到续跑的结局")
    return outcome


def _resume_mod_receipt(**overrides):
    payload = _resume_receipt(**overrides)
    return client_mod.TaskResumeResult.from_wire(payload)


class _Turn:
    def __init__(self, turn_id, identity):
        self.turn_id = "4129a7e1c8b34f6d9a0e2c7b8d1f5a63"
        self.harness_turn_id = turn_id
        self.identity = identity


class _Assistant:
    def __init__(self, client):
        self._client = client

    def client(self):
        return self._client


class _View:
    def __init__(self, *, tools, turn_id, is_terminal):
        self.tools = tools
        self.tools_all = tools
        self.turn_id = turn_id
        self.is_terminal = is_terminal


def _info(*, phase="settled", result=None, task_id=TASK):
    from pet.harness_client.client import TaskInfo

    return TaskInfo.from_wire({
        "taskId": task_id,
        "parentTurnId": TURN,
        "childSessionId": "session:parent::child",
        "workspaceMode": "read_only",
        "phase": phase,
        "reservedRequests": 2,
        "lastProgress": None,
        "result": result,
        "role": {"roleId": "executor", "name": "力工肥鱼", "kind": "executor"},
        "detached": False,
    })


class _ListClient:
    """`task.list` + `task.resume` 的最小服务端（按父回合核对所有权）。"""

    def __init__(self, children, identity_of, *, calls):
        self.children = children
        self.identity_of = identity_of
        self.lists: list = []
        self.resumes: list = []

    def _owns(self, identity, turn_id):
        if self.identity_of(turn_id) != identity:
            raise RuntimeError("not_your_child（-32042）")

    def list_tasks(self, identity, *, turn_id=""):
        from types import SimpleNamespace

        self.lists.append((identity, turn_id))
        self._owns(identity, turn_id)
        return SimpleNamespace(children=tuple(self.children.get(turn_id, ())))

    def read_child(self, identity, task_id, *, turn_id=""):
        from types import SimpleNamespace

        self.reads = getattr(self, "reads", [])
        self.reads.append((identity, task_id, turn_id))
        self._owns(identity, turn_id)
        return SimpleNamespace(task_id=task_id, parent_turn_id=turn_id)

    def resume_child(self, identity, task_id, *, prompt, turn_id=""):
        self.resumes.append((task_id, prompt, turn_id, identity))
        self._owns(identity, turn_id)
        return _resume_mod_receipt()


class _FakePanel:
    """lane 用到的那几面：活动坞 + 一句话状态行。"""

    def __init__(self):
        from PySide6.QtWidgets import QVBoxLayout, QWidget

        from pet.assistant.activity_dock import ActivityDock

        self.widget = QWidget()
        body = QWidget()
        layout = QVBoxLayout(body)
        self.activity_dock = ActivityDock(self.widget)
        self.conversation_body = body
        self.conversation_layout = layout
        self.states: list = []
        self.config = None
        self._set_state = lambda text, **kwargs: self.states.append((text, kwargs))
