# -*- coding: utf-8 -*-
"""DS UI 终审 F-06 / F-07 / F-09 修前回归（真实 Qt 面板 + 真实 HarnessLane）。

三项缺陷（见 .scratch/45-release/REVIEW-UI-FINAL-DS-20261215.md）：

* F-06：`HarnessLane._background_local_identity` 只核对 session，不核对当前
  `_selected_branch`。旧 turn 在旧分支、撤回 fork 后 selected 已到新分支时，它仍返回
  旧分支身份；修复方向是复用共享 `gui_identity` 的本地身份解析。
* F-07：子任务展开/收起的实时订阅在 GUI 线程同步执行 `assistant().client()` +
  `session.attach` / `session.detach`（可能懒建连接，attach 默认最长 125 s）。
  展开/收起必须离开 GUI 线程、不懒建连接，且用代次收口迟到的 attach。
* F-09：同一线上 session 从分支 A fork 到分支 B 时 `_sync_task_tree` 未按分支重置
  任务树状态：旧分支行/原父身份（含 detached 子任务）残留，子任务动作计划可携带旧分支。
  设计边界：同一分支内 detached 子任务跨父回合终态继续按原父身份续读必须保留；跨分支
  必须重置/隔离，动作不得带旧分支。

本文件在 lane 修复前按预期为红；不启动真实 provider / pet-harness 子进程，不跑全量
pytest / Cargo / commit。
"""
from __future__ import annotations

import os
import threading
import time
import types

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QThread  # noqa: E402
from PySide6.QtWidgets import QApplication, QWidget  # noqa: E402

from pet.assistant import harness_lane as lane_mod  # noqa: E402
from pet.assistant import harness_session as session_mod  # noqa: E402
from pet.assistant import message_recall  # noqa: E402
from pet.assistant import task_tree  # noqa: E402
from pet.assistant import task_tree_view  # noqa: E402
from pet.assistant import gui_identity  # noqa: E402
from pet.assistant import panel as asst_panel  # noqa: E402
from pet.config import Config  # noqa: E402
from pet.harness_client import HarnessTimeout, SessionIdentity  # noqa: E402
from pet.harness_client.errors import HarnessRpcError  # noqa: E402
from pet.harness_client.client import BackgroundList, TaskInfo  # noqa: E402
from tests.assistant_qt_support import wait_for_qt  # noqa: E402
from tests.test_assistant_panel import _FakeService, _pump_deferred  # noqa: E402

app = QApplication.instance() or QApplication([])

PROFILE = "profile:local"
BACKEND = "backend:local-harness"
MAIN_BRANCH = session_mod.BRANCH_DEFAULT
OLD_BRANCH = "branch:ui-final-old"
NEW_BRANCH = "branch:ui-final-new"
TASK = "task:7-0001"


@pytest.fixture(autouse=True)
def _isolate(monkeypatch, tmp_path):
    """不拉起真实 pet-harness；每条用例从干净的分支登记开始。"""
    monkeypatch.setenv("PET_HARNESS_BIN", str(tmp_path / "no-pet-harness.exe"))
    message_recall.reset_memory()
    yield
    message_recall.reset_memory()


def _make_panel(tmp_path):
    """真实 AssistantPanel + 真实 HarnessLane（模型/传输由各用例替身回答）。"""
    workspace = tmp_path / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    config = Config(base=tmp_path / "config-root")
    config.set("assistant_harness_engine", session_mod.ENGINE_STDIO)
    config.set("assistant_harness_root", str(tmp_path / "harness-store"))
    config.set("chat_agent_write_root", str(workspace))
    config.set("chat_memory_enabled", False)
    assert config.save() is True
    panel = asst_panel.AssistantPanel(config, service=_FakeService())
    lane = lane_mod.HarnessLane(panel)
    panel._harness_lane = lane
    return panel, lane, config, workspace


def _release(panel) -> None:
    lane_mod.close_lane(panel)
    panel.deleteLater()
    _pump_deferred()


def _on_gui() -> bool:
    return QThread.currentThread() == app.thread()


class _Turn:
    def __init__(self, wire_turn: str, identity: SessionIdentity, client=None) -> None:
        self.turn_id = "product-" + wire_turn
        self.harness_turn_id = wire_turn
        self.identity = identity
        self.client = client
        self.cancelled = False
        self.closed = False

    def pending_approvals(self):
        return ()

    def cancel(self, **_kwargs):
        self.cancelled = True
        return types.SimpleNamespace(cancel_requested=True, quiescent=True)

    def close(self) -> None:
        self.closed = True


def _turn(wire_turn: str, identity: SessionIdentity, client=None):
    return _Turn(wire_turn, identity, client)


