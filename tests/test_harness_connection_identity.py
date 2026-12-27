# -*- coding: utf-8 -*-
"""连上之后核对身份：这条连接是不是**我要的那个 root**（H0-W76）。

事故（`H0-W75-G5-LEGACY-14`，2026-11-18）：验收批起了沙箱实例（独立 APPDATA +
独立 root），第一次发送静默接到了上一轮遗留的孤儿 harness —— 那个孤儿的 root 在
Temp、workspace 是用户桌面、端点是**真 DeepSeek**。3 次请求真的打到了上游。
发现方式是读 `sessions.json` 的时间戳（01:35 而不是本次）。

根因不是"管道名拼错"，而是**连上之后什么都不问**：管道名只由
`sha256(profileId)` 派生，与 root 无关；`hello` 只回来 `profileId`，于是
"同一个 profile、另一个 root"的实例和"我要的那个"在客户端看来一模一样。

本文件的三个用例对应三条验收：

1. 期望 root=A、管道上是 root=B ⇒ **拒绝**（红证就是"以前它不拒绝"）；
2. 同一 root 且同一 connection ⇒ 复用同一条连接（不变）；
3. 诊断面能点名占用者的 root / workspace / pid。
"""
from __future__ import annotations

import json
import os
import sys

import pytest

from pet.harness_client import (
    HarnessConnectError,
    HarnessInstanceMismatch,
    HarnessSupervisor,
    describe_endpoint,
)
from tests.test_harness_client_support import (
    child_env,
    harness_binary,
    isolated,
    wait_until,
    write_script,
)

pytestmark = pytest.mark.skipif(
    harness_binary() is None, reason="build pet-harness and set PET_HARNESS_BIN"
)

PROFILE = "profile:w76-identity"


def _serve(tmp_path, root, workspace, *, profile=PROFILE, connection=None, transport=("pipe" if sys.platform == "win32" else "stdio")):
    """起一个**独立 profile + 独立 root** 的 serve，返回 (supervisor, lease)。

    绝不碰 `profile:local`：用户的产品实例正在那个 profile 上跑。
    """
    script = write_script(tmp_path, [{"text": "ok"}])
    supervisor = HarnessSupervisor(tmp_path / "supervisor", connect_timeout=30)
    extra = ()
    if connection:
        extra = ("--connection-id", connection)
    lease = supervisor.acquire(
        profile,
        root=root,
        workspace=workspace,
        script=script,
        transport=transport,
        env=child_env(tmp_path),
        extra_args=extra,
    )
    return supervisor, lease


@pytest.fixture
def two_roots(tmp_path):
    """两个互不相同的数据根与工作区：A 是"我要的"，B 是"管道的真实主人"。"""
    root_a = tmp_path / "root-a"
    root_b = tmp_path / "root-b"
    workspace_a = tmp_path / "workspace-a"
    workspace_b = tmp_path / "workspace-b"
    for path in (root_a, root_b, workspace_a, workspace_b):
        path.mkdir()
    return root_a, workspace_a, root_b, workspace_b


@pytest.mark.skipif(sys.platform != "win32", reason="命名管道端点与诊断仅 Windows")
def test_a_different_root_uses_a_different_pipe_and_never_attaches(two_roots, tmp_path):
    """①期望 root=A，root=B 的实例在另一条管道上：不串连，也不被连上。

    端点名按 (profile, root) 派生后，"同 profile 另一个 root"在传输层就分开了；
    root=A 的调用方拿不到 B 的端点（`allow_spawn=False` ⇒ 诚实失败），不会悄悄用 B。
    """
    from pet.harness_client import pipe_name_for

    root_a, workspace_a, root_b, workspace_b = two_roots
    owner, lease = _serve(tmp_path, root_b, workspace_b)
    try:
        assert pipe_name_for(PROFILE, root_a) != pipe_name_for(PROFILE, root_b)
        with isolated(tmp_path):
            intruder = HarnessSupervisor(tmp_path / "intruder", connect_timeout=30)
            try:
                with pytest.raises(HarnessConnectError):
                    intruder.acquire(
                        PROFILE, root=root_a, workspace=workspace_a, transport="pipe",
                        env=child_env(tmp_path), allow_spawn=False,
                    )
            finally:
                intruder.close()
    finally:
        lease.close()
        owner.close()


