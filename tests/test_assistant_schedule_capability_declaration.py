# -*- coding: utf-8 -*-
"""连接级能力声明属于**产品意图**，不属于"哪个对象先被构造"或"进程里碰巧开着什么"。

`plan-revision-v1` 是每条产品连接都需要的引擎能力：Rust 服务端只有协商接受它才会在
`session.submit` 回执里保留 `deliveryStatus` / `planRevision`；没协商时两者都会被置空，
steering 送达状态与计划版本退化成 legacy。它和调度器开关无关，必须无条件声明。

`scheduleHost.v1` 仍保留原来的两条产品事实：**这份配置**有一个产品面板
（`live_panels` 里属于同一个 `config.dir` 的那一个）且用户要调度器
（`scheduler_enabled`），或者产品壳已装配调度器族（`assembly_for` 非空）。
headless（没有面板）不声明 `scheduleHost.v1`，因为那条连接上的
`scheduleHost.request` 没人能回答；能力声明是按连接协商的。

真实旅程（`real_panel_c4 --journey schedule`）曾复现：`AssistantPanel.__init__` 里的
`refresh_sessions()` 会先建连接，而调度器族之后才装配；所以 `scheduleHost.v1` 不能只
看 `assembly_for`。共享 supervisor 的 `client_kwargs` 在构造时固定
（`supervisor.py::HarnessSupervisor.__init__`），因此首次创建就必须看到这份统一 features，不能依赖面板/
调度器启动先后再补。
"""
from __future__ import annotations

import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest

from pet.assistant import harness_schedule_memory, harness_session
from pet.assistant import live_panels, schedule_host_wiring
from pet.config import Config
from pet.harness_client import HarnessSupervisor
from pet.harness_client.errors import HarnessConnectError
from pet.harness_client.instance_facts import canonical_path
from pet.harness_client.supervisor import release_shared_supervisor, shared_supervisor

PLAN_FEATURE = "plan-revision-v1"
SCHEDULE_FEATURE = "scheduleHost.v1"


def _features_in(client_kwargs: dict) -> list[tuple[str, bool]]:
    raw = (client_kwargs or {}).get("features") or ()
    return [(str(feature.get("name")), bool(feature.get("required"))) for feature in raw]


def _features(options: dict) -> list[tuple[str, bool]]:
    return _features_in(options.get("client_kwargs") or {})


def _feature_names(options: dict) -> list[str]:
    return [name for name, _required in _features(options)]


def _client_feature_names(client_kwargs: dict) -> list[str]:
    return [name for name, _required in _features_in(client_kwargs)]


def _declares_plan(options: dict) -> bool:
    return (PLAN_FEATURE, False) in _features(options)


def _declares_schedule(options: dict) -> bool:
    return (SCHEDULE_FEATURE, False) in _features(options)


class _PanelStandIn:
    """`live_panels` 是弱集合：占位对象必须可被弱引用；`config` 是宿主身份。"""

    def __init__(self, config):
        self.config = config


@pytest.fixture
def panels():
    """按需登记占位面板，用例结束统一摘掉（登记表是进程级的）。返回 `register(config)`。"""
    registered = []

    def register(config):
        panel = _PanelStandIn(config)
        live_panels.register(panel)
        registered.append(panel)
        return panel

    try:
        yield register
    finally:
        for panel in registered:
            live_panels.unregister(panel)


@pytest.fixture
def no_assembly(monkeypatch):
    monkeypatch.setattr(schedule_host_wiring, "assembly_for", lambda config: None)


def _host(tmp_path, name: str, *, enabled: bool = True) -> Config:
    config = Config(base=tmp_path / name)
    config.set("scheduler_enabled", enabled)
    return config


def test_plan_revision_is_declared_without_any_scheduler_or_panel(tmp_path, no_assembly):
    """headless / 调度器关闭：不声明 `scheduleHost.v1`，但连接级 `plan-revision-v1` 必须在。"""
    config = _host(tmp_path, "host", enabled=False)
    options = schedule_host_wiring.supervisor_options(config)

    assert _declares_plan(options)
    assert not _declares_schedule(options)
    assert _feature_names(options) == [PLAN_FEATURE]


def test_plan_revision_is_declared_even_without_a_config(no_assembly):
    options = schedule_host_wiring.supervisor_options(None)

    assert _feature_names(options) == [PLAN_FEATURE]
    assert (PLAN_FEATURE, False) in _features(options)