# ================================================================== F-06
class _BackgroundClient:
    """后台服务传输替身：记录调用线程/身份，可注入延迟与 Timeout。"""

    instance_id = "instance:ui-final-f06"
    instance_epoch = 1
    profile_id = PROFILE
    backend_id = BACKEND
    failure = None
    connection_usable = True

    def __init__(self, *, delay: float = 0.0, timeout: bool = False) -> None:
        self.delay = float(delay)
        self.timeout = bool(timeout)
        self.list_calls: list = []

    def background_list(self, identity, **_kwargs):
        self.list_calls.append(
            (identity, _on_gui(), threading.current_thread().name, time.monotonic()))
        if self.delay:
            threading.Event().wait(self.delay)
        if self.timeout:
            raise HarnessTimeout("session.attach/background.list did not answer in time")
        return BackgroundList.from_wire({
            "kind": "backgroundList",
            "ownerSessionId": str(identity.session_id),
            "processes": [],
            "runningCount": 0,
            "quiescent": True,
        })

    def call(self, method, params, **_kwargs):
        assert method == "history.memorySources", method
        return {"kind": "historyMemorySources", "authority": {"available": True},
                "sources": []}


class _BackgroundAssistant:
    profile_id = PROFILE
    backend_id = BACKEND

    def __init__(self, client) -> None:
        self._client = client
        self.identity_calls: list = []

    def client(self):
        return self._client

    def identity(self, session_id, **_kwargs):
        self.identity_calls.append((session_id, _on_gui(), threading.current_thread().name))
        branch = message_recall.current_branch(self._config, session_id) or MAIN_BRANCH
        return SessionIdentity(PROFILE, BACKEND, session_mod.session_token(session_id), branch)

    def available(self):
        return True

    def close(self) -> None:
        return None


def _f06_fixture(tmp_path):
    panel, lane, config, _workspace = _make_panel(tmp_path)
    client = _BackgroundClient()
    assistant = _BackgroundAssistant(client)
    assistant._config = config
    lane._assistant = assistant
    lane._history_pager = None
    online = lane.harness_session_id()
    old = SessionIdentity(PROFILE, BACKEND, online, OLD_BRANCH)
    lane.turn = _turn("turn:f06", old, client)
    # 撤回 fork 成功：selected 已切到新分支，旧 turn 对象尚未收到终态。
    assert message_recall.remember_branch(config, online, NEW_BRANCH)
    lane.note_recalled_branch(online, "turn:f06", NEW_BRANCH)
    assert lane._selected_branch(online) == NEW_BRANCH
    return panel, lane, config, client, assistant, online, old


def test_f06_background_local_identity_checks_selected_branch_and_uses_shared_helper(tmp_path):
    panel, lane, config, client, _assistant, online, old = _f06_fixture(tmp_path)
    try:
        expected = gui_identity.local_identity(
            lane._assistant, online, lane=lane, client=client, config=config)
        assert expected is not None and expected.branch_id == NEW_BRANCH, expected
        actual = lane._background_local_identity(online, client=client)
        problems = []
        if actual == old or getattr(actual, "branch_id", "") == OLD_BRANCH:
            problems.append(
                "旧 turn 的旧分支身份被返回："
                f"actual={getattr(actual, 'branch_id', actual)!r} "
                f"selected={lane._selected_branch(online)!r}")
        if actual is not None and getattr(actual, "branch_id", "") != NEW_BRANCH:
            problems.append(f"返回身份分支与 selected 不一致：{actual!r}")
        if actual != expected:
            problems.append(
                "未复用共享 gui_identity.local_identity："
                f"actual={actual!r} expected={expected!r}")
        assert not problems, "; ".join(problems)
    finally:
        _release(panel)


def test_f06_background_refresh_does_not_send_selected_mismatch_old_branch(tmp_path):
    panel, lane, _config, client, _assistant, online, old = _f06_fixture(tmp_path)
    try:
        delay = 0.35
        client.delay = delay
        start = time.monotonic()
        assert lane.refresh_background_services()
        elapsed = time.monotonic() - start
        assert wait_for_qt(lambda: not lane._background_busy, budget=5), "后台刷新未收口"
        problems = []
        if elapsed >= delay / 2:
            problems.append(f"refresh_background_services 在 GUI 线程等待了 {elapsed:.3f}s")
        if not client.list_calls:
            problems.append("background_list 没有被调用")
        for identity, gui, thread_name, _at in client.list_calls:
            if identity == old or getattr(identity, "branch_id", "") == OLD_BRANCH:
                problems.append(
                    f"background.list 发往旧分支 {identity.branch_id!r} "
                    f"(selected={lane._selected_branch(online)!r}, thread={thread_name})")
            if gui:
                problems.append(f"background.list 在 GUI 线程执行（{thread_name}）")
        assert not problems, "; ".join(problems)
    finally:
        _release(panel)


def test_f06_background_delayed_timeout_never_reuses_old_branch_identity(tmp_path):
    panel, lane, _config, client, _assistant, online, old = _f06_fixture(tmp_path)
    try:
        client.delay = 0.25
        client.timeout = True
        start = time.monotonic()
        assert lane.refresh_background_services()
        elapsed = time.monotonic() - start
        assert wait_for_qt(lambda: not lane._background_busy, budget=5)
        assert elapsed < 0.12, f"GUI 线程被 Timeout 刷新拖住：{elapsed:.3f}s"
        assert all(identity != old for identity, _gui, _thread, _at in client.list_calls)
        assert all(
            getattr(identity, "branch_id", "") != OLD_BRANCH
            for identity, _gui, _thread, _at in client.list_calls)
    finally:
        _release(panel)


