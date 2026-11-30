# -*- coding: utf-8 -*-
"""关窗之后的生命周期：迟到的事件不许再建连接，重开助手页仍然连得上。

**真缺陷**（实测）：`close_lane` 收口之后，关窗取消的那条终态是**之后**才到的；它走
既有的 `on_terminal` → `refresh_background_services()` / `panel.refresh_sessions()`，
那两格会把 `HarnessAssistant` 懒建回来并连上新服务 ⇒ stdio 形态下 `pet-harness` 又被
拉起来一个，"关窗即停"漏了一个生命周期（实测：关窗后 `pids=set()`，再跑一次事件循环
就变成 `pids={…}`、`shared_supervisor_count()==1`）。

三条用例，一条一个事实：

1. 关窗后投递一条迟到终态 → **零**连接创建、`shared_supervisor_count()` 不变
   （同一格里，该记的账照记：终态照样落到索引与状态行上）；
2. 关窗**之后重开助手页**（产品里那是一个新面板）→ 照常建立连接——判据是"这一次是
   用户关的窗"，不是"任何一次断开都永不再连"；
3. 面板**没关**时那个"晚到的帧"仍按原地刷新（判据只认关窗，不认断开）。

间谍只有一个接缝：`HarnessAssistant.client()`——stdio 连接真正的创建点
（`_ensure_supervisor` → `supervisor.acquire` → spawn `pet-harness serve`）。间谍自己
只走**登记**那一步（`shared_supervisor(state_dir)`，父任务实测的那个数字就是它）再抛，
`acquire` 一步也不走，所以这几条用例在任何机器上都不起进程、不碰网络。
"""

from __future__ import annotations

import os
import time
import types

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication  # noqa: E402

from pet.assistant import harness_lane as lane_mod  # noqa: E402
from pet.assistant import harness_session as session_mod  # noqa: E402
from pet.assistant import harness_sessions as sessions_mod  # noqa: E402
from pet.harness_client import supervisor as supervisor_mod  # noqa: E402

from tests.test_assistant_harness_attachments import _terminal_view  # noqa: E402
from tests.test_assistant_panel import _FakeService, _pump_deferred  # noqa: E402

_APP: list = []


# --------------------------------------------------------------------------- 夹具
@pytest.fixture(autouse=True)
def _no_real_harness_binary(monkeypatch, tmp_path_factory):
    """这几条只关心"要不要连"，不关心怎么连：把二进制指到不存在的地方。

    不这样做的代价是**真的起一个进程**：面板构造时那次 `refresh_sessions` 会连上去，
    stdio 形态于是 spawn 一个 `pet-harness serve --stdio`（既有夹具
    `test_assistant_background_view._real_panel` 就是如此，本文件不重复付这笔账）。
    指向缺失的二进制之后 `unavailable_reason()` 非空 ⇒ 构造期一次连接都不建，
    用例要数的那几条路径仍然整条跑得到（间谍在 `client()` 上，比二进制检查更早）。
    """
    missing = tmp_path_factory.mktemp("no-harness-bin") / "pet-harness-not-built.exe"
    monkeypatch.setenv("PET_HARNESS_BIN", str(missing))


def _qapp():
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
        _APP.append(app)
    return app


def _pump(predicate, *, timeout: float = 10.0) -> bool:
    app = QApplication.instance() or _qapp()
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        app.processEvents()
        if predicate():
            return True
        time.sleep(0.01)
    return bool(predicate())


def _real_panel(tmp_path):
    """真 `AssistantPanel`（引擎开着 = stdio，传输与连接一行不替换）。"""
    from pet.assistant import panel as asst_panel
    from pet.config import Config

    base = tmp_path / "config-root"
    workspace = tmp_path / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    config = Config(base=base)
    config.set("assistant_harness_engine", "stdio")
    config.set("assistant_harness_root", str(base / "harness-store"))
    config.set("chat_agent_write_root", str(workspace))
    return asst_panel.AssistantPanel(config, service=_FakeService())