def test_a_panel_that_connects_before_the_scheduler_family_still_declares_the_capability(
        tmp_path, no_assembly, panels):
    config = _host(tmp_path, "host")
    panels(config)

    options = schedule_host_wiring.supervisor_options(config)
    assert _declares_plan(options)
    assert _declares_schedule(options)
    assert _feature_names(options) == [PLAN_FEATURE, SCHEDULE_FEATURE]


def test_without_a_product_panel_the_scheduler_capability_stays_undeclared(
        tmp_path, no_assembly):
    """headless：没有能回答 `scheduleHost.request` 的宿主，不声明它；计划版本仍要协商。"""
    config = _host(tmp_path, "host")
    options = schedule_host_wiring.supervisor_options(config)

    assert _declares_plan(options)
    assert not _declares_schedule(options)
    assert _feature_names(options) == [PLAN_FEATURE]


def test_a_panel_that_does_not_want_a_scheduler_does_not_declare_it(
        tmp_path, no_assembly, panels):
    config = _host(tmp_path, "host", enabled=False)
    panels(config)
    options = schedule_host_wiring.supervisor_options(config)

    assert _declares_plan(options)
    assert not _declares_schedule(options)
    assert _feature_names(options) == [PLAN_FEATURE]


def test_the_product_shell_keeps_declaring_it_even_with_the_switch_off(
        tmp_path, monkeypatch, panels):
    """生产语义不变：`SchedulerAssembly` 已装配时照旧声明，交给动作层回
    `service_disabled`（"未开启，请在任务面板开启后再试"），不是悄悄拿走工具。"""
    monkeypatch.setattr(schedule_host_wiring, "assembly_for", lambda config: object())
    config = _host(tmp_path, "host", enabled=False)
    panels(config)

    options = schedule_host_wiring.supervisor_options(config)
    assert _declares_plan(options)
    assert _declares_schedule(options)


def test_a_panel_of_another_host_does_not_lend_the_capability_to_this_connection(
        tmp_path, no_assembly, panels):
    """进程里另一个宿主的窗口不是这条连接的宿主。

    这是本批修的中危：判据若读 `registered_count()`，只要进程里还有任何一块面板，
    一条**没有对应面板**的连接也会声明 `scheduleHost.v1`，而它上面的请求没人能答。
    """
    here = _host(tmp_path, "here")
    there = _host(tmp_path, "there")
    panels(there)

    here_options = schedule_host_wiring.supervisor_options(here)
    there_options = schedule_host_wiring.supervisor_options(there)
    assert _declares_plan(here_options)
    assert not _declares_schedule(here_options)
    assert _declares_plan(there_options)
    assert _declares_schedule(there_options)


def test_with_several_panels_each_connection_declares_only_for_its_own_host(
        tmp_path, no_assembly, panels):
    first = _host(tmp_path, "first")
    second = _host(tmp_path, "second")
    unrelated = _host(tmp_path, "unrelated")
    panels(first)
    panels(second)

    assert _declares_plan(schedule_host_wiring.supervisor_options(first))
    assert _declares_schedule(schedule_host_wiring.supervisor_options(first))
    assert _declares_plan(schedule_host_wiring.supervisor_options(second))
    assert _declares_schedule(schedule_host_wiring.supervisor_options(second))
    unrelated_options = schedule_host_wiring.supervisor_options(unrelated)
    assert _declares_plan(unrelated_options)
    assert not _declares_schedule(unrelated_options)


def test_several_panels_on_the_same_host_still_declare_once(
        tmp_path, no_assembly, panels):
    config = _host(tmp_path, "host")
    panels(config)
    panels(config)
    options = schedule_host_wiring.supervisor_options(config)

    assert _feature_names(options) == [PLAN_FEATURE, SCHEDULE_FEATURE]


def test_a_panel_view_of_the_same_directory_is_the_same_host(
        tmp_path, no_assembly, panels):
    """宿主身份是 `config.dir`（与 `assembly_for` 同一把尺），不是配置对象本身。

    产品里子宠面板拿到的是 `SlotRoutedConfig` 视图（`.dir` 指向同一目录），真实旅程
    拿到的是同一个 `Config` 对象；两种都必须认成同一宿主。
    """
    config = _host(tmp_path, "host")
    view = SimpleNamespace(dir=config.dir, path=config.dir / "config-slot-0.json",
                           instance_id="slot-0", data={})
    panels(view)
    options = schedule_host_wiring.supervisor_options(config)

    assert _declares_plan(options)
    assert _declares_schedule(options)