# ================================================================== F-07
class _LazyAssistant:
    """`client()` 是懒建连接的入口；实时订阅不得在 GUI 线程（或任何地方）调它。"""

    profile_id = PROFILE
    backend_id = BACKEND

    def __init__(self, client) -> None:
        self._client = client
        self.client_calls: list = []

    def client(self):
        self.client_calls.append((_on_gui(), threading.current_thread().name))
        return self._client

    def available(self):
        return True

    def close(self) -> None:
        return None


class _SlowLiveClient:
    """实时订阅传输替身：attach/subscribe/detach 可延迟、可 Timeout，并记录线程。"""

    profile_id = PROFILE
    backend_id = BACKEND
    failure = None
    connection_usable = True

    def __init__(self, *, attach_delay: float = 0.0, detach_delay: float = 0.0,
                 attach_timeout: bool = False) -> None:
        self.attach_delay = float(attach_delay)
        self.detach_delay = float(detach_delay)
        self.attach_timeout = bool(attach_timeout)
        self.attach_calls: list = []
        self.attach_threads: list = []
        self.attach_on_gui: list = []
        self.attach_finished = threading.Event()
        self.detach_calls: list = []
        self.detach_threads: list = []
        self.detach_on_gui: list = []
        self.callbacks: list = []
        self.live_events: list = []

    def attach(self, identity, **kwargs):
        self.attach_calls.append((identity, kwargs))
        self.attach_threads.append(threading.current_thread().name)
        self.attach_on_gui.append(_on_gui())
        try:
            if self.attach_delay:
                threading.Event().wait(self.attach_delay)
            if self.attach_timeout:
                raise HarnessTimeout("session.attach did not answer in time")
            return types.SimpleNamespace(subscription_id="sub:child")
        finally:
            self.attach_finished.set()

    def subscribe(self, callback):
        self.callbacks.append(callback)

        def unsubscribe() -> None:
            if callback in self.callbacks:
                self.callbacks.remove(callback)

        return unsubscribe

    def detach(self, subscription_id, *, reason="idle"):
        self.detach_calls.append((subscription_id, reason))
        self.detach_threads.append(threading.current_thread().name)
        self.detach_on_gui.append(_on_gui())
        if self.detach_delay:
            threading.Event().wait(self.detach_delay)
        return {}

    def push(self, text: str) -> None:
        for callback in list(self.callbacks):
            self.live_events.append(text)
            callback(types.SimpleNamespace(text=text, payload={}))


def _child_view():
    return types.SimpleNamespace(
        child_identity=("session:child", "branch:child"),
        tool_calls=(), tool_calls_known=True, tool_time_spent_ms=0,
        tool_calls_truncated=False)


def _spawn_row(task_id: str = TASK, *, turn: str = "turn:t1") -> dict:
    return {
        "tool_name": "task.spawn",
        "summary": (
            f"child {task_id} is spawned (2 request(s) reserved, "
            "600000 ms wall clock, 300000 ms tool time)"),
        "outcome": "succeeded",
        "operation_id": "op-spawn-" + task_id.rsplit("-", 1)[-1],
        "turn_id": turn,
    }


def _live_row_setup(tmp_path, client):
    """真实 QWidget 子任务面板 + lane 实时订阅口，先完成一次快速展开/收起把读结果备好。"""
    panel, lane, _config, _workspace = _make_panel(tmp_path)
    assistant = _LazyAssistant(client)
    lane._assistant = assistant
    host = QWidget()
    subtask_panel = task_tree_view.SubtaskPanel(
        host,
        child_reader=lambda _task_id: _child_view(),
        child_live=lane._subscribe_child_live)
    subtask_panel.show_rows(task_tree.fold([_spawn_row()]), refs={}, parent_terminal=False)
    row = subtask_panel.row_widgets()[0]
    # 快速完成首次展开：读回结果落地后才会调实时订阅。
    row.toggle()
    assert wait_for_qt(lambda: bool(client.attach_calls), budget=5), "首次 attach 未发生"
    assert wait_for_qt(lambda: bool(client.callbacks), budget=5), "首次订阅未建立"
    row.toggle()                                    # 收起，准备下一轮
    assert wait_for_qt(lambda: bool(client.detach_calls), budget=5), "首次 detach 未发生"
    assistant.client_calls.clear()
    client.attach_calls.clear()
    client.attach_threads.clear()
    client.attach_on_gui.clear()
    client.detach_calls.clear()
    client.detach_threads.clear()
    client.detach_on_gui.clear()
    client.attach_finished.clear()
    return panel, lane, host, subtask_panel, row, assistant