@pytest.mark.skipif(sys.platform != "win32", reason="命名管道端点与诊断仅 Windows")
def test_same_root_different_workspace_is_refused(two_roots, tmp_path):
    """连上同一条管道但 workspace 对不上：仍然拒绝，并点名两边的事实。"""
    root_a, workspace_a, root_b, workspace_b = two_roots
    owner, lease = _serve(tmp_path, root_b, workspace_b)
    try:
        with isolated(tmp_path):
            intruder = HarnessSupervisor(tmp_path / "intruder", connect_timeout=30)
            try:
                with pytest.raises(HarnessInstanceMismatch) as caught:
                    intruder.acquire(
                        PROFILE, root=root_b, workspace=workspace_a, transport="pipe",
                        env=child_env(tmp_path), allow_spawn=False,
                    )
            finally:
                intruder.close()
        message = str(caught.value)
        assert "workspace-b" in message.replace("\\", "/"), message
        assert "workspace-a" in message.replace("\\", "/"), message
        assert caught.value.mismatches, caught.value
    finally:
        lease.close()
        owner.close()


def test_hello_reports_where_the_instance_lives(two_roots, tmp_path):
    """`hello` 必须自报 root / workspace / pid：没有这些事实就没有核对的对象。"""
    root_b, workspace_b = two_roots[2], two_roots[3]
    owner, lease = _serve(tmp_path, root_b, workspace_b, connection="conn:w76", transport="stdio")
    try:
        facts = lease.client.hello.instance_facts
        assert facts.store_root.replace("\\", "/").endswith("root-b"), facts
        assert facts.workspace_root.replace("\\", "/").endswith("workspace-b"), facts
        assert facts.connection_id == "conn:w76", facts
        assert facts.backend_id == "backend:local-harness", facts
        assert facts.server_pid == lease.pid, (facts, lease.pid)
        assert facts.server_started_at, facts
    finally:
        lease.close()
        owner.close()


def test_same_root_and_connection_reuses_the_connection(two_roots, tmp_path):
    """②同一 root 且同一 connection ⇒ 复用（这是不变的用法）。"""
    root_b, workspace_b = two_roots[2], two_roots[3]
    owner, first = _serve(tmp_path, root_b, workspace_b, connection="conn:w76", transport="stdio")
    try:
        second = owner.acquire(
            PROFILE, root=root_b, workspace=workspace_b, transport="stdio",
            env=child_env(tmp_path), extra_args=("--connection-id", "conn:w76"),
        )
        try:
            assert second.client is first.client, "同一 root 同一 connection 应复用同一条连接"
            assert second.mode == "shared", second.mode
        finally:
            second.close()
    finally:
        first.close()
        owner.close()


def test_a_different_connection_on_the_same_root_is_not_reused(two_roots, tmp_path):
    """同一 root、另一个 connection ⇒ 不复用（复用键是 root **且** connection）。"""
    root_b, workspace_b = two_roots[2], two_roots[3]
    owner, first = _serve(
        tmp_path, root_b, workspace_b, connection="conn:w76-a", transport="stdio"
    )
    try:
        with pytest.raises(HarnessInstanceMismatch) as caught:
            owner.acquire(
                PROFILE, root=root_b, workspace=workspace_b, transport="stdio",
                env=child_env(tmp_path), extra_args=("--connection-id", "conn:w76-b"),
            )
        assert "conn:w76-a" in str(caught.value), str(caught.value)
    finally:
        first.close()
        owner.close()


@pytest.mark.skipif(sys.platform != "win32", reason="命名管道端点与诊断仅 Windows")
def test_diagnose_names_the_occupier(two_roots, tmp_path):
    """③诊断面点名占用者的 root / workspace / pid —— 不必读 sessions.json 时间戳。"""
    root_b, workspace_b = two_roots[2], two_roots[3]
    owner, lease = _serve(tmp_path, root_b, workspace_b, connection="conn:w76-diag")
    try:
        report = describe_endpoint(PROFILE, timeout=10.0, store_root=root_b)
        assert report["occupied"] is True, report
        assert report["storeRoot"].replace("\\", "/").endswith("root-b"), report
        assert report["workspaceRoot"].replace("\\", "/").endswith("workspace-b"), report
        assert report["pid"] == lease.pid, (report, lease.pid)
        assert report["connectionId"] == "conn:w76-diag", report
        assert report["serverStartedAt"], report
        # 端口主人是谁这件事必须能被人读出来，不是只给机器看。
        assert "root-b" in report["summary"].replace("\\", "/"), report["summary"]
    finally:
        lease.close()
        owner.close()