def test_shared_supervisor_first_creation_sees_the_unified_features_in_both_startup_orders(
        tmp_path, monkeypatch):
    """共享 supervisor 只看首次创建的 `client_kwargs`：首次创建就得拿到统一 features。

    两种启动先后都要成立：面板先于调度器族（`assembly_for` 尚为 None），以及调度器族
    先于面板（尚无 `live_panels` 登记）。
    """
    monkeypatch.setattr(schedule_host_wiring, "assembly_for", lambda config: None)
    config = _host(tmp_path, "panel-first")
    panel = _PanelStandIn(config)
    live_panels.register(panel)
    first = shared_supervisor(tmp_path / "sup-panel-first",
                              **schedule_host_wiring.supervisor_options(config))
    try:
        assert _client_feature_names(first.client_kwargs) == [PLAN_FEATURE, SCHEDULE_FEATURE]
        assert _features_in(first.client_kwargs) == [
            (PLAN_FEATURE, False), (SCHEDULE_FEATURE, False)]
    finally:
        release_shared_supervisor(first)
        live_panels.unregister(panel)

    monkeypatch.setattr(schedule_host_wiring, "assembly_for", lambda config: object())
    shell_config = _host(tmp_path, "scheduler-first", enabled=False)
    second = shared_supervisor(tmp_path / "sup-scheduler-first",
                               **schedule_host_wiring.supervisor_options(shell_config))
    try:
        assert _client_feature_names(second.client_kwargs) == [PLAN_FEATURE, SCHEDULE_FEATURE]
    finally:
        release_shared_supervisor(second)


def test_shared_supervisor_first_creation_still_carries_plan_revision_when_scheduler_is_off(
        tmp_path, no_assembly, panels):
    config = _host(tmp_path, "host", enabled=False)
    panels(config)
    supervisor = shared_supervisor(tmp_path / "sup-off",
                                   **schedule_host_wiring.supervisor_options(config))
    try:
        assert _client_feature_names(supervisor.client_kwargs) == [PLAN_FEATURE]
        assert _features_in(supervisor.client_kwargs) == [(PLAN_FEATURE, False)]
    finally:
        release_shared_supervisor(supervisor)


class _HandshakeTransport:
    """真 `HarnessClient` 的替身 transport：只回 hello，接受请求里声明的全部 feature。"""

    kind = "loopback-handshake"
    started = True

    def __init__(self) -> None:
        self.frames: list[dict] = []
        self.client = None

    def start(self) -> None:
        return None

    def read_available(self, size):
        return b""

    def close(self) -> None:
        return None

    def write(self, data) -> None:
        frame = json.loads(bytes(data).decode("utf-8").strip().splitlines()[-1])
        self.frames.append(frame)
        if frame.get("method") != "hello":
            return
        accepted = [str(feature.get("name"))
                    for feature in (frame["params"].get("features") or ())]
        reply = {
            "jsonrpc": "2.0",
            "id": frame["id"],
            "result": {
                "kind": "hello",
                "protocolVersion": "ipc/1",
                "minProtocolVersion": "ipc/1",
                "maxProtocolVersion": "ipc/1",
                "instanceId": "instance:plan-feature",
                "instanceEpoch": 1,
                "profileId": self.client.profile_id or "profile:plan-feature",
                "endpointId": "endpoint:plan-feature",
                "endpointMode": "owned",
                "featuresAccepted": accepted,
                "featuresRejected": [],
                "limits": {},
            },
        }
        self.client._dispatch(reply)


