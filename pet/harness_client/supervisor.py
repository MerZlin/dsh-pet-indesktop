# -*- coding: utf-8 -*-
"""每 profile 单服务的启动与 attach 仲裁（Qt-free）。

仲裁的内容不是"谁能连"，而是**谁负责起进程、谁负责维持那条连接**：

1. 同一 profile 的启动动作被一把跨进程文件锁串行化，两个窗口同时自启不会各起一个
   服务；
2. 先试连端点：连上了就是 **attached**，本次调用只是个客户端，进程归别人；
3. 连不上才 **spawned**：起 `pet-harness serve`，等端点可连；起不来就带着 stderr
   失败退出，不留下半死的子进程；
4. 同一 supervisor 内同一 profile 的第二个占用复用**同一条连接**（mode=`shared`，引用计数）。
   命名管道的 `first_pipe_instance` 只限制重复启动服务端；`transport.rs::run_named_pipe`
   继续创建同名管道实例，允许独立 supervisor 各自连接。stdio 则按 store 根复用共享租约，
   因为同一个根上的第二个 `serve` 拿不到单写者 lease；
5. 引用计数归零且进程归我们所有时终止它；`close()` 做最后的清理。

**只有 stdio 走进程内共享**：stdio 一个 store 根只许有一个 `serve`（第二个被 store 的
lease 拒掉），所以 stdio 的使用方按 state_dir 取同一份 supervisor
（:func:`shared_supervisor`，引用计数；最后一个占用释放时关掉并从注册表摘掉）。
**pipe（默认线路）不共享 supervisor**：每个助手自己一份、各自 attach 一条连接——
一个面板的事件队列不会被另一个面板消费。别用共享 supervisor 去"优化"管道：那会把
两条独立连接并成一条，是没人要的拓扑变化。

状态文件只是进程仲裁与诊断用的旁注（pid / 端点 / 根目录），**不是**会话库：
权威会话、事件与收据都在 Harness 的 store 里，这里绝不写第二份。
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import threading
import time
from collections import deque
from dataclasses import dataclass, replace, field
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from .. import platform_facts
from .argv import serve_argv
from .client import DEFAULT_REQUEST_TIMEOUT_S, HarnessClient
from .errors import HarnessBinaryMissing, HarnessConnectError, HarnessInstanceMismatch
from .instance_facts import UNSPECIFIED, ConnectionExpectation, read_declared_flag
from .locate import locate_pet_harness
from .transport import (
    NamedPipeTransport,
    canonical_store_root,
    format_backend_exit_summary,
    pipe_name_for,
    redact_stderr_text,
)

try:  # pragma: no cover - 平台分支
    import msvcrt
except ImportError:  # pragma: no cover
    msvcrt = None  # type: ignore[assignment]
try:  # pragma: no cover - 平台分支
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None  # type: ignore[assignment]

STATE_VERSION = 1


def _profile_token(profile_id: str) -> str:
    return hashlib.sha256(profile_id.encode("utf-8")).hexdigest()[:16]


def _root_token(store_root) -> str:
    return hashlib.sha256(canonical_store_root(store_root).encode("utf-8")).hexdigest()[:16]


class _ProfileLock:
    """跨进程互斥：同一个 profile 的"起服务"只能有一个执行者。"""

    def __init__(self, path: Path):
        self.path = Path(path)
        self._handle: Any = None

    def __enter__(self) -> "_ProfileLock":
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._handle = open(self.path, "a+b")
        deadline = time.monotonic() + 30.0
        while True:
            try:
                if msvcrt is not None:
                    self._handle.seek(0)
                    msvcrt.locking(self._handle.fileno(), msvcrt.LK_NBLCK, 1)
                elif fcntl is not None:
                    fcntl.flock(self._handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                return self
            except OSError:
                if time.monotonic() >= deadline:
                    self._handle.close()
                    self._handle = None
                    raise HarnessConnectError(
                        f"another launcher holds the profile lock {self.path}"
                    ) from None
                time.sleep(0.02)

    def __exit__(self, *exc_info: Any) -> None:
        handle, self._handle = self._handle, None
        if handle is None:
            return
        try:
            if msvcrt is not None:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            elif fcntl is not None:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        finally:
            handle.close()


@dataclass
class Lease:
    """一次占用。`close()` 之后连接失效，进程是否终止由 supervisor 决定。"""

    client: HarnessClient
    mode: str
    profile_id: str
    pipe_name: str | None = None
    root: Path | None = None
    pid: int | None = None
    #: 这条连接**自报**的实例事实（`hello` 那一份）与它被允许使用的期望。
    #: `root`/`pid` 是调用方**以为的**，这两个是服务端**报的**——两者不一致正是
    #: H0-W75-G5-LEGACY-14 的形态，所以诊断面读后两个。
    facts: Any = None
    expectation: Any = None
    _on_close: Callable[[], None] | None = field(default=None, repr=False)
    _closed: bool = field(default=False, repr=False)

    @property
    def owned_process(self) -> bool:
        return self.mode in ("spawned", "stdio")

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        callback, self._on_close = self._on_close, None
        if callback is not None:
            callback()
        else:
            self.client.close()


_STDERR_LOG_MAX_BYTES = 64 * 1024
_STDERR_LOG_TRIM_BYTES = 32 * 1024
_EXIT_DIAGNOSTICS_GRACE_S = 0.3
_STDERR_DRAIN_GRACE_S = 0.2


class _OwnedProcess:
    """Owned backend child; keeps a redacted, bounded stderr tail on disk as well as in RAM.

    The stderr tail and exit record live in ``state_dir/diagnostics/`` (never next to
    supervisor's ``<token>.json`` state files, which arbitration globs). Normal stop
    marks ``stopRequested`` and never surfaces as a disconnect reason.
    """

    def __init__(
        self,
        argv: Sequence[str],
        *,
        env: Mapping[str, str] | None = None,
        diagnostics_dir: str | Path | None = None,
        instance_token: str | None = None,
    ):
        self.argv = list(argv)
        self.stderr: deque[str] = deque(maxlen=200)
        self._lock = threading.Lock()
        self._stop_requested = False
        self._exit_written = False
        self._log_file = None
        self._log_path: Path | None = None
        self._exit_path: Path | None = None
        self.proc = subprocess.Popen(
            self.argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            env=dict(env) if env is not None else None,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if platform_facts.is_windows() else 0,
        )
        if diagnostics_dir is not None and instance_token:
            self._setup_diagnostics_files(Path(diagnostics_dir), instance_token)
        self._thread = threading.Thread(
            target=self._drain, name="pet-harness-serve-stderr", daemon=True
        )
        self._thread.start()

    def _setup_diagnostics_files(self, directory: Path, instance_token: str) -> None:
        self._log_path = directory / f"{instance_token}.stderr.log"
        self._exit_path = directory / f"{instance_token}.exit.json"
        try:
            directory.mkdir(parents=True, exist_ok=True)
            self._log_file = open(self._log_path, "w+b")
            self._exit_path.unlink(missing_ok=True)
        except OSError:
            self._log_file = None

    def _append_stderr_log(self, line: str) -> None:
        handle = self._log_file
        if handle is None:
            return
        try:
            handle.write((line + "\n").encode("utf-8", "replace"))
            handle.flush()
            size = handle.tell()
            if size > _STDERR_LOG_MAX_BYTES:
                handle.seek(max(0, size - _STDERR_LOG_TRIM_BYTES))
                tail = handle.read()
                handle.seek(0)
                handle.truncate()
                handle.write(tail)
                handle.flush()
        except OSError:
            try:
                handle.close()
            except OSError:
                pass
            self._log_file = None

    def _write_exit_record(self) -> None:
        rc = self.proc.poll()
        if rc is None or self._exit_path is None:
            return
        with self._lock:
            if self._exit_written:
                return
            payload = {
                "pid": self.proc.pid,
                "returncode": int(rc),
                "exitedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "stopRequested": self._stop_requested,
                "stderrLog": str(self._log_path) if self._log_path is not None else None,
                "stderrTail": "\n".join(list(self.stderr)[-20:]),
            }
            temp = self._exit_path.with_name(f"{self._exit_path.name}.{self.proc.pid}.tmp")
            try:
                temp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
                os.replace(temp, self._exit_path)
                self._exit_written = True
            except OSError:
                pass

    def _drain(self) -> None:
        stream = self.proc.stderr
        if stream is None:
            return
        try:
            for raw in iter(stream.readline, b""):
                line = redact_stderr_text(raw.decode("utf-8", "replace").rstrip())
                with self._lock:
                    self.stderr.append(line)
                    self._append_stderr_log(line)
        finally:
            self._write_exit_record()

    @property
    def pid(self) -> int:
        return self.proc.pid

    def alive(self) -> bool:
        return self.proc.poll() is None

    def diagnostics(self) -> str:
        with self._lock:
            return "\n".join(self.stderr)

    def close_reason(self) -> str:
        with self._lock:
            if self._stop_requested:
                return ""
        if threading.current_thread() is not self._thread:
            # Pipe EOF can precede both process exit-code publication and the last
            # drained stderr bytes. Bounded grace on the disconnect path only.
            try:
                self.proc.wait(timeout=_EXIT_DIAGNOSTICS_GRACE_S)
            except subprocess.TimeoutExpired:
                pass
            self._thread.join(timeout=_STDERR_DRAIN_GRACE_S)
        self._write_exit_record()
        with self._lock:
            if self._stop_requested:
                return ""
            tail = "\n".join(self.stderr)
        return format_backend_exit_summary(
            returncode=self.proc.poll(),
            pid=self.proc.pid,
            stderr_tail=tail,
            stderr_log=self._log_path,
        )

    def stop(self, timeout: float = 5.0) -> None:
        with self._lock:
            self._stop_requested = True
        try:
            if self.proc.poll() is None:
                self.proc.terminate()
                try:
                    self.proc.wait(timeout=timeout)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
                    self.proc.wait(timeout=timeout)
            try:
                if self.proc.stderr is not None:
                    self.proc.stderr.close()
            except Exception:  # noqa: BLE001
                pass
            self._thread.join(timeout=2)
        finally:
            self._write_exit_record()
            with self._lock:
                handle, self._log_file = self._log_file, None
            if handle is not None:
                try:
                    handle.close()
                except OSError:
                    pass


class HarnessSupervisor:
    """按 profile 仲裁"attach 还是起服务"，并把清理做完。"""

    def __init__(
        self,
        state_dir: str | Path,
        *,
        binary: str | Path | None = None,
        connect_timeout: float = 15.0,
        attach_probe_timeout: float = 0.4,
        request_timeout: float = DEFAULT_REQUEST_TIMEOUT_S,
        client_kwargs: Mapping[str, Any] | None = None,
        keep_alive: bool = False,
    ):
        self.state_dir = Path(state_dir)
        self.binary = Path(binary) if binary is not None else None
        self.connect_timeout = float(connect_timeout)
        self.attach_probe_timeout = float(attach_probe_timeout)
        self.request_timeout = float(request_timeout)
        self.client_kwargs = dict(client_kwargs or {})
        self.keep_alive = bool(keep_alive)
        self._lock = threading.RLock()
        #: stdio 起服务那一段的串行闸：同一个 profile 不许并发出两个 `serve`（第二个
        #: 会被 store 的 lease 拒掉）。只在 stdio 分支用，管道分支有自己的文件锁。
        self._stdio_lock = threading.Lock()
        #: 进程内簿记键是 `(profile_id, 规范化的 store 根)`：同一个 profile 在不同
        #: root 上是两个独立实例（端点名与租约都不能混）。
        self._leases: dict[tuple[str, str], int] = {}
        self._clients: dict[tuple[str, str], HarnessClient] = {}
        self._owned: dict[tuple[str, str], _OwnedProcess] = {}
        self._closed = False

    @staticmethod
    def _instance_key(profile_id: str, root) -> tuple[str, str]:
        if root is None:
            return (profile_id, "")
        return (profile_id, canonical_store_root(root))

    @property
    def closed(self) -> bool:
        return self._closed

    # ------------------------------------------------------------ 路径/状态
    def _instance_token(self, profile_id: str, root) -> str:
        profile_token = _profile_token(profile_id)
        if root is None:
            return profile_token
        return f"{profile_token}-{_root_token(root)}"

    def lock_path(self, profile_id: str, root: str | Path | None = None) -> Path:
        return self.state_dir / f"{self._instance_token(profile_id, root)}.lock"

    def state_path(self, profile_id: str, root: str | Path | None = None) -> Path:
        return self.state_dir / f"{self._instance_token(profile_id, root)}.json"

    def binary_path(self) -> Path:
        if self.binary is None:
            self.binary = locate_pet_harness()
        return self.binary

    @staticmethod
    def _read_state_file(path: Path) -> dict:
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def read_state(self, profile_id: str, root: str | Path | None = None) -> dict:
        """读状态旁注；文件路径按 `(profile_id, canonical_store_root)` 隔离。

        `root` 给了只读该实例；不给时保留旧调用者的兼容形状：恰好一条状态返回
        该条 dict，多条返回 ``{"profileId": ..., "instances": [...]}``，没有返回
        ``{}``（不为多实例伪造“唯一”的那个）。
        """
        if root is not None:
            return self._read_state_file(self.state_path(profile_id, root))
        profile_token = _profile_token(profile_id)
        paths = sorted(self.state_dir.glob(f"{profile_token}-*.json"))
        if not paths:
            legacy = self.state_path(profile_id)
            if legacy.is_file():
                paths = [legacy]
        states = []
        for path in paths:
            state = self._read_state_file(path)
            if state:
                states.append(state)
        if not states:
            return {}
        if len(states) == 1:
            return states[0]
        return {"profileId": profile_id, "instances": states}

    def _state_pid(self, key: tuple[str, str]) -> int | None:
        state = self._read_state_file(self.state_path(key[0], key[1] or None))
        pid = state.get("pid")
        if isinstance(pid, bool) or not isinstance(pid, int):
            return None
        return pid

    def _unlink_state(self, key: tuple[str, str]) -> None:
        try:
            self.state_path(key[0], key[1] or None).unlink()
        except OSError:
            pass

    def status(self) -> dict:
        with self._lock:
            profiles: dict[str, dict] = {}
            keys = sorted(set(self._leases) | set(self._clients) | set(self._owned))
            for key in keys:
                profile = key[0]
                entry = profiles.setdefault(profile, {
                    "leases": 0, "sharedClient": False, "ownedPid": None,
                    "instances": [],
                })
                process = self._owned.get(key)
                instance = {
                    "root": key[1] or None,
                    "leases": self._leases.get(key, 0),
                    "sharedClient": key in self._clients,
                    "ownedPid": process.pid if process is not None else None,
                }
                entry["instances"].append(instance)
                entry["leases"] += instance["leases"]
                if instance["sharedClient"]:
                    entry["sharedClient"] = True
            for entry in profiles.values():
                pids = [item["ownedPid"] for item in entry["instances"]
                        if item["ownedPid"] is not None]
                entry["ownedPid"] = (
                    pids[0] if len(entry["instances"]) == 1 and len(pids) == 1 else None
                )
            return {"stateDir": str(self.state_dir), "profiles": profiles}

    def _write_state(self, profile_id: str, payload: Mapping[str, Any], *,
                     root: str | Path | None = None) -> None:
        self.state_dir.mkdir(parents=True, exist_ok=True)
        state = dict(payload)
        state.setdefault("version", STATE_VERSION)
        state.setdefault("profileId", profile_id)
        if root is not None:
            state.setdefault("storeRoot", canonical_store_root(root))
        path = self.state_path(profile_id, root)
        temp = path.with_suffix(".tmp")
        temp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(temp, path)

    # ---------------------------------------------------------------- 占用
    def acquire(
        self,
        profile_id: str,
        *,
        root: str | Path | None = None,
        script: str | Path | None = None,
        approval: str = "ask",
        workspace: str | Path | None = None,
        transport: str = "auto",
        client_kind: str = "pet-desktop",
        env: Mapping[str, str] | None = None,
        allow_spawn: bool = True,
        extra_args: Sequence[str] = (),
        backend_id: str | None = None,
    ) -> Lease:
        if self._closed:
            raise HarnessConnectError("supervisor is closed")
        if transport not in ("auto", "pipe", "stdio"):
            raise ValueError("transport must be auto, pipe or stdio")
        if transport == "auto":
            # 管道是 Windows 的生产形态；本切片其它平台只有 stdio。
            transport = "pipe" if platform_facts.is_windows() else "stdio"
        # 期望 = 这一次**本来就要交给子进程**的那份启动声明（唯一来源，不另记一份）。
        # 连上之后拿它对着 `hello` 自报的事实逐项核（见 `instance_facts`）。
        expect = self.expectation_for(
            profile_id, root=root, workspace=workspace, extra_args=extra_args,
            backend_id=backend_id,
        )
        if "--schedule-control-only" in extra_args:
            expect = replace(expect, connection_id=UNSPECIFIED)
        if transport == "stdio":
            # stdio 也走同一套仲裁：先看有没有可复用的共享连接，没有再起**一个**服务。
            # 两个助手（面板 / headless / 两个窗口）因此共用一条连接与一个子进程；
            # 各自 open_stdio 会让第二个 serve 撞上 store 的 lease（实测被拒）。
            # 串行闸在 `_lease_stdio` 里（那里会在锁内复查一次），这里不能再拿同一把
            # 非重入锁。
            shared = self._shared_lease(profile_id, expect, root=root)
            if shared is not None:
                return shared
            return self._lease_stdio(
                profile_id,
                root=root,
                script=script,
                approval=approval,
                workspace=workspace,
                client_kind=client_kind,
                env=env,
                extra_args=extra_args,
                expect=expect,
            )
        shared = self._shared_lease(profile_id, expect, root=root)
        if shared is not None:
            return shared
        lease = self._lease_named_pipe(
            profile_id,
            root=root,
            script=script,
            approval=approval,
            workspace=workspace,
            client_kind=client_kind,
            env=env,
            expect=expect,
        )
        if lease is not None:
            return lease
        if not allow_spawn:
            raise HarnessConnectError(
                f"no harness endpoint for profile {profile_id} and spawning is disabled"
            )
        return self._spawn_and_attach(
            profile_id,
            root=root,
            script=script,
            approval=approval,
            workspace=workspace,
            client_kind=client_kind,
            env=env,
            extra_args=extra_args,
            expect=expect,
        )

    def acquire_existing_control(self, profile_id, *, root, workspace, backend_id, extra_args):
        expect = self.expectation_for(profile_id, root=root, workspace=workspace,
                                      backend_id=backend_id, extra_args=extra_args)
        return self._shared_lease(profile_id, replace(expect, connection_id=UNSPECIFIED),
                                  root=root)

    def attach_control(self, profile_id, *, root, workspace, backend_id, extra_args, approval):
        expect = self.expectation_for(profile_id, root=root, workspace=workspace,
                                      backend_id=backend_id, extra_args=extra_args)
        expect = replace(expect, connection_id=UNSPECIFIED)
        return self._lease_named_pipe(profile_id, root=root, script=None, workspace=workspace,
                                      approval=approval, client_kind="pet-schedule-control", env=None, expect=expect)

    def expectation_for(
        self,
        profile_id: str,
        *,
        root: str | Path | None,
        workspace: str | Path | None,
        extra_args: Sequence[str] = (),
        backend_id: str | None = None,
    ) -> ConnectionExpectation:
        """这条连接**必须**属于哪个实例（`hello` 之后按它核对）。

        每一项都取自这一次真正要交出去的启动声明：`root` → `--root`、
        `workspace` → `--workspace`、`extra_args` 里的 `--workspace-id` /
        `--connection-id`。没有 root（纯 attach 调用方）时 `storeRoot` 不表态，
        但 `workspaceRoot`/`connectionId` 照样核——少一项是"这一项没有期望"，
        不是"这一项随便"。
        """
        declared_connection = read_declared_flag(extra_args, "--connection-id")
        return ConnectionExpectation(
            profile_id=profile_id,
            store_root=str(root) if root is not None else None,
            workspace_root=str(workspace) if workspace is not None else None,
            workspace_id=read_declared_flag(extra_args, "--workspace-id"),
            backend_id=backend_id,
            connection_id=declared_connection,
        )

    def _shared_lease(
        self, profile_id: str, expect: ConnectionExpectation | None = None,
        *, root: str | Path | None = None,
    ) -> Lease | None:
        """同进程内已有的连接：**同一个 root 且同一个 connection** 才复用。

        复用键是 (profile, store 根)：同 profile 不同 root 在管道上是两个不同端点，
        不能把别人的连接借过来。调用方没给 root（纯 attach/旧用法）时沿用"同
        profile"的旧口径；该 profile 在进程内已有多条不同 root 的连接时不猜，交给
        调用方走 attach/spawn。连接自报的事实与本次期望不符时**不复用**。
        """
        if root is None and expect is not None and expect.store_root is not None:
            root = expect.store_root
        with self._lock:
            if root is not None:
                keys = [self._instance_key(profile_id, root)]
            else:
                keys = [key for key in self._clients if key[0] == profile_id]
                if len(keys) > 1:
                    if expect is None:
                        return None
                    keys = [key for key in keys
                            if self._client_matches(self._clients[key], expect)]
                    if len(keys) != 1:
                        return None
            for key in keys:
                client = self._clients.get(key)
                if client is None or not client.connection_usable:
                    continue
                if expect is not None and not self._client_matches(client, expect):
                    continue
                self._leases[key] = self._leases.get(key, 0) + 1
                process = self._owned.get(key)
                pipe_name = process and pipe_name_for(profile_id, key[1] or None)
                pid = process.pid if process is not None else self._state_pid(key)
                if not pid:
                    # stdio 没有状态文件旁注：进程就是我们养的那个子进程。
                    pid = getattr(getattr(client, "transport", None), "pid", None)
                facts = getattr(client.hello, "instance_facts", None) if client.hello else None
                return Lease(
                    client=client,
                    mode="shared",
                    profile_id=profile_id,
                    pipe_name=pipe_name,
                    pid=pid,
                    facts=facts,
                    expectation=getattr(client, "expect", None),
                    _on_close=lambda key=key, client=client: self._release(
                        key, client, close_client=False
                    ),
                )
            return None

    @staticmethod
    def _mismatch_error(
        client: HarnessClient, expect: ConnectionExpectation
    ) -> HarnessInstanceMismatch:
        """把"这条活着的连接不是我要的"变成一条可读拒绝（事实取自它自己的 `hello`）。"""
        facts = getattr(getattr(client, "hello", None), "instance_facts", None)
        mismatches = expect.mismatches(facts) if facts is not None else ()
        detail = "; ".join(item.text() for item in mismatches) or "no verifiable facts"
        where = facts.occupancy_text() if facts is not None else "（未知占用者）"
        return HarnessInstanceMismatch(
            "the live connection for this profile belongs to another instance: "
            f"{detail} — refusing to reuse it; it is held by {where}",
            expectation=expect,
            facts=facts,
            mismatches=mismatches,
        )

    @staticmethod
    def _client_matches(client: HarnessClient, expect: ConnectionExpectation) -> bool:
        facts = getattr(getattr(client, "hello", None), "instance_facts", None)
        if facts is None:
            # 没有事实 = 不能证明它是同一个实例 = 不复用。
            return False
        return not expect.mismatches(facts)

    def _new_client(
        self,
        transport: Any,
        *,
        client_kind: str,
        profile_id: str,
        expect: ConnectionExpectation | None = None,
    ) -> HarnessClient:
        return HarnessClient(
            transport,
            profile_id=profile_id,
            client_kind=client_kind,
            request_timeout=self.request_timeout,
            expect=expect,
            **self.client_kwargs,
        )

    def _register(self, profile_id: str, client: HarnessClient, *, announce=True,
                  root: str | Path | None = None) -> None:
        if root is None:
            root = getattr(getattr(client, "expect", None), "store_root", None)
        key = self._instance_key(profile_id, root)
        with self._lock:
            replaced = self._clients.get(key)
            self._clients[key] = client
            if replaced is not None and not replaced.connection_usable:
                # 换掉的是**已经失效**的连接：它名下的租约一起作废，计数从 1 重新起。
                # 不做这一步，那些旧租约的释放会被身份核对挡回去（它们不许从新的这条
                # 连接上扣计数），计数就永久停在 >0 —— 新连接永远等不到"最后一个占用
                # 退出"，服务也不再收口。
                self._leases[key] = 1
            else:
                self._leases[key] = self._leases.get(key, 0) + 1
        if announce:
            from ..scheduler.runtime import harness_connected

            harness_connected(client)

    def _lease_named_pipe(
        self,
        profile_id: str,
        *,
        root: str | Path | None,
        script: str | Path | None,
        approval: str,
        workspace: str | Path | None,
        client_kind: str,
        env: Mapping[str, str] | None,
        expect: ConnectionExpectation | None = None,
    ) -> Lease | None:
        if root is None and expect is not None:
            root = expect.store_root
        key = self._instance_key(profile_id, root)
        token = self._instance_token(profile_id, root)
        pipe = NamedPipeTransport(
            profile_id, store_root=root, connect_timeout=self.attach_probe_timeout
        )
        setattr(pipe, "_close_reason_provider", lambda: self._pipe_close_reason(key, token))
        try:
            pipe.start()
        except HarnessConnectError:
            return None
        client = self._new_client(
            pipe, client_kind=client_kind, profile_id=profile_id, expect=expect
        )
        try:
            client.start()
        except BaseException:
            # `HarnessInstanceMismatch` 也从这里出去：管道被**另一个实例**占着，
            # 此刻我们手上只有一条已经断开的传输，没有任何一个字节被写进它的 store。
            pipe.close()
            raise
        self._register(profile_id, client, announce=client_kind != "pet-schedule-control",
                       root=root)
        facts = getattr(client.hello, "instance_facts", None)
        return Lease(
            client=client,
            mode="attached",
            profile_id=profile_id,
            pipe_name=pipe.pipe_name,
            root=Path(root) if root is not None else None,
            # `pid` 的含义不变：**我们这边**认领的进程（状态文件旁注）。另一个人的
            # 进程不因为我们 attach 上就变成"我们的"。谁真的在服务由 `facts` 说
            # （`hello` 自报的 `serverPid`）——状态文件可能是上一个占用者写的，事故
            # 里正是"状态文件说 A、管道上是 B"。
            pid=self._state_pid(key),
            facts=facts,
            expectation=expect,
            _on_close=lambda key=key, client=client: self._release(
                key, client, close_client=True
            ),
        )

    def _spawn_and_attach(
        self,
        profile_id: str,
        *,
        root: str | Path | None,
        script: str | Path | None,
        approval: str,
        workspace: str | Path | None,
        client_kind: str,
        env: Mapping[str, str] | None,
        extra_args: Sequence[str] = (),
        expect: ConnectionExpectation | None = None,
    ) -> Lease:
        if root is None:
            raise HarnessConnectError(
                "a data root is required to start a harness for this profile"
            )
        root_path = Path(root)
        key = self._instance_key(profile_id, root_path)
        token = self._instance_token(profile_id, root_path)
        binary = self.binary_path()
        # 装配只有一处（`.argv.serve_argv`）：与 stdio 形态同一份实现，差别只有"没有
        # `--stdio`"和"profile 必选"。`extra_args`（provider / 模型能力 / 工作区身份 /
        # 档位）由调用方原样给出、原样追加在末尾；凭据只在环境变量里，从不进 argv。
        argv = serve_argv(
            binary,
            root_path,
            profile=profile_id,
            workspace=workspace,
            script=script,
            approval=approval,
            extra=extra_args,
            stdio=False,
        )
        with self._lock:
            existing = self._owned.get(key)
        if existing is not None and existing.alive():
            # 进程活着但端点已经连不上（R1 端点的单实例循环在这一步会停摆）。
            # 诚实的处置不是干等，而是从同一个数据根重起：store 是权威，重起只重放。
            self._stop_process(key, existing)
        with _ProfileLock(self.lock_path(profile_id, root_path)):
            # 拿到锁之后再看一眼：可能别的执行者刚刚起好。
            attached = self._lease_named_pipe(
                profile_id,
                root=root_path,
                script=script,
                approval=approval,
                workspace=workspace,
                client_kind=client_kind,
                env=env,
                expect=expect,
            )
            if attached is not None:
                return attached
            try:
                process = _OwnedProcess(
                    argv, env=env,
                    diagnostics_dir=self.state_dir / "diagnostics",
                    instance_token=token,
                )
            except OSError as error:
                raise HarnessConnectError(f"cannot start {binary}: {error}") from error
            with self._lock:
                self._owned[key] = process
            self._write_state(
                profile_id,
                {
                    "pid": process.pid,
                    "pipeName": pipe_name_for(profile_id, root_path),
                    "root": str(root_path),
                    "argv": argv,
                    "startedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                },
                root=root_path,
            )
            deadline = time.monotonic() + self.connect_timeout
            last_error: Exception | None = None
            while time.monotonic() < deadline:
                if not process.alive():
                    break
                pipe = NamedPipeTransport(
                    profile_id, store_root=root_path, connect_timeout=0.25,
                    wait_for_server=True,
                )
                setattr(pipe, "_close_reason_provider", lambda: self._pipe_close_reason(key, token))
                try:
                    pipe.start()
                except HarnessConnectError as error:
                    last_error = error
                    time.sleep(0.05)
                    continue
                client = self._new_client(
                    pipe, client_kind=client_kind, profile_id=profile_id, expect=expect
                )
                try:
                    client.start()
                except BaseException as error:
                    pipe.close()
                    detail = process.diagnostics().strip()
                    process.stop()
                    with self._lock:
                        self._owned.pop(key, None)
                    self._unlink_state(key)
                    if detail:
                        raise HarnessConnectError(
                            f"the harness refused the connection during hello: {detail}"
                        ) from error
                    raise
                self._register(profile_id, client, root=root_path)
                facts = getattr(client.hello, "instance_facts", None)
                return Lease(
                    client=client,
                    mode="spawned",
                    profile_id=profile_id,
                    pipe_name=pipe.pipe_name,
                    root=root_path,
                    pid=process.pid,
                    facts=facts,
                    expectation=expect,
                    _on_close=lambda key=key, client=client: self._release(
                        key, client, close_client=True
                    ),
                )
            process.stop()
            with self._lock:
                self._owned.pop(key, None)
            self._unlink_state(key)
            detail = process.diagnostics().strip()
            raise HarnessConnectError(
                "the harness did not open its endpoint"
                + (f": {detail}" if detail else "")
                + (f" (last connect error: {last_error})" if last_error else "")
            )

    def _lease_stdio(
        self,
        profile_id: str,
        *,
        root: str | Path | None,
        script: str | Path | None,
        approval: str,
        workspace: str | Path | None,
        client_kind: str,
        env: Mapping[str, str] | None,
        extra_args: Sequence[str] = (),
        expect: ConnectionExpectation | None = None,
    ) -> Lease:
        """起**一个** `pet-harness serve --stdio` 并交出租约（同一个 profile 只有一个）。

        为什么不是"每次都新起一个"：`serve` 按 store 根持有单写者 lease，第二个进程
        只会被拒（stderr: ``lease held by instance:...``），所以这里先在串行闸里再看
        一眼有没有可复用的连接；上一个连接已经失效或封口时**先把它收口**
        （关 transport ⇒ 子进程退出、store 的 lease 放开），否则新起的那个立刻被它拒掉。
        """
        if root is None:
            raise HarnessConnectError("a data root is required for a stdio harness")
        key = self._instance_key(profile_id, root)
        with self._stdio_lock:
            shared = self._shared_lease(profile_id, expect, root=root)
            if shared is not None:
                return shared
            with self._lock:
                existing = self._clients.get(key)
                live = existing is not None and existing.connection_usable
                if live:
                    stale = None
                else:
                    stale = self._clients.pop(key, None)
                    self._leases.pop(key, None)
            if live:
                # 活着、但**不是**这次要用的那一条（root/workspace/connection 对不上）。
                # 两条路都堵死：复用它是把这一轮写进别人的 store；再起一个会被同一
                # 个 store 根的 lease 拒掉。所以带着事实拒绝，让用户处置占用者。
                raise self._mismatch_error(existing, expect)
            if stale is not None:
                # 失效的旧连接：先收口再重开。它的旧租约随引用计数一起作废
                # （`_release` 按 client 身份核对，不会再从新的那条上偷计数）。
                stale.close()
            client = HarnessClient.open_stdio(
                str(root),
                binary=str(self.binary_path()),
                script=str(script) if script is not None else None,
                approval=approval,
                profile_id=profile_id,
                workspace=str(workspace) if workspace is not None else None,
                env=dict(env) if env is not None else None,
                extra_args=tuple(extra_args),
                client_kind=client_kind,
                request_timeout=self.request_timeout,
                expect=expect,
                **self.client_kwargs,
            )
            self._register(profile_id, client,
                           announce="--schedule-control-only" not in extra_args, root=root)
            facts = getattr(client.hello, "instance_facts", None)
            return Lease(
                client=client,
                mode="stdio",
                profile_id=profile_id,
                root=Path(root),
                pid=client.transport.pid,
                facts=facts,
                expectation=expect,
                _on_close=lambda key=key, client=client: self._release(
                    key, client, close_client=True
                ),
            )

    def _pipe_close_reason(self, key: tuple[str, str], token: str) -> str:
        with self._lock:
            process = self._owned.get(key)
        if process is not None:
            detail = process.close_reason()
            if detail:
                return detail
        return self._persisted_close_reason(token)

    def _persisted_close_reason(self, token: str) -> str:
        diag_dir = self.state_dir / "diagnostics"
        exit_path = diag_dir / f"{token}.exit.json"
        log_path = diag_dir / f"{token}.stderr.log"
        try:
            record = json.loads(exit_path.read_text(encoding="utf-8"))
            if not isinstance(record, dict):
                record = {}
        except (OSError, ValueError):
            record = {}
        if record.get("stopRequested") is True:
            return ""
        tail = ""
        try:
            with open(log_path, "rb") as handle:
                size = handle.seek(0, os.SEEK_END)
                handle.seek(max(0, size - _STDERR_LOG_TRIM_BYTES))
                lines = handle.read().decode("utf-8", "replace").splitlines()
                tail = "\n".join(lines[-20:])
        except OSError:
            tail = ""
        rc = record.get("returncode")
        pid = record.get("pid")
        if rc is None and not tail:
            return ""
        return format_backend_exit_summary(
            returncode=rc if isinstance(rc, int) and not isinstance(rc, bool) else None,
            pid=pid if isinstance(pid, int) and not isinstance(pid, bool) else None,
            stderr_tail=redact_stderr_text(tail),
            stderr_log=log_path if log_path.is_file() else None,
        )

    # ---------------------------------------------------------------- 释放
    def _release(self, key: tuple[str, str], client: HarnessClient, *,
                 close_client: bool) -> None:
        """引用计数归零就收口：关连接；进程归我们所有时一并终止。

        `client` 是**这条租约自己的**连接：连接被换掉之后（失效重连）旧租约的释放
        不许再从新连接上扣一次计数——计数按 (profile, root) 存，只有身份对得上才算数。
        """
        with self._lock:
            current = self._clients.get(key)
            if current is not client:
                return
            dead = not client.connection_usable
            count = max(0, self._leases.get(key, 1) - 1)
            if count and not (close_client and dead):
                self._leases[key] = count
                return
            self._leases.pop(key, None)
            self._clients.pop(key, None)
            process = self._owned.get(key)
        client.close()
        if process is not None and not self.keep_alive:
            self._stop_process(key, process)

    def release(self, lease: Lease) -> None:
        """释放一次占用；最后一个占用退出时按 `keep_alive` 决定是否停服务。"""
        lease.close()

    def _stop_process(self, key: tuple[str, str], process: _OwnedProcess) -> None:
        process.stop()
        with self._lock:
            if self._owned.get(key) is process:
                self._owned.pop(key, None)
        self._unlink_state(key)

    def _stop_key(self, key: tuple[str, str]) -> bool:
        with self._lock:
            process = self._owned.pop(key, None)
            client = self._clients.pop(key, None)
            self._leases.pop(key, None)
        if client is not None:
            client.close()
        if process is None:
            return False
        process.stop()
        self._unlink_state(key)
        return True

    def stop_profile(self, profile_id: str, *, root: str | Path | None = None) -> bool:
        """停掉一个实例；`root` 给出只停那个 root；不给时仅在只有一个实例时停它。

        多个 root 同时存在时不猜（抛 ValueError 并列出全部 root），调用方要按
        `root=` 逐个停或读 :meth:`status` 的 `instances` 清单。
        """
        with self._lock:
            if root is not None:
                keys = [self._instance_key(profile_id, root)]
            else:
                keys = sorted(
                    key for key in set(self._owned) | set(self._clients) | set(self._leases)
                    if key[0] == profile_id
                )
        if root is None and len(keys) > 1:
            roots = ", ".join(key[1] or "(unknown)" for key in keys)
            raise ValueError(
                f"profile {profile_id!r} has multiple store roots; pass root= to stop one: "
                f"{roots}"
            )
        stopped = False
        for key in keys:
            stopped = self._stop_key(key) or stopped
        return stopped

    def close(self) -> None:
        with self._lock:
            self._closed = True
            keys = list(set(self._owned) | set(self._clients) | set(self._leases))
        for key in keys:
            self._stop_key(key)

    def __enter__(self) -> "HarnessSupervisor":
        return self

    def __exit__(self, *exc_info: Any) -> None:
        self.close()


# ------------------------------------------------------------ 进程内共享注册表
@dataclass
class _SharedEntry:
    supervisor: HarnessSupervisor
    holders: int = 0


_SHARED: dict[str, _SharedEntry] = {}
_SHARED_LOCK = threading.Lock()


def _state_key(state_dir: str | Path) -> str:
    """注册表键：state_dir 的**真实路径**（同一个目录写两种路径形态仍算一份）。"""
    try:
        return str(Path(state_dir).expanduser().resolve())
    except OSError:  # pragma: no cover - 路径解析失败也不许炸：退化成字面值
        return str(Path(state_dir))


def shared_supervisor(state_dir: str | Path, **kwargs: Any) -> HarnessSupervisor:
    """取这个 state_dir 上**进程内唯一**的 supervisor，并登记一次占用（引用计数）。

    为什么必须共享：supervisor 的"复用同一条连接"记在它自己的 `_clients` 里。面板与
    headless（或两个窗口）各拿一份 supervisor，就各自"没看到共享连接"，于是同一个根
    上各起一个 serve——第二个会被 store 的 lease 拒掉。

    每次调用都要配一次 :func:`release_shared_supervisor`；最后一个占用释放时
    supervisor 被关掉并从注册表摘除，注册表不随对象创建无限增长。

    ``kwargs`` 只在**创建**那一刻生效：同一个 state_dir 后来者拿到的是既有那份，
    换句话说"共享的对手方必须接受先到者的配置"（产品里只有助手这一条使用者，
    它连 binary/keep_alive 都不传）。
    """
    key = _state_key(state_dir)
    with _SHARED_LOCK:
        entry = _SHARED.get(key)
        if entry is None or entry.supervisor.closed:
            entry = _SharedEntry(HarnessSupervisor(key, **kwargs))
            _SHARED[key] = entry
        entry.holders += 1
        return entry.supervisor


def release_shared_supervisor(supervisor: HarnessSupervisor | None) -> None:
    """撤销一次 :func:`shared_supervisor` 的占用；归零时关掉并摘除。"""
    if supervisor is None:
        return
    key = _state_key(supervisor.state_dir)
    with _SHARED_LOCK:
        entry = _SHARED.get(key)
        if entry is None or entry.supervisor is not supervisor:
            return
        entry.holders -= 1
        if entry.holders > 0:
            return
        del _SHARED[key]
    # 最后一个占用退出：关连接、停本进程起的服务（在锁外做，close 会等子进程）。
    supervisor.close()


def shared_supervisor_count() -> int:
    """注册表里的条目数（诊断/测试：证明没有泄漏的 supervisor）。"""
    with _SHARED_LOCK:
        return len(_SHARED)


#: 本进程**自有**的 supervisor（pipe 拓扑：每个助手一份，不进共享注册表）。
#:
#: 为什么要单独登记：`HarnessSupervisor.close()` 会停它 own 的那些 `serve`，但只要
#: owner（`HarnessAssistant`）被丢弃而不 `close()`，就没有任何东西记得这份 supervisor —
#: 子进程会活到解释器退出之后。真机泄漏（一条 pytest 用例漏了一个 `pet-harness.exe`，
#: `--root` 是那条用例的临时目录）就是这么来的：面板构造期起了服务，测试随后把 lane
#: 换成假对象，真正的 owner 被扔掉。
#:
#: 登记表在 `close()` 时摘除，所以产品里不会无限增长；只有"被丢弃"的那一份会留到
#: 测试隔离钩子（`reset_shared_supervisors_for_tests`）来收。**只停本进程 own 的**：
#: 共享（stdio）那一份仍走引用计数，停它会把别的会话正在用的服务一起停掉。
_OWNED: "list[HarnessSupervisor]" = []
_OWNED_LOCK = threading.Lock()


def track_owned_supervisor(supervisor: "HarnessSupervisor") -> None:
    """登记一份自有 supervisor（同一份重复登记是幂等的）。"""
    with _OWNED_LOCK:
        if all(entry is not supervisor for entry in _OWNED):
            _OWNED.append(supervisor)


def untrack_owned_supervisor(supervisor: "HarnessSupervisor") -> None:
    """摘除登记（`close()` 之后调；重复调不抛）。"""
    with _OWNED_LOCK:
        for index, entry in enumerate(_OWNED):
            if entry is supervisor:
                del _OWNED[index]
                return


def owned_supervisor_count() -> int:
    """登记表里还有几份自有 supervisor（诊断/测试：证明没有漏登记的）。"""
    with _OWNED_LOCK:
        return len(_OWNED)


def reset_shared_supervisors_for_tests() -> None:
    """测试隔离：关掉并清空注册表（模块级状态，不许跨用例串味）。"""
    with _SHARED_LOCK:
        entries = list(_SHARED.values())
        _SHARED.clear()
    for entry in entries:
        try:
            entry.supervisor.close()
        except Exception:  # noqa: BLE001 - 收口路径不许把测试拆了
            pass
    # 自有（pipe）那一份没人共享：被丢弃的 owner 只剩这里能收。停的也只是它 own 的
    # profile，不碰别的会话正在用的连接。
    with _OWNED_LOCK:
        owned = list(_OWNED)
        _OWNED.clear()
    for supervisor in owned:
        try:
            supervisor.close()
        except Exception:  # noqa: BLE001
            pass


__all__ = [
    "HarnessBinaryMissing",
    "HarnessSupervisor",
    "Lease",
    "owned_supervisor_count",
    "release_shared_supervisor",
    "reset_shared_supervisors_for_tests",
    "shared_supervisor",
    "shared_supervisor_count",
    "track_owned_supervisor",
    "untrack_owned_supervisor",
]