def test_f07_child_expand_collapse_do_not_block_gui_or_lazy_connect(tmp_path):
    delay = 0.4
    client = _SlowLiveClient()
    panel, _lane, host, _subtask_panel, row, assistant = _live_row_setup(tmp_path, client)
    try:
        client.attach_delay = delay
        client.detach_delay = delay
        problems = []

        start = time.monotonic()
        row.toggle()                                # 展开
        expand_elapsed = time.monotonic() - start
        if expand_elapsed >= delay / 2:
            problems.append(
                f"展开在 GUI 线程同步等待 attach：{expand_elapsed:.3f}s (delay={delay})")
        if assistant.client_calls:
            problems.append(
                f"实时订阅懒建连接/在 GUI 外调用 client()：{assistant.client_calls!r}")

        if wait_for_qt(lambda: bool(client.attach_calls), budget=5):
            pass
        else:
            problems.append("异步 attach 没有真正发起")
        if any(client.attach_on_gui):
            problems.append(f"session.attach 落在 GUI 线程：{client.attach_threads!r}")

        # 等 attach 的订阅回调建立后再收起。
        assert wait_for_qt(lambda: bool(client.callbacks), budget=5), "attach 未建立订阅"
        start = time.monotonic()
        row.toggle()                                # 收起
        collapse_elapsed = time.monotonic() - start
        if collapse_elapsed >= delay / 2:
            problems.append(
                f"收起在 GUI 线程同步等待 detach：{collapse_elapsed:.3f}s (delay={delay})")
        wait_for_qt(lambda: bool(client.detach_calls), budget=5)
        wait_for_qt(lambda: not client.callbacks, budget=2)
        if not client.detach_calls:
            problems.append("异步 detach 没有真正发起")
        if any(client.detach_on_gui):
            problems.append(f"session.detach 落在 GUI 线程：{client.detach_threads!r}")
        if client.callbacks:
            problems.append("收起后订阅回调仍然挂着")
        if row.live_text():
            problems.append(f"收起后实时旧话未清：{row.live_text()!r}")
        assert not problems, "\n".join(problems)
    finally:
        host.close()
        _release(panel)


def test_f07_collapse_before_attach_completes_tears_down_by_generation(tmp_path):
    delay = 0.4
    client = _SlowLiveClient()
    panel, _lane, host, _subtask_panel, row, assistant = _live_row_setup(tmp_path, client)
    try:
        client.attach_delay = delay
        client.detach_delay = 0.05
        problems = []

        start = time.monotonic()
        row.toggle()                                # 展开，attach 仍在飞
        expand_elapsed = time.monotonic() - start
        if expand_elapsed >= delay / 2:
            problems.append(f"展开阻塞 GUI：{expand_elapsed:.3f}s")
        if assistant.client_calls:
            problems.append(f"实时订阅懒建连接：{assistant.client_calls!r}")

        start = time.monotonic()
        row.toggle()                                # 立刻收起（attach 尚未完成）
        collapse_elapsed = time.monotonic() - start
        if collapse_elapsed >= delay / 2:
            problems.append(f"收起阻塞 GUI：{collapse_elapsed:.3f}s")

        # attach 完成后，代次收口必须在工作线程补 detach，且不残留回调。
        wait_for_qt(lambda: bool(client.detach_calls), budget=5)
        if not client.detach_calls:
            problems.append("attach 完成后迟到的订阅没有被代次收口 detach")
        if any(client.detach_on_gui):
            problems.append(f"代次 detach 落在 GUI 线程：{client.detach_threads!r}")
        wait_for_qt(lambda: not client.callbacks, budget=2)
        if client.callbacks:
            problems.append("收起早于 attach 完成时，订阅回调没有被撤掉")
        client.push("迟到的实时输出")
        _pump_deferred()
        if row.live_text():
            problems.append(f"已收起行的迟到实时文本仍上屏：{row.live_text()!r}")
        assert not problems, "\n".join(problems)
    finally:
        host.close()
        _release(panel)


def test_f07_attach_timeout_does_not_block_gui_or_keep_subscription(tmp_path):
    delay = 0.35
    client = _SlowLiveClient()
    client.attach_delay = delay
    client.attach_timeout = True
    panel, lane, _config, _workspace = _make_panel(tmp_path)
    assistant = _LazyAssistant(client)
    lane._assistant = assistant
    received: list = []
    caught: list = []
    old_hook = threading.excepthook
    threading.excepthook = caught.append
    try:
        problems = []
        start = time.monotonic()
        teardown = lane._subscribe_child_live(_child_view(), received.append)
        elapsed = time.monotonic() - start
        if elapsed >= delay / 2:
            problems.append(
                f"_subscribe_child_live 在 GUI 线程等待 attach/Timeout：{elapsed:.3f}s")
        if assistant.client_calls:
            problems.append(f"实时订阅懒建连接：{assistant.client_calls!r}")
        assert wait_for_qt(lambda: client.attach_finished.is_set(), budget=5), (
            "attach 工作没有结束")
        wait_for_qt(lambda: not client.callbacks, budget=2)
        if client.callbacks:
            problems.append("Timeout 后仍残留订阅回调")
        if callable(teardown):
            start = time.monotonic()
            teardown()
            if time.monotonic() - start >= delay / 2:
                problems.append("Timeout 后的 teardown 仍在 GUI 线程阻塞")
        client.push("不该出现的实时输出")
        if received:
            problems.append(f"Timeout 路径仍向行上送了实时文本：{received!r}")
        if caught:
            problems.append(f"worker 未捕获异常：{[repr(item.exc_value) for item in caught]!r}")
        assert not problems, "\n".join(problems)
    finally:
        threading.excepthook = old_hook
        _release(panel)