def test_the_real_client_kwargs_reach_hello_and_negotiate_plan_revision_v1(
        tmp_path, no_assembly, panels):
    """真实 `HarnessSupervisor.client_kwargs` → 真实 `HarnessClient` HELLO 帧与协商回执。"""
    config = _host(tmp_path, "host")
    panels(config)
    options = schedule_host_wiring.supervisor_options(config)
    supervisor = HarnessSupervisor(tmp_path / "sup-real", **options)
    try:
        transport = _HandshakeTransport()
        client = supervisor._new_client(
            transport, client_kind="pet-assistant", profile_id="profile:plan-feature")
        transport.client = client
        try:
            hello = client._handshake(expect_instance=None)
            sent = next(frame for frame in transport.frames
                        if frame.get("method") == "hello")
            offered = [str(feature.get("name")) for feature in sent["params"]["features"]]
            assert offered == [PLAN_FEATURE, SCHEDULE_FEATURE]
            assert all(feature.get("required") is False
                       for feature in sent["params"]["features"])
            assert PLAN_FEATURE in hello.features_accepted
            assert SCHEDULE_FEATURE in hello.features_accepted
            assert not hello.features_rejected
        finally:
            client.close()
    finally:
        supervisor.close()

class _ClientLease:
    """`memory_lease` 只需要一个带 `client` 与 `close()` 的租约壳（不触真实传输）。"""

    def __init__(self, client):
        self.client = client
        self.closed = False

    def close(self):
        if not self.closed:
            self.closed = True
            self.client.close()


def _memory_store(tmp_path, *, workspace_id="workspace:scheduled", profile="profile:local"):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    config = Config(base=tmp_path / "config")
    root = harness_session.harness_root(config)
    root.mkdir(parents=True)
    with closing(sqlite3.connect(root / "harness.sqlite3")) as db:
        db.execute("CREATE TABLE meta (key TEXT, value TEXT)")
        db.execute("INSERT INTO meta VALUES ('profile_id', ?)", (profile,))
        db.execute("CREATE TABLE config_documents (namespace TEXT, document TEXT)")
        document = {"workspaces": [{
            "workspaceId": workspace_id,
            "canonicalPath": canonical_path(workspace),
        }]}
        db.execute("INSERT INTO config_documents VALUES (?, ?)",
                   ("harness.execution", json.dumps(document)))
        db.commit()
    owner = {
        "product_id": harness_schedule_memory.product_identity(config),
        "store_id": canonical_path(root),
        "profile_id": profile,
        "workspace_id": workspace_id,
        "backend_id": "backend:local",
    }
    return config, workspace, root, {"host_owner": owner}


def _hello_offered(transport: _HandshakeTransport) -> list[str]:
    sent = next(frame for frame in transport.frames if frame.get("method") == "hello")
    return [str(feature.get("name")) for feature in sent["params"]["features"]]


def _hello_requests_optional(transport: _HandshakeTransport) -> bool:
    sent = next(frame for frame in transport.frames if frame.get("method") == "hello")
    return all(feature.get("required") is False for feature in sent["params"]["features"])


def _handshake_client(supervisor, profile_id, client_kind):
    transport = _HandshakeTransport()
    client = supervisor._new_client(
        transport, client_kind=client_kind, profile_id=profile_id)
    transport.client = client
    hello = client._handshake(expect_instance=None)
    return transport, hello


