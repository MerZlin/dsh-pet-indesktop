# -*- coding: utf-8 -*-
"""stdio 形态的 Harness 仲裁收尾（4.5 收尾缺陷：stdio 绕过 supervisor）。

四条不变量（本文件的断言就是它们的判据）：

1. **一个 root 只有一个 serve**：两个助手（面板 + headless、两个窗口）拿到的是同一份
   supervisor、同一条连接，进程只起一个——第二个 `pet-harness serve` 会被 store 的
   lease 拒掉（实测 stderr：``lease held by instance:...``）；
2. **重连先收口旧的**：连接失效后换新连接，旧子进程必须真的退出，否则新 serve 抢不到
   同一份 store 的 lease（于是"重连"必然失败）；
3. **握手失败不留孤儿**：`open_stdio` 抬错之前必须关 transport（关 stdin ⇒ 子进程退出）；
4. **失败原因可读**：stderr 上的真实原因必须进 `HarnessTransportClosed`，而不是那句
   什么都说明不了的 ``the harness closed the connection``。

隔离：数据根在 tmp 下，`APPDATA`/`TEMP` 等重定向到 tmp，`PYTHONDONTWRITEBYTECODE=1`，
子进程不拿任何 API key（脚本 provider，没有真实模型）。
"""
from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from pet.assistant import harness_projection as view_mod
from pet.assistant import harness_session as session_mod
from pet.harness_client import HarnessClient, HarnessTimeout, HarnessTransportClosed
from pet.harness_client import supervisor as supervisor_mod

from tests.test_harness_client_support import (
    child_env,
    closes_port,
    harness_binary,
    isolated,
    payloads,
    verification_exit_zero,
    wait_until,
    write_script,
)

HARNESS_BINARY = harness_binary()
pytestmark = pytest.mark.skipif(
    HARNESS_BINARY is None, reason="pet-harness is not built on this machine"
)
NEEDS_WINDOWS_PIPE = pytest.mark.skipif(
    os.name != "nt", reason="named pipe endpoints require Windows"
)


# ---------------------------------------------------------------- 公共件
class _Spawn:
    __slots__ = ("argv", "proc")

    def __init__(self, argv: list[str], proc: subprocess.Popen):
        self.argv = argv
        self.proc = proc


@pytest.fixture
def spawns(monkeypatch) -> list[_Spawn]:
    """记录**真实**的 `subprocess.Popen`（不替换进程行为，只留一份 argv 与句柄）。

    留句柄是为了证明"子进程真的退出了"（`poll()` 是 OS 事实，不是我们的记账），
    留 argv 是为了数这个 root/profile 上到底起了几个 `serve`。
    """
    recorded: list[_Spawn] = []
    real_popen = subprocess.Popen

    def recording_popen(*args, **kwargs):
        proc = real_popen(*args, **kwargs)
        argv = args[0] if args else kwargs.get("args")
        recorded.append(_Spawn([str(item) for item in (argv or ())], proc))
        return proc

    monkeypatch.setattr(subprocess, "Popen", recording_popen)
    return recorded


def _stdio_assistant(tmp_path, *, root=None, profile="profile:local", script=None,
                     approval="allow"):
    return session_mod.HarnessAssistant(
        None,
        engine=session_mod.ENGINE_STDIO,
        root=root if root is not None else tmp_path / "store" / "store",
        workspace=tmp_path / "workspace",
        script=str(script if script is not None else write_script(tmp_path, [])),
        approval=approval,
        profile_id=profile,
    )


def _pipe_assistant(tmp_path, *, root=None, profile=None, script=None, approval="allow"):
    return session_mod.HarnessAssistant(
        None,
        engine=session_mod.ENGINE_PIPE,
        root=root if root is not None else tmp_path / "store" / "store",
        workspace=tmp_path / "workspace",
        script=str(script if script is not None else write_script(tmp_path, [])),
        approval=approval,
        profile_id=profile or "profile:stdio-arbitration-pipe",
    )


def _serve_spawns(spawns, root: Path):
    wanted = str(root)
    return [spawn for spawn in spawns if "serve" in spawn.argv and wanted in spawn.argv]