# ================================================================== F-09
def _task_info(task_id: str = TASK, *, turn: str = "turn:t1",
               detached: bool = False, phase: str = "running"):
    return TaskInfo.from_wire({
        "taskId": task_id,
        "parentTurnId": turn,
        "childSessionId": "session:child-" + task_id.rsplit("-", 1)[-1],
        "workspaceMode": "shared",
        "phase": phase,
        "reservedRequests": 3,
        "lastProgress": None,
        "result": None,
        "detached": detached,
    })


class _TaskClient:
    """子任务 RPC 替身：按 (branch, turn) 记录读取/动作身份，可注入延迟。

    服务端按 `parentTurnId + sessionId + branchId` 核对所有权（`-32042
    not_your_child`）：替身不再接受任意 `turn_id`，跨回合/跨分支/跨会话一律拒。
    """

    instance_id = "instance:ui-final-f09"
    instance_epoch = 1
    profile_id = PROFILE
    backend_id = BACKEND
    failure = None
    connection_usable = True

    def __init__(self, *, delay: float = 0.0, session_id: str = "") -> None:
        self.delay = float(delay)
        self.session_id = str(session_id or "")
        self.children: dict = {}
        self.list_calls: list = []
        self.read_calls: list = []
        self.cancel_calls: list = []
        self.resume_calls: list = []

    def _wait(self) -> None:
        if self.delay:
            threading.Event().wait(self.delay)

    def _owner_of(self, task_id: str):
        for (branch, turn), rows in self.children.items():
            for row in rows:
                if str(getattr(row, "task_id", "") or "") == str(task_id or ""):
                    parent = str(getattr(row, "parent_turn_id", "") or turn)
                    return str(branch), parent
        return None

    def _require_owner(self, identity, task_id: str, turn_id: str) -> None:
        owner = self._owner_of(task_id)
        branch = str(getattr(identity, "branch_id", "") or "")
        session = str(getattr(identity, "session_id", "") or "")
        parent = str(turn_id or "")
        if owner is None or owner != (branch, parent) or (
                self.session_id and session != self.session_id):
            expected = owner[1] if owner is not None else ""
            raise HarnessRpcError(
                -32042, "not_attached",
                f"task `{task_id}` belongs to `{expected}` (not_your_child)",
                {"reason": "not_your_child"})

    def list_tasks(self, identity, *, turn_id=""):
        self.list_calls.append((identity, turn_id, _on_gui()))
        self._wait()
        if self.session_id and str(identity.session_id) != self.session_id:
            raise HarnessRpcError(
                -32042, "not_attached", "task.list session is not_your_child",
                {"reason": "not_your_child"})
        branches = {branch for branch, turn in self.children if turn == turn_id}
        if branches and str(identity.branch_id) not in branches:
            raise HarnessRpcError(
                -32042, "not_attached", "task.list branch is not_your_child",
                {"reason": "not_your_child"})
        rows = self.children.get((identity.branch_id, turn_id), ())
        return types.SimpleNamespace(children=tuple(rows))

    def read_child(self, identity, task_id, *, turn_id=""):
        self.read_calls.append((identity, task_id, turn_id, _on_gui()))
        self._wait()
        self._require_owner(identity, task_id, turn_id)
        return types.SimpleNamespace(
            task_id=task_id, parent_turn_id=turn_id,
            tool_calls=(), tool_calls_known=True, tool_calls_truncated=False,
            tool_time_spent_ms=0, child_identity=("session:child", "branch:child"))

    def cancel_child(self, identity, task_id, *, turn_id="", reason="user_stop_child"):
        self.cancel_calls.append((identity, task_id, turn_id, reason, _on_gui()))
        self._wait()
        self._require_owner(identity, task_id, turn_id)
        return types.SimpleNamespace(
            task_id=task_id, accepted=True, reason="cancel_requested", phase="settled",
            phase_before="running", settled=True, drained=True, quiescent=True,
            processes_still_running=(), note="")

    def resume_child(self, identity, task_id, *, prompt, turn_id=""):
        self.resume_calls.append((identity, task_id, prompt, turn_id, _on_gui()))
        self._wait()
        self._require_owner(identity, task_id, turn_id)
        return types.SimpleNamespace(
            task_id=task_id, parent_turn_id=turn_id,
            child_session_id="session:child-" + str(task_id).rsplit("-", 1)[-1],
            status="running", queued=False)


class _TaskAssistant:
    profile_id = PROFILE
    backend_id = BACKEND

    def __init__(self, client, config=None) -> None:
        self._client = client
        self._config = config

    def client(self):
        return self._client

    def identity(self, session_id, **kwargs):
        branch = str(kwargs.get("branch_id") or "")
        if not branch and self._config is not None:
            branch = message_recall.current_branch(self._config, session_id) or ""
        return SessionIdentity(
            PROFILE, BACKEND, session_mod.session_token(session_id),
            branch or MAIN_BRANCH)

    def available(self):
        return True

    def close(self) -> None:
        return None


def _f09_fixture(tmp_path):
    panel, lane, config, _workspace = _make_panel(tmp_path)
    online = lane.harness_session_id()
    client = _TaskClient(session_id=online)
    assistant = _TaskAssistant(client, config)
    lane._assistant = assistant
    lane._history_pager = None
    lane._task_read_interval = 0.0
    return panel, lane, config, client, online