@pytest.mark.parametrize("enabled, has_panel, expected", [
    (False, False, [PLAN_FEATURE]),
    (True, False, [PLAN_FEATURE]),
    (False, True, [PLAN_FEATURE]),
    (True, True, [PLAN_FEATURE, SCHEDULE_FEATURE]),
])
def test_scheduled_memory_shared_control_lease_declares_plan_revision_and_keeps_schedule_condition(
        tmp_path, monkeypatch, panels, no_assembly, enabled, has_panel, expected):
    """调度记忆的控制租约先创建共享 supervisor 时，也必须走统一 features。

    修前 `memory_lease` 调 `shared_supervisor(state_dir)` 不带 options：若它先于面板/
    调度器创建共享连接，HELLO 既没有 `plan-revision-v1`，也没有按条件声明
    `scheduleHost.v1`。修后两种创建顺序都以同一 `supervisor_options` 为准，且控制租约
    的参数（`--schedule-control-only`、`approval=deny`、无密钥且带系统必需项的隔离 env）不变。
    """
    config, workspace, root, task = _memory_store(tmp_path)
    config.set("scheduler_enabled", enabled)
    if has_panel:
        panels(config)
    monkeypatch.setattr(harness_schedule_memory.platform_facts, "is_windows", lambda: False)

    calls = []
    handshakes = []

    def no_existing_control(self, profile_id, **kwargs):
        calls.append(("existing", profile_id, kwargs))
        return None

    def acquire(self, profile_id, *, transport, **kwargs):
        calls.append(("acquire", profile_id, transport, kwargs))
        loop, hello = _handshake_client(self, profile_id, "pet-schedule-control")
        handshakes.append((self, loop, hello))
        return _ClientLease(loop.client)

    monkeypatch.setattr(HarnessSupervisor, "acquire_existing_control", no_existing_control)
    monkeypatch.setattr(HarnessSupervisor, "acquire", acquire)

    with harness_schedule_memory.memory_lease(config)(task) as client:
        assert len(handshakes) == 1
        supervisor, loop, hello = handshakes[0]
        assert supervisor is not None
        assert _client_feature_names(supervisor.client_kwargs) == expected
        assert _features_in(supervisor.client_kwargs) == [
            (name, False) for name in expected]
        assert _hello_offered(loop) == expected
        assert _hello_requests_optional(loop)
        assert hello.features_accepted == tuple(expected)
        assert not hello.features_rejected
        assert client is loop.client
        assert [entry[0] for entry in calls] == ["existing", "acquire"]
        method, profile_id, lease_transport, params = calls[1]
        assert profile_id == "profile:local"
        assert lease_transport == "stdio"
        assert params["root"] == root
        assert params["workspace"] == canonical_path(workspace)
        assert params["backend_id"] == "backend:local"
        assert params["approval"] == "deny"
        env = params["env"]
        for key in ("TEMP", "TMP", "APPDATA", "LOCALAPPDATA", "USERPROFILE", "HOME"):
            assert Path(env[key]).is_dir() and Path(env[key]).resolve().is_relative_to(Path(root).resolve().parent)
        for key in ("SystemRoot", "SystemDrive", "COMSPEC", "PATHEXT", "WINDIR"):
            if key in os.environ:
                assert env[key] == os.environ[key]
        assert env["PATH"] == os.environ.get("PATH", "")
        assert not any("KEY" in k or "TOKEN" in k or "SECRET" in k for k in env)
        assert params["extra_args"] == (
            "--workspace-id", "workspace:scheduled", "--schedule-control-only")


def test_scheduled_memory_pipe_control_lease_uses_the_same_features(
        tmp_path, monkeypatch, panels, no_assembly):
    """Windows 命名管道的控制租约入口同样通过 `supervisor_options` 装配 client_kwargs。"""
    config, _workspace, _root, task = _memory_store(tmp_path)
    config.set("scheduler_enabled", True)
    panels(config)
    monkeypatch.setattr(harness_schedule_memory.platform_facts, "is_windows", lambda: True)

    attach_calls = []
    handshakes = []

    def attach_control(self, profile_id, **kwargs):
        attach_calls.append((self, profile_id, kwargs))
        loop, hello = _handshake_client(self, profile_id, "pet-schedule-control")
        handshakes.append((self, loop, hello))
        return _ClientLease(loop.client)

    monkeypatch.setattr(HarnessSupervisor, "attach_control", attach_control)
    monkeypatch.setattr(
        harness_schedule_memory, "shared_supervisor",
        lambda *args, **kwargs: pytest.fail("pipe control lease must not create a shared supervisor"))

    with harness_schedule_memory.memory_lease(config)(task) as client:
        assert len(handshakes) == 1
        supervisor, loop, hello = handshakes[0]
        assert _client_feature_names(supervisor.client_kwargs) == [
            PLAN_FEATURE, SCHEDULE_FEATURE]
        assert _hello_offered(loop) == [PLAN_FEATURE, SCHEDULE_FEATURE]
        assert _hello_requests_optional(loop)
        assert hello.features_accepted == (PLAN_FEATURE, SCHEDULE_FEATURE)
        assert client is loop.client
        assert attach_calls[0][0] is supervisor
        assert attach_calls[0][1] == "profile:local"
        params = attach_calls[0][2]
        assert params["workspace"] is None
        assert params["extra_args"] == ()
        assert params["approval"] == "deny"
        assert params["backend_id"] == "backend:local"