def _write_script(tmp_path, target: Path, *, name: str = "script.json"):
    """两轮脚本、每轮都是"写同一个文件 + 一句话"（两轮可互换，并发下也不赌顺序）。"""
    call = {
        "toolCalls": [
            {
                "name": "fs.write",
                "arguments": {
                    "path": str(target).replace("\\", "/"),
                    "content": "shared truth",
                },
            }
        ],
        "finishReason": "tool_use",
    }
    answer = {"text": "wrote it", "finishReason": "stop"}
    return write_script(tmp_path, [call, answer, call, answer], name=name)


# ------------------------------------------------- 1. 一个 root 只有一个 serve
def test_two_assistants_on_one_root_share_a_single_serve(tmp_path, spawns):
    """两个助手（同一个 store 根）只许起一个 stdio serve，连接也是同一条。

    修复前：两个 assistant 各起一个 serve，第二个被 store 的 lease 拒掉，于是第二个
    助手根本打不开连接（`HarnessTransportClosed`）。
    """
    with isolated(tmp_path):
        root = tmp_path / "store" / "store"
        first = _stdio_assistant(tmp_path, root=root)
        second = _stdio_assistant(tmp_path, root=root)
        try:
            client_first = first.client()
            client_second = second.client()
            assert client_second is client_first, "同一个 root 的第二个助手必须复用同一条连接"
            assert client_second.hello.instance_id == client_first.hello.instance_id
            assert client_second.transport.pid == client_first.transport.pid
            serves = _serve_spawns(spawns, root)
            assert len(serves) == 1, "同一个 root 只许有一个 serve（起了 %d 个）" % len(serves)
            assert serves[0].proc.poll() is None, "共享期间服务必须活着"
        finally:
            first.close()
            second.close()
        assert serves[0].proc.poll() is not None, "最后一个占用退出后服务必须收口"


# ------------------------------------------------- 2. 重连先收口旧子进程
def test_a_reconnect_after_a_failure_reaps_the_old_child(tmp_path, spawns):
    """连接失效后换新连接：旧子进程必须真的退出，新连接才能拿到 store 的 lease。

    修复前：`client()` 直接丢掉旧的 lease/client（不关），旧 serve 还占着 store 的
    lease——新起的那个 serve 立刻被拒，重连永远失败。
    """
    with isolated(tmp_path):
        root = tmp_path / "store" / "store"
        assistant = _stdio_assistant(tmp_path, root=root)
        try:
            stale = assistant.client()
            stale_transport = stale.transport
            stale_pid = stale_transport.pid
            stale._fail(HarnessTransportClosed("simulated disconnect"))
            assert stale.failure is not None

            fresh = assistant.client()
            assert fresh is not stale, "失效的连接必须换一条新的"
            assert fresh.transport.pid != stale_pid
            wait_until(lambda: stale_transport.returncode is not None, timeout=30)
            assert stale_transport.returncode is not None, "旧子进程必须真的退出"
            assert fresh.ping("after-reconnect").get("nonce") == "after-reconnect"
            serves = _serve_spawns(spawns, root)
            assert len(serves) == 2, "一次失效 = 收口旧的 + 起一个新的（实际 %d）" % len(serves)
            assert serves[0].proc.poll() is not None, "第一个必须已收口"
            assert serves[1].proc.poll() is None, "第二个必须活着"
        finally:
            assistant.close()