def _view(online: str, branch: str, turn: str, *, tools=(), terminal: bool = False):
    return types.SimpleNamespace(
        session_id=online, branch_id=branch, turn_id=turn,
        is_terminal=bool(terminal), tools=tuple(tools))


def _wait_task_reads(lane, budget=5.0) -> bool:
    return wait_for_qt(lambda: not lane._task_read_busy, budget=budget)


def _plan_identity(plan):
    args = getattr(plan, "args", ())
    return args[1] if len(args) > 1 else None


def _plan_parent_identities(plan) -> list:
    args = getattr(plan, "args", ())
    parents = args[2] if len(args) > 2 and isinstance(args[2], dict) else {}
    return [identity for identity, _turn in parents.values() if identity is not None]


def test_f09_same_session_fork_branch_switch_resets_task_state_and_actions(tmp_path):
    panel, lane, config, client, online = _f09_fixture(tmp_path)
    try:
        branch_a = "branch:fork-a"
        branch_b = "branch:fork-b"
        identity_a = SessionIdentity(PROFILE, BACKEND, online, branch_a)
        identity_b = SessionIdentity(PROFILE, BACKEND, online, branch_b)
        client.children[(branch_a, "turn:t1")] = [_task_info(TASK, turn="turn:t1")]
        lane.turn = _turn("turn:t1", identity_a, client)
        lane._sync_task_tree(_view(
            online, branch_a, "turn:t1", tools=(_spawn_row(TASK, turn="turn:t1"),)))
        assert _wait_task_reads(lane), "分支 A 首次 task.list 未收口"
        assert wait_for_qt(
            lambda: lane._task_tree is not None
            and TASK in {row.task_id for row in lane._task_tree.rows()}, budget=5)
        assert lane._child_parents.get(TASK, (None, ""))[0].branch_id == branch_a

        # 同 session 撤回 fork 到分支 B；下一帧视图也在分支 B。
        assert message_recall.remember_branch(config, online, branch_b)
        lane.note_recalled_branch(online, "turn:t1", branch_b)
        lane.turn = _turn("turn:t2", identity_b, client)
        client.list_calls.clear()
        lane._sync_task_tree(_view(online, branch_b, "turn:t2", tools=()))
        assert _wait_task_reads(lane), "分支 B 切换后的读取未收口"

        problems = []
        if TASK in lane._task_rows:
            problems.append(f"同 session 换分支后仍保留旧分支任务行：{list(lane._task_rows)}")
        tree_ids = ({row.task_id for row in lane._task_tree.rows()}
                    if lane._task_tree is not None else set())
        if TASK in tree_ids:
            problems.append(f"旧分支任务行仍画在分支 B 的任务树上：{sorted(tree_ids)}")
        for task_id, (identity, _turn_id) in lane._child_parents.items():
            if identity is not None and identity.branch_id == branch_a:
                problems.append(
                    f"_child_parents 保留旧分支身份：{task_id} -> {identity.branch_id}")
        for _turn_id, identity in lane._task_turn_ids.items():
            if identity is not None and identity.branch_id == branch_a:
                problems.append(f"_task_turn_ids 保留旧分支身份：{_turn_id} -> {identity.branch_id}")
        for turn_id, snapshot in lane._task_lists.items():
            identity = getattr(snapshot, "identity", None)
            if identity is not None and identity.branch_id == branch_a:
                problems.append(f"_task_lists 保留旧分支快照：{turn_id} -> {identity.branch_id}")
        for identity, _turn_id, gui in client.list_calls:
            if identity.branch_id == branch_a:
                problems.append(f"换分支后仍按旧分支发 task.list：{identity.branch_id}")
            if gui:
                problems.append("task.list 在 GUI 线程执行")

        plans = {
            "read": lane._child_read_plan(TASK),
            "cancel": lane._child_cancel_plan(TASK),
            "resume": lane._child_resume_plan(TASK),
        }
        for name, plan in plans.items():
            identity = _plan_identity(plan)
            if identity is not None and identity.branch_id == branch_a:
                problems.append(f"{name} 计划携带旧分支身份：{identity.branch_id}")
            if identity is not None and identity.branch_id != branch_b:
                problems.append(f"{name} 计划身份不是当前分支：{identity.branch_id}")
            for parent_identity in _plan_parent_identities(plan):
                if parent_identity.branch_id == branch_a:
                    problems.append(
                        f"{name} 计划 parents 携带旧分支身份：{parent_identity.branch_id}")
        assert not problems, "\n".join(problems)
    finally:
        _release(panel)