class _FakeClient:
    """这一刻"连接"的替身：只数调用，不联网。"""

    def __init__(self) -> None:
        self.list_calls = 0

    def background_list(self, identity, **_kwargs):
        from pet.harness_client.client import BackgroundList

        self.list_calls += 1
        return BackgroundList.from_wire({
            "kind": "backgroundList", "ownerSessionId": "session:x", "processes": [],
            "runningCount": 0, "quiescent": True, "captureLimitBytes": 1_048_576,
            "maxProcesses": 4,
        })


def _wire(panel, client=None):
    """把真接线接到假 client 上（链路一行不替换，只有传输被换掉）。"""
    _qapp()
    from pet.harness_client import SessionIdentity

    from tests.test_harness_projection import IDENTITY

    lane = lane_mod.lane_for(panel)
    assert lane is not None, "引擎开着却没有 Harness 接线"
    # 面板构造期万一真连上过一条，先收口它：这条用例只数**之后**的连接。
    previous, lane._assistant = lane._assistant, None
    if previous is not None:
        try:
            previous.close()
        except Exception:  # noqa: BLE001 - 收口失败不影响断言
            pass
    identity = SessionIdentity(
        profile_id="profile:local", backend_id="backend:local-harness",
        session_id="session:x", branch_id="branch:main")
    client = client if client is not None else _FakeClient()
    lane._assistant = types.SimpleNamespace(
        client=lambda: client, identity=lambda session_id: identity,
        available=lambda: True, close=lambda: None, model_limits={})
    # 这一窗的**规范会话 token**：必须与造帧的夹具逐字相同（`_terminal_view(lane)` 从
    # 这一格取身份，`tests.test_assistant_background_view._view_with_exec_start` 的帧
    # 则带着 `tests.test_harness_projection.IDENTITY`）。真实投影一定带会话身份，迟到帧
    # 守卫拿它与 `harness_session_id()` 逐维比：两边不一致时帧被**正确地**丢掉，这几条
    # 用例就会变成"守卫替我挡了，我什么都没测到"。
    lane.harness_session_id = lambda: IDENTITY["sessionId"]
    return lane, client


def _spy_connections(monkeypatch) -> list:
    """数"要不要连"：每次 `client()` 都进这一个列表（然后抛，什么都不起）。"""
    attempted: list = []
    real_shared = supervisor_mod.shared_supervisor

    def client(self):
        attempted.append(str(getattr(self, "root", "")))
        # 只走登记那一步：`shared_supervisor_count()` 因此与"连了没有"是同一个事实，
        # 而 `supervisor.acquire`（唯一会 spawn `pet-harness` 的地方）一步也不走。
        real_shared(self.root.parent / "supervisor")
        raise session_mod.HarnessUnavailable("spy：这个面板已经收口，不许再连")

    monkeypatch.setattr(session_mod.HarnessAssistant, "client", client)
    return attempted


def _drop(panel) -> None:
    """收尾：再收一次口（幂等）、销毁、把 DeferredDelete 排干。"""
    try:
        lane_mod.close_lane(panel)
    except Exception:  # noqa: BLE001 - 面板可能已经被释放
        pass
    panel.deleteLater()
    _pump_deferred()