# ------------------------------------------------- 3. 握手失败不留孤儿
def test_a_failed_handshake_never_leaves_the_child_running(tmp_path, monkeypatch):
    """`open_stdio` 握手失败时，transport 必须被关掉（关 stdin ⇒ 子进程退出）。

    替身是一个真的操作系统子进程：它读 stdin 到 EOF 才写标记并退出。所以「读到标记」
    只能来自我们的收尾（关掉 transport 的 stdin），而不是它自己跑完了。
    """
    from pet.harness_client import transport as transport_mod

    launcher, pid_file, marker = _silent_launcher(tmp_path)
    started: list = []
    real_start = transport_mod.StdioTransport.start

    def tracing_start(self):
        result = real_start(self)
        started.append(self)
        return result

    monkeypatch.setattr(transport_mod.StdioTransport, "start", tracing_start)
    with isolated(tmp_path):
        # 替身永不回话 ⇒ 握手是超时（不是 EOF）：这条路径同样必须收口进程。
        with pytest.raises(HarnessTimeout):
            HarnessClient.open_stdio(
                str(tmp_path / "store"),
                binary=str(launcher),
                profile_id="profile:local",
                request_timeout=1.0,
            )
        assert pid_file.exists(), "替身进程必须先真的跑起来（否则本用例什么也没测到）"
        wait_until(lambda: marker.exists(), timeout=30)
        assert marker.exists(), "握手失败之后必须关掉 transport（子进程收到 stdin EOF）"
        assert started, "替身没有经过 transport 就起来了？"
        assert started[0].returncode is not None, "子进程必须真的退出（不是留个孤儿）"


def _silent_launcher(tmp_path: Path) -> tuple[Path, Path, Path]:
    """一个永远不回话的 `pet-harness` 替身（真进程，读 stdin 到 EOF 才退出）。"""
    pid_file = tmp_path / "child.pid"
    marker = tmp_path / "closed.marker"
    script = tmp_path / "silent_child.py"
    script.write_text(
        "import os, pathlib, sys\n"
        f"pathlib.Path({str(pid_file)!r}).write_text(str(os.getpid()))\n"
        "sys.stdin.read()\n"
        f"pathlib.Path({str(marker)!r}).write_text('closed')\n",
        encoding="utf-8",
    )
    launcher = tmp_path / ("fake-harness.cmd" if os.name == "nt" else "fake-harness.sh")
    if os.name == "nt":
        launcher.write_text(
            f'@echo off\r\n"{sys.executable}" "{script}"\r\n', encoding="utf-8", newline=""
        )
    else:  # pragma: no cover - 平台分支
        launcher.write_text(
            f'#!/bin/sh\nexec "{sys.executable}" "{script}"\n', encoding="utf-8"
        )
        launcher.chmod(0o755)
    return launcher, pid_file, marker


# ------------------------------------------------- 4. 失败原因可读
def test_the_real_lease_reason_from_stderr_reaches_the_transport_error(tmp_path):
    """第二个 serve 被 store 的 lease 拒掉时，stderr 的真实原因必须进异常文本。

    修复前抛的是 ``the harness closed the connection``：用户（和我们）从中读不出
    "lease held by ..."，只能猜。这里断言的就是 Rust 侧写下的那半句事实。
    """
    with isolated(tmp_path):
        root = tmp_path / "root"
        script = str(write_script(tmp_path, []))
        first = HarnessClient.open_stdio(
            str(root), env=child_env(tmp_path), script=script, request_timeout=20.0
        )
        try:
            with pytest.raises(HarnessTransportClosed) as raised:
                HarnessClient.open_stdio(
                    str(root), env=child_env(tmp_path), script=script, request_timeout=20.0
                )
            assert "lease held by" in str(raised.value), (
                "stderr 上的 lease 原因没有进异常：%r" % str(raised.value)
            )
        finally:
            first.close()


# ------------------------------------------------- 5. supervisor 注册表生命周期
def test_stdio_supervisors_are_shared_per_state_dir_and_drained(tmp_path):
    """（stdio）supervisor 按 state_dir 共享，最后一个占用退出即收口、不残留。"""
    with isolated(tmp_path):
        before = supervisor_mod.shared_supervisor_count()
        first = _stdio_assistant(tmp_path)
        second = _stdio_assistant(tmp_path)
        other = _stdio_assistant(tmp_path, root=tmp_path / "other-store" / "store")
        try:
            assert first._ensure_supervisor() is second._ensure_supervisor(), (
                "同一个 store 根必须共用一份 supervisor（否则各起一个 serve）"
            )
            assert other._ensure_supervisor() is not first._ensure_supervisor(), (
                "不同的 state_dir 不该被并成一份"
            )
            assert supervisor_mod.shared_supervisor_count() - before == 2
        finally:
            first.close()
            second.close()
            other.close()
        assert supervisor_mod.shared_supervisor_count() == before, (
            "最后一个占用退出后不许残留"
        )


