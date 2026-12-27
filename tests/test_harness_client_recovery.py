# -*- coding: utf-8 -*-
"""Supervisor 仲裁与断线高水位恢复（真实 named pipe + 真实 `pet-harness serve`）。

为什么必须用管道而不是 stdio：stdio 的连接与进程同生共死，断了就没有"服务还在、
客户端换个连接接着看"这个场景；R2 要的正是它——界面没了，回合与 journal 还在，
重来之后从已应用 sequence 接着取，不漏中间任何一条。

这里的分工：
- **仲裁**：同一 profile 不许起第二个服务；服务已在就 attach，不在才 spawn；同进程
  内第二个占用复用同一条连接（R1 端点是单连接，见报告的限制一节）。
- **恢复**：连接断开（界面崩溃）后重新接入，用 `cursor=已应用 sequence` 取回
  (cursor, H] 的连续重放；服务被重启时同样只重放、不重放已看过的、不跳洞。

Windows only：管道端点只在 Windows 上存在（Unix 是 socket，本切片未覆盖）。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time

import pytest

from pet.harness_client import (
    HarnessClient,
    HarnessConnectError,
    HarnessRpcError,
    HarnessSupervisor,
    HarnessTransportClosed,
    NamedPipeTransport,
    Submission,
    serve_argv,
)

from tests.test_harness_client_support import (
    closes_port,
    harness_binary,
    isolated,
    make_identity,
    wait_until,
    write_script,
)

HARNESS_BINARY = harness_binary()
pytestmark = pytest.mark.skipif(
    os.name != "nt" or HARNESS_BINARY is None,
    reason="named pipe endpoints require Windows and a built pet-harness",
)


def _supervisor(tmp_path, *, keep_alive: bool = False) -> HarnessSupervisor:
    return HarnessSupervisor(
        tmp_path / "state",
        binary=HARNESS_BINARY,
        connect_timeout=30.0,
        request_timeout=45.0,
        keep_alive=keep_alive,
    )


def test_a_second_lease_shares_one_connection_per_profile(tmp_path):
    profile = "profile:r2-arbitration"
    with isolated(tmp_path):
        supervisor = _supervisor(tmp_path)
        script = write_script(tmp_path, [{"text": "one answer", "finishReason": "stop"}])
        identity = make_identity("session:arbitration", profile=profile)
        try:
            first = supervisor.acquire(
                profile, root=tmp_path / "root", script=script, transport="pipe"
            )
            assert first.mode == "spawned", "没有端点时必须由 supervisor 起服务"
            assert first.client.hello.endpoint_mode == "windows-named-pipe"
            assert first.pid and first.pid > 0
            state = supervisor.read_state(profile)
            assert state.get("pid") == first.pid
            assert state.get("pipeName") == first.pipe_name

            second = supervisor.acquire(profile, transport="pipe", client_kind="pet-headless")
            assert second.mode == "shared"
            assert second.client is first.client, "同一 profile 只许有一条连接"
            assert supervisor.status()["profiles"][profile]["leases"] == 2

            identity2 = make_identity("session:arbitration-shared", profile=profile)
            second.client.attach(identity2)
            second.client.submit(Submission(identity2, "submission:shared1", {"text": "hi"}))
            second.client.wait_for_terminal(identity2, timeout=60)

            supervisor.release(first)
            assert supervisor.status()["profiles"][profile]["leases"] == 1
            root = tmp_path / "root"
            assert closes_port(profile, store_root=root), "还有租约时不许停服务"

            supervisor.release(second)
            wait_until(lambda: not closes_port(profile, store_root=root), timeout=30)
            assert supervisor.read_state(profile) == {}
            assert identity.session_id != identity2.session_id
        finally:
            supervisor.close()


def _stop(process: subprocess.Popen) -> None:
    """回收一个自己起的子进程：正常收尾、启动失败、断言失败都走这一条。

    只 terminate 不 kill 时，真有进程不理会 terminate，`wait` 到期就抛异常，孤儿照样
    留下。留着它的代价不是内存，是它按 profile 占住同名命名管道，下一次 `serve` 直接
    `named pipe … is already owned by another process` 退出（D1 复验 §3.1 的现场）。
    """
    try:
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=10)
    finally:
        if process.stderr is not None:
            process.stderr.close()


def _external_server(tmp_path, profile: str, script) -> subprocess.Popen:
    """手工起一个服务，模拟"另一个进程已经在跑这个 profile 的服务"。

    第一行 stderr **不一定**是 `listening on`：`pet-harness` 先报一次模型能力是谁声明的
    （`crates/pet-providers/src/limits.rs` 的三源优先级），所以这里读到那一行为止，
    而不是只读一行。

    读不到 `listening on` 就抛断言；那一刻进程句柄只在这里有，调用方没拿到，所以回收
    必须发生在同一处，不能留给调用方。
    """
    process = subprocess.Popen(
        serve_argv(
            HARNESS_BINARY,
            tmp_path / "root",
            profile=profile,
            script=script,
            stdio=False,
        ),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    lines: list[str] = []
    try:
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            raw = process.stderr.readline()
            if not raw:
                break
            line = raw.decode("utf-8", "replace")
            lines.append(line.rstrip())
            if "listening on" in line:
                break
        assert any("listening on" in line for line in lines), "\n".join(lines)
    except BaseException:
        _stop(process)
        raise
    return process


class _NeverListens:
    """只说一句、随后 EOF 的 stderr：模拟"服务起来了但一直没报 listening on"。"""

    def __init__(self, pipe) -> None:
        self._pipe = pipe
        self._said = False

    def readline(self):
        if self._said:
            return b""
        self._said = True
        return b"declaring the scripted provider\n"

    def close(self) -> None:
        self._pipe.close()


def test_a_server_that_never_listens_is_reaped_instead_of_leaked(tmp_path, monkeypatch):
    """起得来但报不出 `listening on` 时，`_external_server` 必须自己把进程收掉。

    为什么用替身而不是真二进制：真 `pet-harness serve` 报不出 `listening on` 时只会立刻
    退出，留不下活进程，也就复现不出"断言失败 ⇒ 孤儿占住同名命名管道"的现场。这里只换掉
    被起的那条命令行和它的 stderr 流，进程本身是真的——`terminate()` / `wait()` 走真句柄，
    测的不是假生命周期。
    """
    profile = "profile:r2-never-listens"
    started: list[subprocess.Popen] = []
    real_popen = subprocess.Popen

    def silent_popen(_args, **kwargs):
        process = real_popen([sys.executable, "-c", "import time; time.sleep(120)"], **kwargs)
        started.append(process)
        process.stderr = _NeverListens(process.stderr)
        return process

    with isolated(tmp_path):
        script = write_script(tmp_path, [{"text": "answer", "finishReason": "stop"}])
        monkeypatch.setattr(subprocess, "Popen", silent_popen)
        with pytest.raises(AssertionError):
            _external_server(tmp_path, profile, script)

    assert len(started) == 1, "夹具没有真的起过子进程"
    try:
        assert started[0].poll() is not None, "断言失败后子进程还活着：孤儿会占住同名命名管道"
    finally:
        if started[0].poll() is None:  # 修前跑这份复现时，别把红跑变成新的孤儿来源
            started[0].kill()
            started[0].wait(timeout=10)


def test_an_existing_endpoint_is_attached_instead_of_spawning_a_second_service(tmp_path):
    profile = "profile:r2-attach"
    with isolated(tmp_path):
        script = write_script(tmp_path, [{"text": "answer", "finishReason": "stop"}])
        server = _external_server(tmp_path, profile, script)
        supervisor = _supervisor(tmp_path)
        try:
            attached = supervisor.acquire(
                profile, root=tmp_path / "root", transport="pipe")
            assert attached.mode == "attached", "端点已经在了，只许 attach，不许再起一个"
            assert attached.pid is None, "别人的进程不该被记成我们的"
            assert attached.client.hello.profile_id == profile
            identity = make_identity("session:attach", profile=profile)
            attached.client.attach(identity)
            attached.client.submit(Submission(identity, "submission:attach1", {"text": "hi"}))
            attached.client.wait_for_terminal(identity, timeout=45)
            supervisor.release(attached)
            assert server.poll() is None, "attach 的租约不许动别人的进程"
        finally:
            supervisor.close()
            _stop(server)


def test_pipe_transport_never_spawns_a_service_on_its_own(tmp_path):
    profile = "profile:r2-no-spawn"
    with isolated(tmp_path):
        supervisor = _supervisor(tmp_path)
        try:
            with pytest.raises(HarnessConnectError):
                supervisor.acquire(
                    profile, root=tmp_path / "root", transport="pipe", allow_spawn=False
                )
        finally:
            supervisor.close()


def test_stdio_leases_are_shared_per_profile_not_per_lease(tmp_path):
    """stdio 也是"一个 root 一个服务"：第二个占用复用同一条连接，绝不起第二个 serve。

    为什么不能各起一个（修复前的形状）：``pet-harness serve`` 按 store 根持有单写者
    lease，第二个进程只会被拒（实测 stderr ``lease held by instance:...``），于是第二个
    占用根本连不上——它必须复用，而不是被"独占"挡在门外。
    """
    profile = "profile:r2-stdio"
    with isolated(tmp_path):
        supervisor = _supervisor(tmp_path)
        script = write_script(tmp_path, [{"text": "answer", "finishReason": "stop"}])
        try:
            lease = supervisor.acquire(
                profile, root=tmp_path / "root", script=script, transport="stdio"
            )
            assert lease.mode == "stdio"
            assert lease.pid and lease.pid > 0
            shared = supervisor.acquire(
                profile, root=tmp_path / "root", script=script, transport="stdio"
            )
            assert shared.mode == "shared"
            assert shared.client is lease.client, "同一个 profile 只许有一条连接"
            assert shared.pid == lease.pid == lease.client.transport.pid
            assert supervisor.status()["profiles"][profile]["leases"] == 2
            transport = lease.client.transport

            supervisor.release(shared)
            assert lease.client.failure is None, "还有占有时不许把连接关掉"
            assert transport.returncode is None, "还有占有时子进程必须活着"

            supervisor.release(lease)
            wait_until(lambda: transport.returncode is not None, timeout=30)
        finally:
            supervisor.close()


def test_a_stdio_lease_is_replaced_after_the_connection_failed(tmp_path):
    """连接失效后同一个 profile 可以重新起服务：先收口旧的（子进程与 lease 一起）。

    修复前：失效能被看到，但旧的 `serve` 还占着 store 的 lease，重起的那个立刻被拒。
    """
    profile = "profile:r2-stdio-reconnect"
    with isolated(tmp_path):
        supervisor = _supervisor(tmp_path)
        script = write_script(tmp_path, [{"text": "answer", "finishReason": "stop"}])
        try:
            lease = supervisor.acquire(
                profile, root=tmp_path / "root", script=script, transport="stdio"
            )
            stale_transport = lease.client.transport
            stale_pid = lease.pid
            lease.client._fail(HarnessTransportClosed("simulated disconnect"))
            lease.close()

            fresh = supervisor.acquire(
                profile, root=tmp_path / "root", script=script, transport="stdio"
            )
            assert fresh.mode == "stdio"
            assert fresh.pid != stale_pid
            assert fresh.client.ping("after-reconnect").get("nonce") == "after-reconnect"
            wait_until(lambda: stale_transport.returncode is not None, timeout=30)
            supervisor.release(fresh)
        finally:
            supervisor.close()


def test_a_spawn_after_a_dead_connection_does_not_leak_the_lease_count(tmp_path):
    """失效连接被换掉之后，计数与收口都要能落地（旧租约不许从新连接上扣计数）。

    回归形状：旧连接的租约在被替换后释放时**必须**什么都不做（它属于已经作废的那条
    连接），而新连接的计数必须从 1 重新起——只做前者会让计数永久停在 >0，服务再也
    收口不了（进程与端口一直挂着）。
    """
    profile = "profile:r2-pipe-refresh"
    with isolated(tmp_path):
        supervisor = _supervisor(tmp_path)
        script = write_script(tmp_path, [{"text": "answer", "finishReason": "stop"}])
        try:
            lease = supervisor.acquire(
                profile, root=tmp_path / "root", script=script, transport="pipe"
            )
            assert lease.mode == "spawned"
            lease.client._fail(HarnessTransportClosed("simulated disconnect"))
            fresh = supervisor.acquire(
                profile, root=tmp_path / "root", script=script, transport="pipe"
            )
            assert fresh.client is not lease.client
            lease.close()
            assert supervisor.status()["profiles"][profile]["leases"] == 1, (
                "旧租约的释放不许改动新连接的计数"
            )
            supervisor.release(fresh)
            wait_until(lambda: not closes_port(profile, store_root=tmp_path / "root"), timeout=30)
            assert not closes_port(profile, store_root=tmp_path / "root"), "最后一个占用退出后服务必须收口（计数没有泄漏）"
        finally:
            supervisor.close()


def test_a_disconnect_replays_the_window_after_the_applied_sequence(tmp_path):
    """界面崩溃 → 服务重起（同一数据根）→ 只重放没看过的部分，且连续无洞。"""
    profile = "profile:r2-recovery"
    with isolated(tmp_path):
        supervisor = _supervisor(tmp_path)
        script = write_script(
            tmp_path,
            [
                {"toolCalls": [{"name": "test.sleep", "arguments": {"ms": 1200}}], "finishReason": "tool_use"},
                {"text": "the turn outlived the client", "finishReason": "stop"},
            ],
        )
        identity = make_identity("session:recovery", profile=profile)
        root = tmp_path / "root"
        try:
            lease = supervisor.acquire(
                profile, root=root, script=script, approval="allow", transport="pipe",
                # `test.sleep` (the probe this test sleeps in) is not in the production
                # tool set since B14/F15 — the caller has to ask for it.
                extra_args=["--test-tools"],
            )
            client = lease.client
            first_instance = client.hello.instance_id
            client.attach(identity)
            client.submit(Submission(identity, "submission:recover1", {"text": "do the work"}))
            projection = client.projection(identity)
            wait_until(lambda: projection.applied_sequence >= 1, timeout=30)
            wait_until(
                lambda: "tool_call" in [event.category for event in projection.events], timeout=30
            )
            last_applied = projection.applied_sequence
            assert last_applied >= 1

            # 崩溃：连接断掉。默认策略下 supervisor 会把服务一起收口，下次 acquire 重起。
            lease.close()

            recovered = supervisor.acquire(
                profile, root=root, script=script, approval="allow", transport="pipe",
                # `test.sleep` (the probe this test sleeps in) is not in the production
                # tool set since B14/F15 — the caller has to ask for it.
                extra_args=["--test-tools"],
            )
            assert recovered.mode in ("spawned", "attached")
            client2 = recovered.client
            attach = client2.attach(identity, cursor_sequence=last_applied)
            assert attach.high_watermark >= last_applied
            sequences = [event.sequence for event in attach.replay_events]
            if attach.high_watermark > last_applied:
                assert sequences == list(range(last_applied + 1, attach.high_watermark + 1)), (
                    "重放块必须把 (cursor, H] 补成连续段，不许静默短一段"
                )
            terminal = client2.wait_for_terminal(identity, timeout=60)
            assert terminal.terminal_state in ("completed", "failed", "cancelled", "interrupted")
            projection2 = client2.projection(identity)
            assert projection2.pending_gap is None, "恢复后不许留下 durable 洞"
            applied = [event.sequence for event in projection2.events]
            assert applied == sorted(set(applied)), "事件顺序单调且不重复"
            assert applied[-1] == projection2.applied_sequence
            # 记录分支事实：同实例是"接着看"，换实例是"服务被重起后继续"。
            assert isinstance(first_instance, str) and first_instance.startswith("instance:")
            supervisor.release(recovered)
        finally:
            supervisor.close()


def test_reconnecting_with_a_stale_instance_expectation_is_refused(tmp_path):
    profile = "profile:r2-instance"
    with isolated(tmp_path):
        script = write_script(tmp_path, [{"text": "answer", "finishReason": "stop"}])
        server = _external_server(tmp_path, profile, script)
        try:
            transport = NamedPipeTransport(profile, store_root=tmp_path / "root", connect_timeout=20.0)
            transport.start()
            try:
                wrong = HarnessClient(transport, profile_id=profile)
                with pytest.raises(HarnessRpcError) as raised:
                    wrong.start(
                        expect_instance={"instanceId": "instance:not-this-one", "instanceEpoch": 1}
                    )
                assert raised.value.code == -32051
                assert raised.value.name == "instance_mismatch"
            finally:
                transport.close()
        finally:
            server.terminate()
            server.wait(timeout=10)


def test_hard_killed_harness_backend_reports_exit_code_and_persisted_stderr_log(tmp_path):
    profile = "profile:r2-hard-kill-diagnostics"
    with isolated(tmp_path):
        script = write_script(tmp_path, [{"text": "answer", "finishReason": "stop"}])
        supervisor = _supervisor(tmp_path)
        lease = None
        try:
            lease = supervisor.acquire(
                profile, root=tmp_path / "root", transport="pipe",
                script=script, approval="allow",
            )
            assert lease.mode == "spawned"
            key = supervisor._instance_key(profile, tmp_path / "root")
            with supervisor._lock:
                process = supervisor._owned[key]
            process.proc.kill()
            with pytest.raises(HarnessTransportClosed) as excinfo:
                lease.client.next_event(timeout=15)
            message = str(excinfo.value)
            token = supervisor._instance_token(profile, tmp_path / "root")
            log_path = tmp_path / "state" / "diagnostics" / f"{token}.stderr.log"
            exit_path = tmp_path / "state" / "diagnostics" / f"{token}.exit.json"
            assert "returncode=" in message, message
            assert str(log_path) in message, message
            assert log_path.is_file()
            assert json.loads(exit_path.read_text(encoding="utf-8"))["returncode"] == process.proc.returncode

            lease.close()
            lease = None
            assert supervisor.read_state(profile) == {}
        finally:
            if lease is not None:
                lease.close()
            supervisor.close()