# ============================================================ ① 关窗后迟到终态
def test_a_late_terminal_after_close_opens_no_new_connection(tmp_path, monkeypatch):
    """关窗收口之后投递一条终态：零连接、零 supervisor；终态本身照记。"""
    panel = _real_panel(tmp_path)
    try:
        lane, _client = _wire(panel)
        lane_mod.close_lane(panel)
        assert panel._harness_lane is None, "关窗没有把接线摘掉"

        attempted = _spy_connections(monkeypatch)
        before = supervisor_mod.shared_supervisor_count()
        state_before = panel.state_text()

        # 关窗取消的终态就是这样"迟到"的：收口之后才投递到这条排队信号上。
        lane._hop_instance().finished.emit(_terminal_view(lane))
        _pump_deferred()

        assert _pump(lambda: lane.last_view is not None), (
            "迟到的那条终态根本没送到：这条用例没有咬到东西")
        assert lane.last_view.terminal_state == "completed", lane.last_view
        # 该记的账照记：结论行照样写上面板（拒绝的是"重连"，不是"记账"）。
        assert panel.state_text() != state_before, (
            f"迟到终态的结论没有落到状态行：{panel.state_text()!r}")
        # 该停的地方：一次连接创建都没有，注册表里也没有多出 supervisor。
        assert attempted == [], f"关窗之后又去建连接了（{len(attempted)} 次）：这是新起一个 pet-harness"
        assert supervisor_mod.shared_supervisor_count() == before == 0, (
            f"关窗之后 supervisor 注册表从 {before} 变成了 "
            f"{supervisor_mod.shared_supervisor_count()}")
        # 面板侧也不能被"复活"：迟到的刷新（`refresh_sessions` → `lane_for`）不许再拿到
        # 一份新接线——它在产品里会接着发现 Harness 会话，那就又要连一次了。
        panel.refresh_sessions()
        assert attempted == [], "迟到的终态刷新又去建连接了"
        assert lane_mod.lane_for(panel) is None, "关窗之后 lane_for 又把接线建回来了"
    finally:
        _drop(panel)


def test_a_late_view_after_close_reads_no_background_services(tmp_path, monkeypatch):
    """同一条判据的另一半：迟到的**视图**帧（`exec.start`）也不许换一次列表读取。"""
    panel = _real_panel(tmp_path)
    try:
        from tests.test_assistant_background_view import _view_with_exec_start

        lane, client = _wire(panel)
        lane_mod.close_lane(panel)
        attempted = _spy_connections(monkeypatch)

        lane.on_view(_view_with_exec_start())
        _pump_deferred()

        assert attempted == [], "迟到的视图帧又把连接建回来了"
        assert client.list_calls == 0, client.list_calls
    finally:
        _drop(panel)


# ============================================================ ② 重开还能连
def test_reopening_the_assistant_page_after_close_still_connects(tmp_path, monkeypatch):
    """反向（防过度封堵）：关窗只封**这一次**；重开助手页必须照常连上。"""
    closed = _real_panel(tmp_path)
    try:
        _wire(closed)
        lane_mod.close_lane(closed)
        assert lane_mod.lane_for(closed) is None
    finally:
        _drop(closed)

    # 产品里"重开助手"是一个**新**面板：`entry.open_panel` 的槽位在 `finished` 之后
    # 被清空，下次打开新建一个（`_release_committed` 的面板绝不复用）。
    again = _real_panel(tmp_path)
    try:
        attempted = _spy_connections(monkeypatch)
        before = supervisor_mod.shared_supervisor_count()

        lane = lane_mod.lane_for(again)
        assert lane is not None, "关过窗之后重开的**新**面板却拿不到接线（过度封堵）"
        lane.refresh_background_services()

        assert attempted, "重开助手页之后一次连接都没有建立：这一页从此连不上了"
        assert supervisor_mod.shared_supervisor_count() == before + 1, (
            f"重开之后的连接没有真的建立（注册表 {before} → "
            f"{supervisor_mod.shared_supervisor_count()}）")
    finally:
        _drop(again)


# ============================================================ ③ 没关窗就照旧
def test_a_late_frame_without_close_still_refreshes(tmp_path):
    """判据只认"关窗"，不认"断开"：面板没关时那条迟到的终态照旧读一次服务。"""
    panel = _real_panel(tmp_path)
    try:
        lane, client = _wire(panel)

        lane._hop_instance().finished.emit(_terminal_view(lane))
        _pump_deferred()

        assert _pump(lambda: lane.last_view is not None), "终态没有送到"
        # 终态那条既有刷新仍然会去读列表（这是它一直以来的行为）。
        assert _pump(lambda: client.list_calls >= 1), client.list_calls
    finally:
        _drop(panel)