@NEEDS_WINDOWS_PIPE
def test_pipe_supervisors_are_per_assistant_and_leave_the_registry_alone(tmp_path):
    """（pipe）默认线路**不**进共享注册表：每个助手自己一份 supervisor。

    这正是"多面板各消费自己的连接"的前提：共享 supervisor 会把两条连接并成一条。
    """
    with isolated(tmp_path):
        before = supervisor_mod.shared_supervisor_count()
        first = _pipe_assistant(tmp_path)
        second = _pipe_assistant(tmp_path)
        try:
            assert first._ensure_supervisor() is not second._ensure_supervisor(), (
                "管道形态每个助手必须有自己的 supervisor（各自一条连接）")
            assert supervisor_mod.shared_supervisor_count() == before, (
                "管道形态不该占用 stdio 的共享注册表")
        finally:
            first.close()
            second.close()
        assert supervisor_mod.shared_supervisor_count() == before


def test_an_assistant_that_never_opened_a_connection_registers_nothing(tmp_path):
    """构造出来但没用过的助手不占注册表（生命周期跟着连接走，不跟着对象走）。"""
    before = supervisor_mod.shared_supervisor_count()
    assistant = _stdio_assistant(tmp_path)
    try:
        assert supervisor_mod.shared_supervisor_count() == before
    finally:
        assistant.close()
    assert supervisor_mod.shared_supervisor_count() == before


# ------------------------------------------------- 6. pipe 回归（默认线路拓扑不变）
@NEEDS_WINDOWS_PIPE
def test_the_default_pipe_lane_keeps_one_connection_per_assistant(tmp_path, spawns):
    """默认引擎（pipe）拓扑不变：两个助手各一条连接，服务仍只有一个。"""
    with isolated(tmp_path):
        profile = "profile:stdio-arbitration-pipe"
        root = tmp_path / "store" / "store"
        first = _pipe_assistant(tmp_path, root=root, profile=profile)
        second = _pipe_assistant(tmp_path, root=root, profile=profile)
        assert first.transport == "pipe", "默认线路必须还是命名管道"
        try:
            client_first = first.client()
            client_second = second.client()
            assert client_second is not client_first, (
                "管道形态每个助手各有自己的连接（修前拓扑）")
            assert client_first.hello.endpoint_mode == "windows-named-pipe"
            assert client_second.hello.instance_id == client_first.hello.instance_id, (
                "两条连接连的是同一个服务实例（不是起了第二个）")
            serves = _serve_spawns(spawns, root)
            assert len(serves) == 1, "同一个 profile 只许起一个服务"
        finally:
            first.close()
            second.close()
        wait_until(lambda: not closes_port(profile, store_root=root), timeout=30)
        assert not closes_port(profile, store_root=root), "最后一个占用退出后服务必须收口"


# ------------------------------------------------- 7. 共享连接上的并发：不许串队列
def _auto_allow(seen):
    """立刻放行的决策方（只需要证明"这条审批到了我这里"）。"""

    def _decide(request):
        seen.append(request)
        return "allow"

    return _decide


def _approval_decider(seen, ready, gate):
    """审批决策方：记下请求、把"到了"通知用例、等用例放行（事件同步，不赌 sleep）。"""

    def _decide(request):
        seen.append(request)
        ready.set()
        assert gate.wait(60), "用例自身超时：审批没有被放行"
        return "allow"

    return _decide