def test_scheduled_memory_lease_retries_a_transient_workspace_registry_read(
        tmp_path, monkeypatch, no_assembly):
    config, _workspace, _root, task = _memory_store(tmp_path)
    monkeypatch.setattr(harness_schedule_memory.platform_facts, "is_windows", lambda: False)
    from pet.assistant import workspace_registry

    original = workspace_registry.read_execution_document
    reads = []

    def transiently_unreadable(root):
        reads.append(root)
        if len(reads) == 1:
            return None
        return original(root)

    monkeypatch.setattr(workspace_registry, "read_execution_document", transiently_unreadable)
    monkeypatch.setattr(HarnessSupervisor, "acquire_existing_control", lambda *args, **kwargs: None)
    lease = _ClientLease(SimpleNamespace(close=lambda: None))
    monkeypatch.setattr(HarnessSupervisor, "acquire", lambda *args, **kwargs: lease)

    with harness_schedule_memory.memory_lease(config)(task) as client:
        assert client is lease.client
    assert lease.closed
    assert len(reads) >= 2


@pytest.mark.parametrize("receipt_only", [False, True])
def test_scheduled_memory_lease_persistent_missing_workspace_keeps_identity_boundaries(
        tmp_path, monkeypatch, no_assembly, receipt_only):
    config, _workspace, root, task = _memory_store(tmp_path)
    monkeypatch.setattr(harness_schedule_memory.platform_facts, "is_windows", lambda: False)
    from pet.assistant import workspace_registry

    reads = []

    def missing(root):
        reads.append(root)
        return None

    monkeypatch.setattr(workspace_registry, "read_execution_document", missing)
    monkeypatch.setattr(HarnessSupervisor, "acquire_existing_control", lambda *args, **kwargs: None)
    acquisitions = []
    lease = _ClientLease(SimpleNamespace(close=lambda: None))

    def acquire(*args, **kwargs):
        acquisitions.append(kwargs)
        return lease

    monkeypatch.setattr(HarnessSupervisor, "acquire", acquire)
    if receipt_only:
        with harness_schedule_memory.memory_lease(config, receipt_only=True)(task) as client:
            assert client is lease.client
        assert acquisitions[0]["workspace"] == str(root)
    else:
        with pytest.raises(HarnessConnectError, match="workspace is unavailable"):
            with harness_schedule_memory.memory_lease(config)(task):
                pass
        assert not acquisitions
    assert len(reads) == 2


def test_scheduled_memory_lease_retries_a_transient_meta_read(
        tmp_path, monkeypatch, no_assembly):
    config, _workspace, _root, task = _memory_store(tmp_path)
    monkeypatch.setattr(harness_schedule_memory.platform_facts, "is_windows", lambda: False)
    original = harness_schedule_memory.sqlite3.connect
    attempts = []

    def transiently_unreadable(*args, **kwargs):
        attempts.append((args, kwargs))
        if len(attempts) == 1:
            raise sqlite3.OperationalError("disk I/O error")
        return original(*args, **kwargs)

    monkeypatch.setattr(harness_schedule_memory.sqlite3, "connect", transiently_unreadable)
    monkeypatch.setattr(HarnessSupervisor, "acquire_existing_control", lambda *args, **kwargs: None)
    lease = _ClientLease(SimpleNamespace(close=lambda: None))
    monkeypatch.setattr(HarnessSupervisor, "acquire", lambda *args, **kwargs: lease)

    with harness_schedule_memory.memory_lease(config)(task) as client:
        assert client is lease.client
    assert sum(1 for _args, kwargs in attempts if kwargs.get("timeout") == 0.25) == 2


def test_scheduled_memory_lease_does_not_retry_a_profile_mismatch(
        tmp_path, monkeypatch, no_assembly):
    config, _workspace, root, task = _memory_store(tmp_path)
    with closing(sqlite3.connect(root / "harness.sqlite3")) as database:
        database.execute("UPDATE meta SET value='profile:other' WHERE key='profile_id'")
        database.commit()
    monkeypatch.setattr(harness_schedule_memory.platform_facts, "is_windows", lambda: False)
    original = harness_schedule_memory.sqlite3.connect
    attempts = []

    def counted_connect(*args, **kwargs):
        attempts.append((args, kwargs))
        return original(*args, **kwargs)

    monkeypatch.setattr(harness_schedule_memory.sqlite3, "connect", counted_connect)
    with pytest.raises(HarnessConnectError, match="profile no longer matches"):
        with harness_schedule_memory.memory_lease(config)(task):
            pass
    assert len(attempts) == 1
