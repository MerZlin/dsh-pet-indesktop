# -*- coding: utf-8 -*-
"""阶段三（协调器 + 恢复）用例的公共夹具。**不是 test_ 模块**，pytest 不收集它。

三个替身把「时序确定性」和「真实执行」分开：

- :class:`FakePort` —— 上游请求来源的三段实现（`evaluate` / `build` / `verify`）。它按
  §2.3.5 真的用 `policy.dedupe_fingerprint` 算候选指纹（**用假想替身根**算，不建目录），
  所以 U9 的「去重发生在建请求之前」是被真正验证的，而不是绕过。
- :class:`FakeAudit` —— 可注入失败的审计（按事件类型失败，或整体不可写）。
- :func:`make_phase_record` —— 直接落盘一条阶段记录：恢复用例全部用「构造记录 + 新进程
  恢复」的方式验，不靠真的 kill 自己（那既不可复现也不快）。

执行仍然走**真实进程**（`sys.executable -c ...`）：注入只发生在 `job._api()` 的内核调用
层与 `observe` 的 seam 上。
"""

from __future__ import annotations

import contextlib
import json
import os
import sys
import threading

from pet.agent_exec import audit, confirm, coordinator, env, policy
from pet.agent_exec.policy import CapabilityTier, TierReason
from pet.agent_exec.request import ExecutionRequest
from pet.agent_exec.schema import OutputBudget, RequestRejected

PYTHON = sys.executable
QUICK = "pass"
SLOW = "import time; time.sleep(30)"

DEFAULT_TIMEOUT_S = 30


class FakePort:
    """`RequestPort` 的测试实现：payload 用一个小字典描述配方与参数。"""

    def __init__(
        self,
        *,
        config_dir: str,
        workspace_root: str,
        timeout_s: int = DEFAULT_TIMEOUT_S,
        cwd_role: str = "workspace_root",
        tier: CapabilityTier = CapabilityTier.USER_EXEC,
    ) -> None:
        self.config_dir = str(config_dir)
        self.workspace_root = str(workspace_root)
        self.timeout_s = int(timeout_s)
        self.cwd_role = cwd_role
        self.tier = tier
        self.evaluated: list = []
        self.built: list = []
        self.verified: list = []
        #: 注入：下一次 `verify()` 返回这个码（None = 通过）。
        self.verify_code: str | None = None
        #: 注入：`verify()` 先等这个事件（构造「已批准未启动」的可控卡点）。
        self.verify_gate = None
        #: 注入：`evaluate()` 抛这个拒绝码。
        self.reject_code: str | None = None

    # ---- 三段 ------------------------------------------------------------

    def evaluate(self, submission) -> "coordinator.Candidate":
        self.evaluated.append(submission)
        if self.reject_code is not None:
            raise RequestRejected(self.reject_code, "注入拒绝")
        payload = dict(submission.payload or {})
        argv = tuple(payload.get("argv") or (PYTHON, "-c", QUICK))
        budget = OutputBudget()
        # 候选指纹：用**假想**替身根算（不建目录），env 只放角色可替换的项。
        hypothetical = env.sandbox_layout(self.config_dir, "candidate")
        env_map = _env_map(hypothetical)
        env_map.update(payload.get("env_extra") or {})
        fingerprint = policy.dedupe_fingerprint(
            recipe_id=payload.get("recipe_id", "py_run_file"),
            recipe_version=int(payload.get("recipe_version", 1)),
            effective_tier=self.tier,
            final_argv=argv,
            cwd_role=self.cwd_role,
            workspace_real_root=self.workspace_root,
            timeout_s=int(payload.get("timeout_s", self.timeout_s)),
            output_budget=budget.as_tuple(),
            env_map=env_map,
            sandbox_root=hypothetical.root,
            content_digests=payload.get("content_digests") or (),
            dir_identity=payload.get("dir_identity"),
        )
        return coordinator.Candidate(fingerprint=fingerprint, payload=dict(payload, argv=argv, env_map=env_map))

    def build(self, candidate, request_id: str) -> ExecutionRequest:
        payload = dict(candidate.payload or {})
        layout = env.sandbox_layout(self.config_dir, request_id)
        env.create_sandbox(layout)
        # 真实环境映射用**本次替身**的真实路径（每请求都不同）；指纹在 evaluate 里
        # 已按角色占位算好，因此两者的差异不会漏进指纹（这正是 U9 要证明的东西）。
        env_map = _env_map(layout)
        env_map.update(payload.get("env_extra") or {})
        cwd = layout.cwd if self.cwd_role == "sandbox_cwd" else self.workspace_root
        request = ExecutionRequest(
            request_id=request_id,
            session_id="s1",
            turn_uid="t1",
            character="pet",
            recipe_id=payload.get("recipe_id", "py_run_file"),
            recipe_version=int(payload.get("recipe_version", 1)),
            policy_version=payload.get("policy_version", "p1"),
            effective_tier=self.tier,
            tier_reasons=tuple(payload.get("tier_reasons") or (TierReason("git_repo", "Git 会读取仓库配置"),)),
            params=tuple((name, value) for name, value in (payload.get("params") or {}).items()),
            final_argv=tuple(payload["argv"]),
            cwd=cwd,
            cwd_role=self.cwd_role,
            exe_identity=(("path", PYTHON), ("sha256", "0" * 64)),
            workspace_fingerprint="wf-fixed",
            workspace_gen=int(payload.get("workspace_gen", 0)),
            env_map=env_map,
            env_fingerprint=policy.env_fingerprint(env_map),
            env_semantic_fingerprint=policy.env_semantic_fingerprint(env_map, layout.root),
            content_digests=tuple(payload.get("content_digests") or ()),
            dir_identity=payload.get("dir_identity"),
            timeout_s=int(payload.get("timeout_s", self.timeout_s)),
            fingerprint=candidate.fingerprint,
            output_budget=OutputBudget(),
        )
        self.built.append(request)
        return request

    def verify(self, request) -> str | None:
        self.verified.append(request.request_id)
        gate = self.verify_gate
        if gate is not None:
            gate.wait(30)
        return self.verify_code