def test_two_stdio_assistants_never_consume_one_queue_at_once(tmp_path):
    """stdio 共享连接上的第二个回合：**提交之前**就被拒，事件与审批各自回家。

    判据分两段：
    * 第一段（并发）：A 的回合卡在审批里，B 提交必须**立刻**带着明确原因失败——不是
      卡住，也不是悄悄排队；B 的会话里一条事件都没有（那句话根本没发出去）；
    * 第二段（串行）：A 到终态之后 B 再提交，B 拿到自己的终态与自己的审批，两轮的
      审批请求 id 互不相见、终态互不覆盖。
    """
    with isolated(tmp_path):
        root = tmp_path / "store" / "store"
        target = tmp_path / "workspace" / "shared.txt"
        target.parent.mkdir(parents=True, exist_ok=True)
        script = _write_script(tmp_path, target)
        first = _stdio_assistant(tmp_path, root=root, script=script, approval="ask")
        second = _stdio_assistant(tmp_path, root=root, script=script, approval="ask")
        seen_a: list = []
        seen_b: list = []
        ready_a = threading.Event()
        gate_a = threading.Event()

        try:
            client = first.client()
            assert second.client() is client, "同一个 root 的第二个助手复用同一条连接"
            turn_a = first.submit_turn(
                "write the shared note",
                session_id="session:queue-a",
                turn_id="turn-queue-a",
                nonce="queue-a",
                verification=verification_exit_zero(target.parent),
                approval_decider=_approval_decider(seen_a, ready_a, gate_a),
            )
            turn_a.submit()
            turn_a.start()
            assert ready_a.wait(60), "A 的审批没有到达（前置条件没成立）"

            identity_b = second.identity("session:queue-b")
            assert client.consumer_busy is True
            started = time.monotonic()
            with pytest.raises(session_mod.HarnessUnavailable) as refused:
                second.submit_turn(
                    "write the other note",
                    session_id="session:queue-b",
                    turn_id="turn-queue-b",
                    nonce="queue-b",
                    verification=verification_exit_zero(target.parent),
                    approval_decider=lambda request: "allow",
                )
            elapsed = time.monotonic() - started
            assert elapsed < 5.0, "被拒必须是立刻的（不许在 GUI 线程上等另一个回合）"
            message = str(refused.value)
            assert "已经有一个回合在跑" in message, message
            assert "没有排队" in message, message
            assert not client.projection(identity_b).events, (
                "被拒的提交不许在会话里留下任何事件（那句话没有发出去）"
            )

            gate_a.set()
            wait_until(lambda: turn_a.view().is_terminal, timeout=90)
            assert turn_a.view().terminal_state == view_mod.TERMINAL_COMPLETED
            assert [request.request_id for request in seen_a], "A 的审批必须到达 A 的决策方"
            assert seen_b == [], "A 的审批不许交给 B 的决策方"
            assert client.consumer_busy is False, "终态之后队列占用必须还回去"

            turn_b = second.submit_turn(
                "write the other note",
                session_id="session:queue-b",
                turn_id="turn-queue-b",
                nonce="queue-b-2",
                verification=verification_exit_zero(target.parent),
                approval_decider=_auto_allow(seen_b),
            )
            turn_b.submit()
            view_b = turn_b.wait(timeout=90)
            assert view_b.terminal_state == view_mod.TERMINAL_COMPLETED
            assert len(seen_b) == 1, "B 的审批只该来一次"
            assert seen_a[0].request_id != seen_b[0].request_id, (
                "两条审批必须是两个不同的请求（没有共用/串台）"
            )
            decisions_a = payloads(client.projection(turn_a.identity), "permission_decision")
            decisions_b = payloads(client.projection(turn_b.identity), "permission_decision")
            assert [entry.get("decision") for entry in decisions_a] == ["allow"]
            assert [entry.get("decision") for entry in decisions_b] == ["allow"]
            assert turn_a.view().terminal_state == view_mod.TERMINAL_COMPLETED, (
                "B 结算之后 A 的终态不许被覆盖"
            )
        finally:
            gate_a.set()
            first.close()
            second.close()