def test_f09_branch_switch_drops_old_branch_detached_child_reads(tmp_path):
    panel, lane, config, client, online = _f09_fixture(tmp_path)
    try:
        branch_a = "branch:fork-detached-a"
        branch_b = "branch:fork-detached-b"
        identity_a = SessionIdentity(PROFILE, BACKEND, online, branch_a)
        identity_b = SessionIdentity(PROFILE, BACKEND, online, branch_b)
        client.children[(branch_a, "turn:t1")] = [
            _task_info(TASK, turn="turn:t1", detached=True)]
        lane.turn = _turn("turn:t1", identity_a, client)
        lane._sync_task_tree(_view(
            online, branch_a, "turn:t1", tools=(_spawn_row(TASK, turn="turn:t1"),)))
        assert _wait_task_reads(lane), "分支 A detached 子任务列表未收口"
        assert wait_for_qt(
            lambda: lane._task_tree is not None
            and TASK in {row.task_id for row in lane._task_tree.rows()}, budget=5)

        assert message_recall.remember_branch(config, online, branch_b)
        lane.note_recalled_branch(online, "turn:t1", branch_b)
        lane.turn = _turn("turn:t2", identity_b, client)
        client.list_calls.clear()
        lane._sync_task_tree(_view(online, branch_b, "turn:t2", tools=()))
        assert _wait_task_reads(lane), "分支 B 切换后的 detached 续读未收口"

        problems = []
        if TASK in lane._task_rows:
            problems.append("跨分支仍保留旧分支 detached 子任务行")
        old_reads = [
            (identity.branch_id, turn_id)
            for identity, turn_id, _gui in client.list_calls
            if identity.branch_id == branch_a
        ]
        if old_reads:
            problems.append(f"分支 B 仍按旧分支原父身份续读 detached 子任务：{old_reads}")
        assert not problems, "\n".join(problems)
    finally:
        _release(panel)


def test_f09_detached_child_still_persists_across_turns_within_same_branch(tmp_path):
    """设计边界守卫：同一分支内 detached 子任务跨父回合终态保留并按原父身份续读。"""
    panel, lane, _config, client, online = _f09_fixture(tmp_path)
    try:
        branch = "branch:same-branch"
        identity = SessionIdentity(PROFILE, BACKEND, online, branch)
        client.children[(branch, "turn:t1")] = [
            _task_info(TASK, turn="turn:t1", detached=True)]
        lane.turn = _turn("turn:t1", identity, client)
        lane._sync_task_tree(_view(
            online, branch, "turn:t1", tools=(_spawn_row(TASK, turn="turn:t1"),)))
        assert _wait_task_reads(lane)
        assert wait_for_qt(
            lambda: lane._task_tree is not None
            and TASK in {row.task_id for row in lane._task_tree.rows()}, budget=5)

        # 父回合终态：detached 后台活仍在跑，行不许消失。
        lane._sync_task_tree(_view(
            online, branch, "turn:t1", tools=(_spawn_row(TASK, turn="turn:t1"),),
            terminal=True))
        assert _wait_task_reads(lane)
        assert wait_for_qt(
            lambda: lane._task_tree is not None
            and TASK in {row.task_id for row in lane._task_tree.rows()}, budget=5), (
            "同分支父回合终态把 detached 子任务整块收掉了")
        assert lane._task_tree.rows()[0].status == "running"

        # 下一回合同分支：后台活仍留坞里，并按原父回合身份续读。
        client.list_calls.clear()
        lane.turn = _turn("turn:t2", identity, client)
        lane._sync_task_tree(_view(online, branch, "turn:t2", tools=()))
        assert _wait_task_reads(lane)
        assert wait_for_qt(
            lambda: lane._task_tree is not None
            and TASK in {row.task_id for row in lane._task_tree.rows()}, budget=5)
        parent = lane._child_parents.get(TASK)
        assert parent is not None and parent[1] == "turn:t1", parent
        assert parent[0] is not None and parent[0].branch_id == branch, parent
        assert any(
            identity.branch_id == branch and turn_id == "turn:t1"
            for identity, turn_id, _gui in client.list_calls), client.list_calls
    finally:
        _release(panel)


# ================================================================== DELIVERY F1
def _f1_setup(tmp_path, *, branch="branch:f1-parent", task_ids=(TASK,)):
    panel, lane, config, client, online = _f09_fixture(tmp_path)
    identity = SessionIdentity(PROFILE, BACKEND, online, branch)
    client.children[(branch, "turn:t1")] = [
        _task_info(task_id, turn="turn:t1", detached=True) for task_id in task_ids]
    lane.turn = _turn("turn:t1", identity, client)
    lane._sync_task_tree(_view(
        online, branch, "turn:t1",
        tools=tuple(_spawn_row(task_id, turn="turn:t1") for task_id in task_ids)))
    assert _wait_task_reads(lane), "父回合首次 task.list 未收口"
    assert wait_for_qt(
        lambda: lane._task_tree is not None
        and all(task_id in {row.task_id for row in lane._task_tree.rows()}
                for task_id in task_ids), budget=5)
    return panel, lane, config, client, online, identity