def _env_map(layout) -> dict:
    """替身根之下的环境项（角色可替换）＋两个有语义的项（`PATH` / `SystemRoot`）。"""
    return {
        "HOME": layout.home,
        "USERPROFILE": layout.home,
        "APPDATA": layout.appdata,
        "LOCALAPPDATA": layout.localappdata,
        "TEMP": layout.temp,
        "TMP": layout.temp,
        "XDG_CONFIG_HOME": layout.xdg_config,
        "XDG_CACHE_HOME": layout.xdg_cache,
        "XDG_DATA_HOME": layout.xdg_data,
        "GIT_CONFIG_GLOBAL": layout.gitconfig_global,
        "PATH": r"C:\Windows\System32",
        "SystemRoot": r"C:\Windows",
    }


class FakeAudit(audit.ExecutionAudit):
    """可注入失败的审计：`fail_events` 里的事件名抛 `AuditWriteError`；`fail_all` 全抛。

    它继承真审计、默认完全透传，所以「注入失败」与「正常写盘」用的是同一条代码路径
    （失败注入不允许绕开 schema 校验，否则用例证明不了 fail-closed）。
    """

    def __init__(self, config_dir: str, *, fail_events=(), fail_all: bool = False) -> None:
        super().__init__(config_dir)
        self.fail_events = set(fail_events)
        self.fail_all = bool(fail_all)
        self.written: list[dict] = []
        self.refused: list[str] = []

    def append(self, event) -> None:
        name = str(event.get("event"))
        if self.fail_all or name in self.fail_events:
            self.refused.append(name)
            raise audit.AuditWriteError(f"注入写失败：{name}")
        super().append(event)
        self.written.append({"event": name, "status": event.get("status"), "code": event.get("code")})


def read_events(config_dir: str) -> list[dict]:
    """按行读审计（用例断言行数/顺序用）。"""
    path = os.path.join(str(config_dir), audit.AUDIT_FILENAME)
    try:
        with open(path, encoding="utf-8") as handle:
            lines = handle.read().splitlines()
    except FileNotFoundError:
        return []
    return [json.loads(line) for line in lines if line.strip()]


def events_of(config_dir: str, name: str) -> list[dict]:
    return [event for event in read_events(config_dir) if event.get("event") == name]


def terminal_rows_for(config_dir: str, request_id: str) -> list[dict]:
    """真实终态 + 恢复期的终态行（`exec_end` / `exec_denied`），按 request_id 过滤。"""
    rows = []
    for event in read_events(config_dir):
        if event.get("event") not in ("exec_end", "exec_denied"):
            continue
        if event.get("request_id") != request_id:
            continue
        rows.append(event)
    return rows