# ------------------------------------------------- 8. pipe 并发（默认线路的连接拓扑）
@NEEDS_WINDOWS_PIPE
def test_two_pipe_assistants_run_turns_and_approvals_in_parallel(tmp_path):
    """pipe（默认线路）两个助手各一条连接：并发提交互不排队，审批各回各的回合。

    这是"不要为了共享 stdio 改动管道拓扑"的守卫：管道上一条连接一个消费者，第二个
    助手**不需要**等第一个回合结束（stdio 才需要）。
    """
    with isolated(tmp_path):
        target = tmp_path / "workspace" / "shared.txt"
        target.parent.mkdir(parents=True, exist_ok=True)
        script = _write_script(tmp_path, target, name="script-pipe-turns.json")
        # 两个服务、两份脚本状态：本用例要证明的是"两条连接能同时各跑一个回合、
        # 各答自己的审批"，不是"两份模型回答共用一个脚本游标"（那会抢回答）。
        first = _pipe_assistant(
            tmp_path, root=tmp_path / "store-a" / "store",
            profile="profile:stdio-arbitration-pipe-turns-a",
            script=script, approval="ask",
        )
        second = _pipe_assistant(
            tmp_path, root=tmp_path / "store-b" / "store",
            profile="profile:stdio-arbitration-pipe-turns-b",
            script=script, approval="ask",
        )
        seen_a: list = []
        seen_b: list = []
        ready_a = threading.Event()
        ready_b = threading.Event()
        gate_a = threading.Event()
        gate_b = threading.Event()

        try:
            client_a = first.client()
            client_b = second.client()
            assert client_a is not client_b, "管道形态每个助手必须有自己的连接"
            turn_a = first.submit_turn(
                "write the shared note",
                session_id="session:pipe-a",
                turn_id="turn-pipe-a",
                nonce="pipe-a",
                verification=verification_exit_zero(target.parent),
                approval_decider=_approval_decider(seen_a, ready_a, gate_a),
            )
            turn_a.submit()
            turn_a.start()
            assert ready_a.wait(60), "A 的审批没有到达"

            # A 卡在审批里的时候 B 照常提交：管道上不许被拒、也不许等。
            turn_b = second.submit_turn(
                "write the shared note",
                session_id="session:pipe-b",
                turn_id="turn-pipe-b",
                nonce="pipe-b",
                verification=verification_exit_zero(target.parent),
                approval_decider=_approval_decider(seen_b, ready_b, gate_b),
            )
            turn_b.submit()
            turn_b.start()
            assert ready_b.wait(60), "B 的审批必须独立到达（不排队等 A）"

            gate_a.set()
            gate_b.set()
            wait_until(
                lambda: turn_a.view().is_terminal and turn_b.view().is_terminal, timeout=120
            )
            assert turn_a.view().terminal_state == view_mod.TERMINAL_COMPLETED
            assert turn_b.view().terminal_state == view_mod.TERMINAL_COMPLETED
            assert len(seen_a) == 1 and len(seen_b) == 1
            assert seen_a[0].request_id != seen_b[0].request_id
            assert [
                entry.get("decision")
                for entry in payloads(client_a.projection(turn_a.identity), "permission_decision")
            ] == ["allow"]
            assert [
                entry.get("decision")
                for entry in payloads(client_b.projection(turn_b.identity), "permission_decision")
            ] == ["allow"]
        finally:
            gate_a.set()
            gate_b.set()
            first.close()
            second.close()


# ------------------------------------------------- 9. 事件/审批按会话分流（结构性）
class _QueueClient:
    """最小客户端替身：只提供 `_pump` 需要的几件事（队列、投影、占用闸）。

    用来钉"审批按会话分流"这条**结构性**判据：即使将来有人放开并发消费，别的会话的
    审批也不许落到本回合的决策方手里。
    """

    def __init__(self, identity, items):
        from pet.harness_client.projection import SessionProjection

        self._projection = SessionProjection(identity)
        self._items = list(items)
        self.claimed: list = []
        self.answered: list = []

    def projection(self, identity):
        return self._projection

    def claim_consumer(self, owner) -> bool:
        self.claimed.append(owner)
        return True

    def release_consumer(self, owner) -> None:
        if owner in self.claimed:
            self.claimed.remove(owner)

    def next_event(self, timeout=None):
        from pet.harness_client import HarnessTimeout

        if self._items:
            return self._items.pop(0)
        if timeout:
            time.sleep(min(float(timeout), 0.02))
        raise HarnessTimeout("no event arrived in time")

    def repair_gaps(self, identity) -> int:
        return 0

    def respond_approval(self, request, decision, **kwargs):
        self.answered.append((request.request_id, decision))
        return None