def test_diagnose_reports_an_empty_endpoint_honestly(tmp_path):
    """没人占着的 profile：说清楚"没人"，不要编一个主人。"""
    with isolated(tmp_path):
        report = describe_endpoint(
            "profile:w76-empty", timeout=0.5, store_root=tmp_path / "store")
    assert report["occupied"] is False, report
    assert report["reason"], report


def test_path_spelling_is_not_identity(tmp_path):
    """同一个目录的两种拼写必须比成同一个：否则核对会变成"拼写是否逐字相同"，
    每一次正常连接都会被拒（假阳性比漏判更容易毁掉这个机制）。"""
    from pet.harness_client import ConnectionExpectation, InstanceFacts

    root = tmp_path / "root-b"
    root.mkdir()
    facts = InstanceFacts(
        profile_id=PROFILE, store_root=str(root).replace("\\", "/"),
        workspace_root=str(tmp_path).replace("\\", "/"), workspace_id="ws:one",
        backend_id="backend:local-harness", connection_id=None, server_pid=1,
        server_started_at="2026-11-18T00:00:00.000Z",
    )
    native = ConnectionExpectation(
        profile_id=PROFILE, store_root=str(root), workspace_root=str(tmp_path),
        workspace_id="ws:one", backend_id="backend:local-harness", connection_id=None,
    )
    assert native.mismatches(facts) == (), native.mismatches(facts)
    # 真正不同的目录仍然是不同的。
    other = ConnectionExpectation(profile_id=PROFILE, store_root=str(tmp_path / "root-a"))
    assert other.mismatches(facts), "另一个 root 必须被判为不符"


def test_declared_connection_is_read_from_the_argv_it_will_pass(tmp_path):
    """期望只能来自"真的要交出去的那份 argv"：两种写法都要认，重复时以最后一次为准。

    子进程（`clap_lite`）重复 flag 是 last-wins，期望必须同源同序——first-wins 会让
    下面三条重复用例红，进而把"声明 A、实例却是 B"误判成另一个实例。
    """
    from pet.harness_client import read_declared_flag

    assert read_declared_flag(("--connection-id", "conn:one"), "--connection-id") == "conn:one"
    assert read_declared_flag(("--connection-id=conn:two",), "--connection-id") == "conn:two"
    assert read_declared_flag(("--model", "m"), "--connection-id") is None
    assert read_declared_flag((), "--connection-id") is None
    # 重复：split / equal / mixed 都取最后一次声明。
    assert read_declared_flag(
        ("--connection-id", "conn:first", "--connection-id", "conn:last"), "--connection-id"
    ) == "conn:last"
    assert read_declared_flag(
        ("--connection-id=conn:first", "--connection-id=conn:last"), "--connection-id"
    ) == "conn:last"
    assert read_declared_flag(
        ("--connection-id=conn:first", "--connection-id", "conn:last"), "--connection-id"
    ) == "conn:last"
    assert read_declared_flag(
        ("--connection-id", "conn:first", "--connection-id=conn:last"), "--connection-id"
    ) == "conn:last"
    # `--connection-id` 后面紧跟另一个 flag：子进程不把它当值，这里也不能。
    assert read_declared_flag(("--connection-id", "--stdio"), "--connection-id") is None
    # 后面那次没带值不构成声明，也不抹掉前面已经声明的值。
    assert read_declared_flag(
        ("--connection-id", "conn:kept", "--connection-id", "--stdio"), "--connection-id"
    ) == "conn:kept"
    # 期望从同一份最终 argv 读出来，且读到的是最后一个声明（不是另一个来源）。
    expect = HarnessSupervisor(tmp_path).expectation_for(
        PROFILE,
        root=None,
        workspace=None,
        extra_args=("--workspace-id", "workspace:first", "--workspace-id=workspace:last"),
    )
    assert expect.workspace_id == "workspace:last"