def make_phase_record(
    config_dir: str,
    *,
    request_id: str = "r-inflight",
    phase: str = "approved",
    pid: int | None = None,
    creation_time: int | None = None,
    image_path: str | None = None,
    stop_reason: str | None = None,
    terminal=None,
    with_sandbox: bool = False,
) -> audit.PhaseRecord:
    """直接落盘一条阶段记录（恢复用例的输入）；`with_sandbox` 顺便建出替身目录。"""
    record = audit.PhaseRecord(
        request_id=request_id,
        phase=phase,
        ts="2026-10-23T10:00:00+0800",
        attempt_id="attempt-1",
        session_id="s1",
        character="pet",
        request_digest="digest-1",
        turn_uid="t1",
        recipe_id="py_run_file",
        pid=pid,
        process_creation_time=creation_time,
        image_path=image_path,
        stop_reason=stop_reason,
        terminal=terminal,
    )
    store = audit.PhaseStore(config_dir)
    store.write(record)
    if with_sandbox:
        env.create_sandbox(env.sandbox_layout(config_dir, request_id))
    return record


def make_credential(
    *,
    status: str = "cleanup_failed",
    code: str = "job_not_empty",
    phase: str = "cleaning",
    audit_written: bool = True,
    exit_code: int | None = 0,
    original_stop_reason: str | None = "timeout",
    original_exit_code: int | None = 1,
) -> audit.TerminalCredential:
    return audit.TerminalCredential(
        status=status,
        code=code,
        exit_code=exit_code,
        duration_ms=12,
        out_bytes=3,
        err_bytes=4,
        truncated=False,
        phase=phase,
        audit_written=audit_written,
        original_stop_reason=original_stop_reason,
        original_exit_code=original_exit_code,
    )


class FakeObserver:
    """可编排的观察层：`results` 依次返回；记录每次调用的入参。"""

    def __init__(self, results, *, default: str = "1") -> None:
        self.results = list(results)
        self.default = default
        self.calls: list[tuple[int, int | None, str | None]] = []

    def __call__(self, pid, *, creation_time=None, image_path=None, wait_ms=5000, api=None):
        from pet.agent_exec import observe

        self.calls.append((int(pid), creation_time, image_path))
        result = self.results.pop(0) if self.results else self.default
        return observe.Observation(result, "注入观察结论")


def make_coordinator(
    *,
    config_dir,
    workspace_root,
    broker=None,
    audit_obj=None,
    port=None,
    gate=None,
    observer=None,
    launcher=None,
    phases=None,
):
    from pet.agent_exec import executor, observe

    kwargs = dict(
        config_dir=str(config_dir),
        workspace_root=str(workspace_root),
        port=port or FakePort(config_dir=str(config_dir), workspace_root=str(workspace_root)),
        broker=broker or confirm.ManualConfirmBroker(),
        audit=audit_obj,
        gate=gate,
        observer=observer or observe.observe_process,
        launcher=launcher or executor.start,
    )
    if phases is not None:
        kwargs["phases"] = phases
    return coordinator.ExecCoordinator(**kwargs)


def submission(payload=None, *, turn_uid: str = "t1", origin: str = coordinator.ORIGIN_USER):
    return coordinator.Submission(
        turn_uid=turn_uid, session_id="s1", character="pet", payload=payload or {}, origin=origin
    )


@contextlib.contextmanager
def patched_api(name: str, replacement):
    """按属性注入 `job._api()` 里的内核调用（与阶段二用例同一手法）。"""
    from pet.agent_exec import job

    api = job._api()
    original = getattr(api, name)
    setattr(api, name, replacement)
    try:
        yield
    finally:
        setattr(api, name, original)