def _approval_for(identity, request_id: str):
    from pet.harness_client.projection import ApprovalRequest, EventIdentity

    return ApprovalRequest(
        identity=EventIdentity(
            profile_id=identity.profile_id,
            backend_id=identity.backend_id,
            session_id=identity.session_id,
            branch_id=identity.branch_id,
            instance_id="instance:test",
            instance_epoch=1,
        ),
        request_id=request_id,
        approval_revision=1,
        expires_at="",
        target_digest="sha256:" + "0" * 64,
        summary="写一个文件",
    )


def _run_turn_against(fake_client, identity, *, timeout=0.6):
    """在替身上跑一小段消费，返回决策方收到的请求（超时是预期结束方式）。"""
    seen: list = []
    turn = session_mod.HarnessTurn(
        fake_client,
        identity,
        approval_decider=lambda request: seen.append(request) or "allow",
        terminal_timeout=timeout,
        poll_interval=0.01,
    )
    with pytest.raises(session_mod.HarnessTimeout):
        turn.wait(timeout=timeout)
    return seen


def test_a_foreign_session_approval_is_never_answered_by_this_turn():
    """别的会话的审批：本回合**不看也不答**（它记在自己的投影里，由那一轮处理）。"""
    from pet.harness_client import SessionIdentity

    own = SessionIdentity(
        profile_id="profile:local", backend_id="backend:local-harness",
        session_id="session:approval-own", branch_id="branch:main",
    )
    foreign = SessionIdentity(
        profile_id="profile:local", backend_id="backend:local-harness",
        session_id="session:approval-foreign", branch_id="branch:main",
    )
    client = _QueueClient(own, [_approval_for(foreign, "approval:foreign")])
    assert _run_turn_against(client, own) == [], "别的会话的审批不许交给本回合的决策方"
    assert client.answered == [], "也不许替别的会话真的答出去"


def test_the_turn_still_answers_its_own_approval():
    """对照：同一条判据不许把**自己**的审批也筛掉（否则等于永远不答）。"""
    from pet.harness_client import SessionIdentity

    own = SessionIdentity(
        profile_id="profile:local", backend_id="backend:local-harness",
        session_id="session:approval-own", branch_id="branch:main",
    )
    client = _QueueClient(own, [_approval_for(own, "approval:own")])
    seen = _run_turn_against(client, own)
    assert [request.request_id for request in seen] == ["approval:own"]
    assert client.answered == [("approval:own", "allow")], "自己的审批必须真的答出去"


def test_a_submitted_but_unconsumed_turn_releases_the_connection_when_closed(tmp_path):
    """共享连接的占用**从提交那一刻**起就生效，但 `close()` 一定还回去。

    这是"从 submit 到 close 都要正确释放"的守卫：放弃这一轮（不消费）之后，另一个
    助手必须马上能提交——残留占用会把整条连接永久占死。
    """
    with isolated(tmp_path):
        root = tmp_path / "store" / "store"
        target = tmp_path / "workspace" / "release.txt"
        target.parent.mkdir(parents=True, exist_ok=True)
        script = _write_script(tmp_path, target, name="script-release.json")
        first = _stdio_assistant(tmp_path, root=root, script=script, approval="allow")
        second = _stdio_assistant(tmp_path, root=root, script=script, approval="allow")
        try:
            client = first.client()
            assert second.client() is client
            turn_a = first.submit_turn(
                "write the shared note",
                session_id="session:release-a",
                turn_id="turn-release-a",
                nonce="release-a",
                verification=verification_exit_zero(target.parent),
            )
            assert client.consumer_busy is True, "提交即占用（不是等消费才占）"
            with pytest.raises(session_mod.HarnessUnavailable):
                second.submit_turn(
                    "write the other note",
                    session_id="session:release-b",
                    turn_id="turn-release-b",
                    nonce="release-b",
                    verification=verification_exit_zero(target.parent),
                )
            turn_a.close()
            assert client.consumer_busy is False, "放弃的这一轮必须把占用还回去"

            turn_b = second.submit_turn(
                "write the other note",
                session_id="session:release-b",
                turn_id="turn-release-b",
                nonce="release-b-2",
                verification=verification_exit_zero(target.parent),
            )
            turn_b.submit()
            assert turn_b.wait(timeout=90).terminal_state == view_mod.TERMINAL_COMPLETED
        finally:
            first.close()
            second.close()