def test_f1_task_client_stub_enforces_parent_turn_and_branch_ownership(tmp_path):
    panel, _lane, _config, client, online = _f09_fixture(tmp_path)
    try:
        branch = "branch:f1-owner"
        identity = SessionIdentity(PROFILE, BACKEND, online, branch)
        other_branch = SessionIdentity(PROFILE, BACKEND, online, "branch:f1-owner-other")
        other_session = SessionIdentity(
            PROFILE, BACKEND, "session:f1-owner-other-session", branch)
        client.children[(branch, "turn:t1")] = [_task_info(TASK, turn="turn:t1")]
        for action in (
            lambda: client.cancel_child(identity, TASK, turn_id="turn:t2"),
            lambda: client.cancel_child(identity, TASK, turn_id=""),
            lambda: client.cancel_child(other_branch, TASK, turn_id="turn:t1"),
            lambda: client.cancel_child(other_session, TASK, turn_id="turn:t1"),
            lambda: client.read_child(identity, TASK, turn_id="turn:t2"),
        ):
            with pytest.raises(HarnessRpcError) as caught:
                action()
            assert caught.value.code == -32042, caught.value
            assert caught.value.data == {"reason": "not_your_child"}, caught.value.data
        client.cancel_child(identity, TASK, turn_id="turn:t1")
        client.read_child(identity, TASK, turn_id="turn:t1")
    finally:
        _release(panel)


def test_f1_cancel_after_parent_turn_ended_uses_original_parent(tmp_path):
    branch = "branch:f1-ended"
    panel, lane, _config, client, online, identity = _f1_setup(tmp_path, branch=branch)
    try:
        lane._sync_task_tree(_view(
            online, branch, "turn:t1",
            tools=(_spawn_row(TASK, turn="turn:t1"),), terminal=True))
        assert _wait_task_reads(lane)
        lane.turn = None
        outcome = lane._on_child_cancel(TASK)
        assert outcome.accepted and outcome.settled, (
            f"父回合结束后无法停止 detached child：{outcome.note!r}")
        assert client.cancel_calls[-1][:3] == (identity, TASK, "turn:t1"), (
            client.cancel_calls[-1])
    finally:
        _release(panel)


def test_f1_cancel_in_next_turn_same_branch_uses_original_parent(tmp_path):
    branch = "branch:f1-next"
    panel, lane, _config, client, online, identity = _f1_setup(tmp_path, branch=branch)
    try:
        lane.turn = _turn("turn:t2", identity, client)
        lane._sync_task_tree(_view(online, branch, "turn:t2", tools=()))
        assert _wait_task_reads(lane)
        assert wait_for_qt(
            lambda: lane._task_tree is not None
            and TASK in {row.task_id for row in lane._task_tree.rows()}, budget=5)
        outcome = lane._on_child_cancel(TASK)
        assert outcome.accepted and outcome.settled, (
            f"下一回合停止跨回合 detached child 被拒：{outcome.note!r}")
        assert client.cancel_calls[-1][:3] == (identity, TASK, "turn:t1"), (
            client.cancel_calls[-1])
    finally:
        _release(panel)


def test_f1_cancel_after_live_turn_moves_to_other_branch_uses_original_parent(tmp_path):
    branch = "branch:f1-parent-branch"
    panel, lane, _config, client, online, identity = _f1_setup(tmp_path, branch=branch)
    try:
        other = SessionIdentity(PROFILE, BACKEND, online, "branch:f1-other-branch")
        lane.turn = _turn("turn:t2", other, client)
        outcome = lane._on_child_cancel(TASK)
        assert outcome.accepted and outcome.settled, (
            f"活回合换分支后停止旧父回合 child 被拒：{outcome.note!r}")
        assert client.cancel_calls[-1][:3] == (identity, TASK, "turn:t1"), (
            client.cancel_calls[-1])
    finally:
        _release(panel)


def test_f1_read_cancel_resume_plans_share_original_parent_basis(tmp_path):
    branch = "branch:f1-basis-parent"
    panel, lane, _config, client, online, identity = _f1_setup(tmp_path, branch=branch)
    try:
        other = SessionIdentity(PROFILE, BACKEND, online, "branch:f1-basis-other")
        lane.turn = _turn("turn:t2", other, client)
        plans = {
            "read": lane._child_read_plan(TASK),
            "cancel": lane._child_cancel_plan(TASK),
            "resume": lane._child_resume_plan(TASK),
        }
        for name, plan in plans.items():
            args = plan.args
            assert args[1] == identity, (
                f"{name} 计划未使用原父回合身份：{args[1]!r}")
            assert args[2] == "turn:t1", (
                f"{name} 计划未使用原父回合：{args[2]!r}")
    finally:
        _release(panel)


def test_f1_batch_stop_after_parent_turn_ended_uses_original_parent(tmp_path):
    branch = "branch:f1-batch"
    task2 = "task:7-0002"
    panel, lane, _config, client, online, identity = _f1_setup(
        tmp_path, branch=branch, task_ids=(TASK, task2))
    try:
        tree = lane._task_tree
        assert tree is not None and len(tree.stoppable_rows()) == 2, (
            [row.task_id for row in tree.rows()] if tree is not None else None)
        lane.turn = None
        tree.stop_all()
        assert wait_for_qt(
            lambda: not tree._stop_all_busy
            and all(widget.cancel_outcome() is not None
                    for widget in tree.row_widgets()), budget=5)
        outcomes = [widget.cancel_outcome() for widget in tree.row_widgets()]
        assert all(outcome.accepted for outcome in outcomes), (
            [outcome.note for outcome in outcomes])
        calls = {(item[0], item[1], item[2]) for item in client.cancel_calls}
        assert calls == {
            (identity, TASK, "turn:t1"),
            (identity, task2, "turn:t1"),
        }, calls
    finally:
        _release(panel)