class Tap:
    """记录一个 seam 上发生了多少次、拿到了什么（断言「Resume 恰好 0 次」之类）。"""

    def __init__(self, value=None):
        self.calls: list = []
        self.value = value

    def __call__(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        return self.value

    def __len__(self):
        return len(self.calls)


def run_in_thread(target):
    """在后台线程跑一次提交；返回 (线程, 结果容器)。事件同步由调用方负责。"""
    box: dict = {}
    thread = threading.Thread(target=lambda: box.update(result=target()), daemon=True)
    thread.start()
    return thread, box


class FakeProcessApi:
    """`observe._api()` 的替身：五类观察结论与「混合读取」都能确定性构造。

    每个身份项独立可读/不可读、独立一致/不一致——这正是 U10-10 要的输入面。
    """

    def __init__(
        self,
        *,
        open_ok: bool = True,
        last_error: int = 0,
        creation_time: int | None = None,
        image_path: str | None = None,
        creation_readable: bool = True,
        image_readable: bool = True,
        terminate_rc: int = 1,
        wait_rc: int = 0,
    ) -> None:
        from pet.agent_exec import observe

        self.open_ok = open_ok
        self.last_error = last_error
        self.creation_time = creation_time
        self.image_path = image_path
        self.creation_readable = creation_readable
        self.image_readable = image_readable
        self.terminate_rc = terminate_rc
        self.wait_rc = wait_rc
        self.terminated = 0
        self.waited: list[int] = []
        self.closed = 0
        self.WAIT_OBJECT_0 = observe.WAIT_OBJECT_0

    def OpenProcess(self, access, inherit, pid):
        return 4242 if self.open_ok else 0

    def GetProcessTimes(self, handle, created, exited, kernel, user):
        if not self.creation_readable or self.creation_time is None:
            return 0
        value = int(self.creation_time)
        created._obj.dwLowDateTime = value & 0xFFFFFFFF
        created._obj.dwHighDateTime = value >> 32
        return 1

    def QueryFullProcessImageNameW(self, handle, flags, buffer, size):
        if not self.image_readable or not self.image_path:
            return 0
        buffer.value = self.image_path
        size._obj.value = len(self.image_path)
        return 1

    def TerminateProcess(self, handle, code):
        self.terminated += 1
        return self.terminate_rc

    def WaitForSingleObject(self, handle, timeout_ms):
        self.waited.append(int(timeout_ms))
        return self.wait_rc

    def CloseHandle(self, handle):
        self.closed += 1
        return 1


class DecisionFailingAudit(FakeAudit):
    """只在「某个事件的某个 `decision`」上失败（例：只让 `exec_approved{consumed}` 写不出去）。

    `FakeAudit` 只能按事件名整体失败；「批准能写、消费写不出去」这种 fail-closed 用例
    需要更细的注入面，而它必须仍然走**同一条**真实写路径（不允许绕开 schema 校验）。
    """

    def __init__(self, config_dir: str, *, fail_pairs=(), **kwargs) -> None:
        super().__init__(config_dir, **kwargs)
        self.fail_pairs = {(str(name), str(decision)) for name, decision in fail_pairs}

    def append(self, event) -> None:
        pair = (str(event.get("event")), str(event.get("decision")))
        if pair in self.fail_pairs:
            self.refused.append(f"{pair[0]}:{pair[1]}")
            raise audit.AuditWriteError(f"注入写失败：{pair[0]}/{pair[1]}")
        super().append(event)


class GatedPort(FakePort):
    """在 `build` 或**指定序号的 `verify`** 上停住（构造 T9b 的两个窗口）。

    `verify_gate_calls` 用调用序号（0 基）选卡点：批准之后有两处重算（确认后一次、
    原子段第 2 步一次），只有序号能把「重算之后、消费授权之前」这个窗口单独留出来。
    """

    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        self.build_gate: threading.Event | None = None
        self.build_entered = threading.Event()
        self.verify_gate_calls: set[int] | None = None
        self.verify_entered = threading.Event()

    def build(self, candidate, request_id):
        self.build_entered.set()
        gate = self.build_gate
        if gate is not None:
            gate.wait(30)
        return super().build(candidate, request_id)

    def verify(self, request):
        index = len(self.verified)
        gate = self.verify_gate
        selected = self.verify_gate_calls is None or index in self.verify_gate_calls
        if selected and gate is not None:
            self.verify_entered.set()
        self.verify_gate = gate if selected else None
        try:
            return super().verify(request)
        finally:
            self.verify_gate = gate


def thread_is_inside(thread, func_name: str, timeout: float = 15.0) -> bool:
    """确定性检查：目标线程此刻正卡在名为 `func_name` 的帧里。

    「写入没完成」这种断言只有在能证明写者**已经到位**时才有意义——否则测试可能只是
    抢在写线程启动之前检查了一次空。帧栈是线程当前状态的事实，不用猜时序。
    """
    import sys as _sys
    import time as _time

    deadline = _time.monotonic() + timeout
    while _time.monotonic() < deadline:
        frame = _sys._current_frames().get(thread.ident)
        while frame is not None:
            if frame.f_code.co_name == func_name:
                return True
            frame = frame.f_back
        _time.sleep(0.005)
    return False
