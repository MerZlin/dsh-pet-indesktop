# -*- coding: utf-8 -*-
"""执行协调器：请求 / 确认 / 审计 / 预算 / 取消 / 启动的统一状态机（SPEC §2.3）。

本模块是 §2.3.2 迁移表 T1–T20 的**唯一落点**，每个方法/分支的 docstring 里标了它
实现的是哪一行。写代码时守住下面四条，缺一条都是协议破坏：

1. **状态只在协调器内迁移**（§2.3.2 标题）。所有迁移都发生在
   ``ExecCoordinator._lock`` 内；别的线程（输入线程、GUI「停止」）只**发布意图**
   （``request_cancel`` / ``request_turn_supersede``），不写终态、不写审计。
   提交线程在确认等待与执行等待上是**阻塞**的，但它释放锁等待，所以不是「持锁阻塞」。
2. **锁序固定**：``WorkspaceGate._lock`` → ``ExecCoordinator._lock``（§2.3.6）。取消入口与
   新输入发布**只**取协调器锁；写工具**只**取 gate 锁——没有任何路径反向取锁，因此无死锁。
3. **提交临界区是唯一的取消/启动线性化点**（§2.3.3 第 9 步）：取消检查 → 最终检查 →
   阶段记录 ``launched`` fsync → ``ResumeThread`` 全程持有两把锁。``Resume`` 由
   :class:`pet.agent_exec.executor.LaunchHooks` 在锁内调用，所以「检查」与「Resume」
   之间不存在可插入的窗口（U11d 的两个卡点各验一次）。
4. **终态只有一个出口**：:meth:`ExecCoordinator._emit_terminal`。收尾顺序固定为
   ① 进程清理（执行器已完成，``job_clean`` 表达结论）→ ② ``exec_end`` fsync →
   ③ 终态凭据写阶段记录 → ④ 删替身目录 → ⑤ ``phase=done`` → ⑥ 删 in-flight 文件
   （§2.3.7）。**①②③ 任一步失败或 ① 未证明完成 → 不写 ⑤、不删 ⑥**。

「请求从哪来」不在这里：配方解析、路径校验、分级、环境构造、身份计算属于阶段四的
装配层，通过 :class:`RequestPort` 注入（`evaluate` → `build` → `verify` 三次调用，
分别对应闸门第 5 步、第 7 步 T2、提交前/临界区内的重算）。本模块因此只做状态机，
不碰 recipes/env/schema——它要能被几十条时序用例在无窗口、无网络的进程里跑。
"""

from __future__ import annotations

import threading
import time
import uuid
from dataclasses import dataclass, field, replace
from typing import Callable, Iterable, Mapping, Protocol

from . import audit as audit_module
from . import confirm as confirm_module
from . import env as env_module
from . import executor as executor_module
from . import observe as observe_module
from . import testhooks
from .schema import RequestRejected

__all__ = [
    "CONFIRM_BUDGET",
    "CONFIRM_TIMEOUT_S",
    "CancelAck",
    "Candidate",
    "ExecCoordinator",
    "ExecLatch",
    "ExecResult",
    "LatchError",
    "LedgerEntry",
    "ProtectedPathError",
    "RecoveryReport",
    "RequestPort",
    "RequestState",
    "Submission",
    "TURN_EXEC_BUDGET_S",
    "WorkspaceGate",
    "ledger_category",
    "stop_event_for",
]

#: 确认预算（§2.3.5 常量）：按 T5 实际展示扣减，驳回与超时同样计数。
CONFIRM_BUDGET = 3
#: 回合执行预算（§2.3.5 常量）：只累计**实际运行时间**，不含确认等待与清理。
TURN_EXEC_BUDGET_S = 120.0
#: 单次确认等待上限（T8）。
CONFIRM_TIMEOUT_S = 60.0

#: 运行期状态（§2.3.1）。`terminal` 是本实现的第六个值：终态发布后请求立即出槽，
#: 但取消入口仍可能拿着 request_id 回来，需要能回答「已经结束了」。
PENDING_CONFIRM = "pending_confirm"
APPROVED_NOT_STARTED = "approved_not_started"
STARTING = "starting"
RUNNING = "running"
CLEANING = "cleaning"
TERMINAL = "terminal"

_RUNTIME_STATES = (PENDING_CONFIRM, APPROVED_NOT_STARTED, STARTING, RUNNING, CLEANING)

#: 账本类别（§2.3.5 账本表）。
LEDGER_SHOWN = "shown"
LEDGER_EXECUTED = "executed"
LEDGER_CANCELLED_BEFORE_EXEC = "cancelled_before_exec"
LEDGER_EXPIRED = "expired"
LEDGER_DENIED = "denied"
LEDGER_EXECUTION_FAILED = "execution_failed"

#: 提交线程给执行器的停止标签（执行器的 `_classify` 只认这几个）。
_EXECUTOR_STOP = {
    "cancelled": "cancelled_running",
    "timeout": "timeout",
    "output_limit": "output_limit",
    "internal_error": "internal_error",
}
#: 执行器的停止标签 → `exec_stop.reason`（停止原因族）。
_STOP_FAMILY = {
    "exited": "exited",
    "timeout": "timeout",
    "output_limit": "output_limit",
    "cancelled_running": "cancelled",
    "internal_error": "internal_error",
}
#: 启动期失败码 → `exec_stop.reason`（§2.5.3「J1–J7 失败 → 审计输出」表）。
_LAUNCH_STOP_REASON = {
    "cancelled_before_launch": "cancelled_before_launch",
    "turn_superseded": "final_check_failed",
    "stale_at_commit": "final_check_failed",
    "identity_changed": "final_check_failed",
    "cwd_missing": "final_check_failed",
    "resume": "resume_failed",
    "job_create": "launch_failed",
    "job_config": "launch_failed",
    "spawn": "launch_failed",
    "job_assign": "launch_failed",
    "phase_record_failed": "launch_failed",
    "audit_blocked": "launch_failed",
    "internal_error": "launch_failed",
}
class RequestState:
    """运行期状态常量集合（`str` 别名，写审计时直接落字符串）。"""

    PENDING_CONFIRM = PENDING_CONFIRM
    APPROVED_NOT_STARTED = APPROVED_NOT_STARTED
    STARTING = STARTING
    RUNNING = RUNNING
    CLEANING = CLEANING
    TERMINAL = TERMINAL


class LatchError(RuntimeError):
    """执行功能已被 latch 禁用（§2.5.6）：只有「重启 + 用户重新确认启用」能清。"""


class ProtectedPathError(PermissionError):
    """写目标落在保护根之下（§2.6.6）：不动目标、不递增代次。"""


def ledger_category(status: str, code: str) -> str | None:
    """首次终态 → 账本类别（§2.3.5 账本表）。`None` = 不写账本。"""
    if status in ("completed", "non_zero_exit", "timeout", "output_limit", "cleanup_failed", "result_unknown"):
        return LEDGER_EXECUTED
    if status == "cancelled":
        return LEDGER_CANCELLED_BEFORE_EXEC if code == "cancelled_before_launch" else LEDGER_EXECUTED
    if status == "denied":
        if code == "denied_by_user":
            return LEDGER_DENIED
        if code == "expired":
            return LEDGER_EXPIRED
        if code == "cancelled_before_start":
            return LEDGER_CANCELLED_BEFORE_EXEC
        return None
    if status == "failed_to_start":
        return LEDGER_EXECUTION_FAILED
    return None


def stop_event_for(outcome) -> tuple[str, str]:
    """`ExecutionOutcome` → `exec_stop` 的 `(reason, code)`（§2.5.3 第一张表）。

    清理失败时 `exec_stop` **仍记原始停止原因与原始码**（T18 保留原始原因）：
    `cleanup_failed` 是 `exec_end` 的结论，不是停止原因。
    """
    status = outcome.original_status if outcome.status == "cleanup_failed" else outcome.status
    code = outcome.original_code if outcome.status == "cleanup_failed" else outcome.code
    if status == "failed_to_start":
        return _LAUNCH_STOP_REASON[code], code
    if status in ("cancelled",) and code == "cancelled_before_launch":
        return "cancelled_before_launch", code
    if status == "completed":
        return "exited", "ok"
    if status == "non_zero_exit":
        return "exited", "non_zero_exit"
    if status == "timeout":
        return "timeout", "timeout"
    if status == "output_limit":
        return "output_limit", "output_limit"
    if status == "cancelled":
        return "cancelled", "cancelled_running"
    return "internal_error", "internal_error"


# --------------------------------------------------------------------------
# 对外的小类型
# --------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Submission:
    """一次执行请求的**原始输入**（模型 tool_call 的参数包原样交给 `RequestPort`）。"""

    turn_uid: str
    session_id: str = ""
    character: str = ""
    payload: object = None


@dataclass(frozen=True, slots=True)
class Candidate:
    """闸门第 5 步的产物：**无副作用**、已含语义去重指纹（§2.3.5 第 6 步要它）。"""

    fingerprint: str
    payload: object = None


@dataclass(frozen=True, slots=True)
class LedgerEntry:
    category: str
    request_id: str


@dataclass(frozen=True, slots=True)
class ExecLatch:
    """禁用状态（§2.5.6）：进程内粘滞，带原因、路径与时间戳供设置页展示。"""

    reason: str
    path: str = ""
    ts: str = ""


@dataclass(frozen=True, slots=True)
class CancelAck:
    """取消的**即时接纳回执**（§2.3.4）：只表示「意图已记录」，不表示已终止。"""

    accepted: bool
    intent_ts_mono: float = 0.0
    stage: str = ""
    terminal: "ExecResult | None" = None


@dataclass(frozen=True, slots=True)
class ExecResult:
    """一次执行的结构化结果（§3 架构末段；正文解码/包裹由阶段四的工具结果层做）。"""

    request_id: str | None
    status: str
    code: str
    reason: str
    exit_code: int | None = None
    out_bytes: int = 0
    err_bytes: int = 0
    truncated: bool = False
    duration_ms: int = 0
    stdout: bytes = b""
    stderr: bytes = b""
    audit_written: bool = True
    detail: str = ""

    @property
    def ok(self) -> bool:
        return self.status == "completed"


@dataclass(frozen=True, slots=True)
class RecoveryReport:
    """恢复扫描的结论（§2.5.5）。`not_disposed` 非零 ⇒ latch 已置位。"""

    scanned: int = 0
    replayed: int = 0
    inferred: int = 0
    disposed: int = 0
    not_disposed: int = 0
    quarantined: int = 0
    swept: int = 0
    latches: tuple[str, ...] = ()


class RequestPort(Protocol):
    """请求的来源（阶段四实现；测试用 fake）。

    三次调用分工固定，对应 spec 的三个不同时机：

    - ``evaluate(submission)``：闸门第 5 步。做 schema / 路径 / 配方 / 分级校验，产出
      **无副作用**的候选（含 §2.3.5 的候选指纹——它不需要替身目录就能算出来）。拒绝时
      抛 :class:`pet.agent_exec.schema.RequestRejected`。
    - ``build(candidate, request_id)``：T2。建替身目录、构造真实环境映射与真实 cwd、算
      `content_digests` / `dir_identity` / `workspace_fingerprint` / `request_digest`，
      返回深不可变的 :class:`ExecutionRequest`。
    - ``verify(request)``：T9 与提交临界区 9b 的重算。一致返回 ``None``；否则返回
      §2.7.4 的码：`stale_at_commit` / `identity_changed` / `cwd_missing`（代次与回合由
      协调器自己判，不走这里）。
    """

    def evaluate(self, submission: Submission) -> Candidate: ...

    def build(self, candidate: Candidate, request_id: str): ...

    def verify(self, request) -> str | None: ...


# --------------------------------------------------------------------------
# WorkspaceGate（§2.3.6）
# --------------------------------------------------------------------------


class WorkspaceGate:
    """写工具与启动提交共享的「锁 + 代次 + 本回合触及路径集合」。

    写工具的锁内顺序**固定**（v0.5 修正）：① 规范化目标路径 → ② 检查保护根 →
    ③ 执行写入 → ④ 递增代次并记入触及集合。第 ①② 步失败 = 目标未被动过 + 旧代次；
    一旦进入第 ③ 步，**无论写入返回成功还是抛错**，第 ④ 步都在 `finally` 里执行
    （「可能碰过目标」就必须让观察者看到失效），并记
    `exec_anomaly(write_failed_gen_bumped)`。
    """

    def __init__(
        self,
        protected_roots: Iterable[str] = (),
        *,
        anomaly_sink: Callable[[str], None] | None = None,
    ) -> None:
        self._lock = threading.RLock()
        self._generation = 0
        self._touched: dict[str, int] = {}
        self._protected = tuple(_norm_path(root) for root in protected_roots)
        self._anomaly_sink = anomaly_sink

    # ---- 观测 ------------------------------------------------------------

    @property
    def lock(self) -> threading.RLock:
        return self._lock

    @property
    def generation(self) -> int:
        """当前代次（进程内唯一可信计数器）。读单个 int 不需要持锁。"""
        return self._generation

    def touched_paths(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(self._touched)

    def is_protected(self, path: str) -> bool:
        target = _norm_path(path)
        return any(target == root or target.startswith(root + "\\") or target.startswith(root + "/")
                   for root in self._protected)

    # ---- 写入 ------------------------------------------------------------

    def write(self, target: str, writer: Callable[[str], object]) -> object:
        """在 gate 锁内完成一次工作区写入；返回写入器的返回值。

        :raise ProtectedPathError: 目标命中保护根（**不动目标、不递增代次**）。
        """
        normalized = _norm_path(target)
        if self.is_protected(normalized):
            raise ProtectedPathError(f"目标落在保护根之下，拒绝写入：{normalized}")
        failure: BaseException | None = None
        result = None
        with self._lock:
            try:
                result = writer(target)
            except BaseException as exc:  # noqa: BLE001 - 代次失效必须在 finally 里发生
                failure = exc
                raise
            finally:
                self._generation += 1
                self._touched[normalized] = self._generation
        if failure is not None and self._anomaly_sink is not None:  # pragma: no cover - raise 已返回
            self._anomaly_sink("write_failed_gen_bumped")
        return result

    def bump_outside_write(self) -> int:
        """非写工具的代次变化入口（外部程序检测到身份变化时用；测试也用它构造代次）。"""
        with self._lock:
            self._generation += 1
            return self._generation

    def reset_touched(self) -> None:
        with self._lock:
            self._touched.clear()


def _norm_path(path: str) -> str:
    import os

    return os.path.normcase(os.path.realpath(str(path)))


# --------------------------------------------------------------------------
# 协调器
# --------------------------------------------------------------------------


@dataclass
class _Live:
    """一个在途请求的全部可变状态（只在协调器锁内读写）。"""

    request: object
    attempt_id: str
    session_id: str
    character: str
    turn_uid: str
    state: str = PENDING_CONFIRM
    shown: bool = False
    consumed: bool = False
    handle: object | None = None
    started_mono: float | None = None
    exec_elapsed_s: float = 0.0
    stop_reason: str | None = None
    stop_code: str | None = None
    record: audit_module.PhaseRecord | None = None
    result: ExecResult | None = None
    terminal: bool = False

    @property
    def request_id(self) -> str:
        return self.request.request_id


@dataclass
class _CancelIntent:
    reason: str
    ts_mono: float


@dataclass
class _Reservation:
    attempt_id: str
    since: float = field(default_factory=time.monotonic)


class ExecCoordinator:
    """§2.3 的状态机。构造参数全部可注入，测试不需要真窗口、真配方、真审计目录。"""

    def __init__(
        self,
        *,
        config_dir: str,
        workspace_root: str,
        port: RequestPort,
        broker: confirm_module.ConfirmBroker,
        audit: audit_module.ExecutionAudit | None = None,
        phases: audit_module.PhaseStore | None = None,
        gate: WorkspaceGate | None = None,
        observer: Callable[..., observe_module.Observation] = observe_module.observe_process,
        identity_reader: Callable[[int], observe_module.ProcessIdentity] = observe_module.process_identity,
        launcher: Callable[..., object] = executor_module.start,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.config_dir = str(config_dir)
        self.workspace_root = str(workspace_root)
        self.port = port
        self.broker = broker
        self.audit = audit if audit is not None else audit_module.ExecutionAudit(self.config_dir)
        self.phases = phases if phases is not None else audit_module.PhaseStore(self.config_dir)
        self._gate = gate if gate is not None else WorkspaceGate([self.config_dir], anomaly_sink=self._anomaly_sink)
        if gate is None:
            self._gate._anomaly_sink = self._anomaly_sink
        self._observer = observer
        self._identity_reader = identity_reader
        self._launcher = launcher
        self._clock = clock

        self._lock = threading.RLock()
        self._cond = threading.Condition(self._lock)
        self._slot: _Reservation | None = None
        self._live: dict[str, _Live] = {}
        self._cancel_intents: dict[str, _CancelIntent] = {}
        self._latch: ExecLatch | None = None

        # 回合（§2.3.5）：当前 turn_uid、失效集合、撤销闸门、两个预算、指纹账本。
        self._turn_uid = ""
        self._turn_generation = 0
        self._superseded: set[str] = set()
        self._revoked: set[str] = set()
        self._turn_confirm_used = 0
        self._turn_exec_used_s = 0.0
        self._turn_ledger: dict[str, LedgerEntry] = {}
        self._anomalies: list[str] = []
        self._finished: dict[str, ExecResult] = {}
        self._recovered = False

    # ==================================================================
    # 只读观测
    # ==================================================================

    @property
    def latch(self) -> ExecLatch | None:
        return self._latch

    @property
    def gate(self) -> WorkspaceGate:
        return self._gate

    @property
    def turn_uid(self) -> str:
        return self._turn_uid

    def state_of(self, request_id: str) -> str | None:
        with self._lock:
            live = self._live.get(request_id)
            return None if live is None else live.state

    def ledger_snapshot(self) -> dict[str, LedgerEntry]:
        with self._lock:
            return dict(self._turn_ledger)

    def budget_snapshot(self) -> tuple[int, float]:
        with self._lock:
            return self._turn_confirm_used, self._turn_exec_used_s

    def anomalies(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(self._anomalies)

    def drain_anomalies(self) -> tuple[str, ...]:
        with self._lock:
            drained = tuple(self._anomalies)
            self._anomalies.clear()
            return drained

    def is_busy(self) -> bool:
        """应用级单槽是否被占用（§1.6 的连续口径：从被接纳到收尾完成）。"""
        with self._lock:
            return self._slot is not None

    # ==================================================================
    # latch（§2.5.6）
    # ==================================================================

    def latch_up(self, reason: str, path: str = "") -> ExecLatch:
        """置 latch：进程内粘滞，只有「重启 + 用户重新确认启用」能清（§2.5.6）。"""
        with self._lock:
            if self._latch is None:
                stamp = time.strftime("%Y-%m-%dT%H:%M:%S%z")
                self._latch = ExecLatch(reason=reason, path=path or self.config_dir, ts=stamp)
            return self._latch

    def _anomaly_sink(self, label: str) -> None:
        with self._lock:
            self._anomalies.append(label)

    def _anomaly(self, label: str, live: _Live | None = None, *, digest: str | None = None) -> None:
        """记一条 `exec_anomaly`（诊断事件；不改变状态、不计终态）。"""
        self._anomaly_sink(label)
        event = audit_module.build_event(
            "exec_anomaly",
            source="coordinator",
            code=label,
            request_digest=digest,
            **_envelope_kwargs(live),
        )
        try:
            self.audit.append(event)
        except audit_module.AuditWriteError:
            self.latch_up("audit_blocked", self.audit.path)

    # ==================================================================
    # 回合管理（§2.3.5）
    # ==================================================================

    def request_turn_supersede(self, new_turn_uid: str) -> tuple[str, ...]:
        """输入线程发布「新用户输入到达」（T9b 的发布点）。

        **只做快速发布**：递增回合代次、把旧 `turn_uid` 放进失效集合、清空两个预算与
        指纹账本，并把当时的 `pending_confirm` / `approved_not_started` 记进待失效列表。
        **不写终态、不写审计**——终态仍只由协调器产生（§2.3.5 第 2 步）。

        它仍然要取协调器锁，而锁可能正被提交临界区的 fsync 占用，所以「发布何时可见」
        没有硬上界；准确口径是：**发布先获锁 → 提交临界区第 9b 步必然看见失效
        （T12b，零 Resume）；提交先获锁 → 已过 9d，按 T20 保留运行中任务**。

        锁外只做一件事：给待失效的确认框发 **dismiss**（`broker.close`）。这不是状态转换，
        而是「叫醒正在等用户点击的协调器线程」——GUI 适配器内部用 queued signal 把它送回
        自己的线程，所以它不违反「GUI 只在 GUI 线程操作」。不叫醒的话，T9b 就得等用户
        真的点一下才有机会执行，那是缺陷不是设计。

        返回需要关闭确认框的 request_id 列表。
        """
        if not new_turn_uid:
            raise ValueError("new_turn_uid 不得为空")
        with self._lock:
            old = self._turn_uid
            self._turn_generation += 1
            if old:
                self._superseded.add(old)
            self._turn_uid = str(new_turn_uid)
            self._turn_confirm_used = 0
            self._turn_exec_used_s = 0.0
            self._turn_ledger.clear()
            affected = tuple(
                live.request_id
                for live in self._live.values()
                if live.state in (PENDING_CONFIRM, APPROVED_NOT_STARTED)
            )
            running = tuple(
                live.request_id for live in self._live.values() if live.state in (STARTING, RUNNING, CLEANING)
            )
        for request_id in affected:
            self.broker.close(request_id, "superseded")
        for request_id in running:
            # T20：运行中/清理中不迁移、不终止，只留诊断（新回合的请求会 denied_busy）。
            self._anomaly("turn_switched_while_running", self._live.get(request_id))
        return affected

    def _turn_valid(self, turn_uid: str) -> bool:
        """回合有效性（调用方持锁）：必须是当前回合，且不在失效集合里。"""
        if not turn_uid:
            return False
        if not self._turn_uid:
            self._turn_uid = turn_uid  # 第一个回合就地接管
            return True
        return turn_uid == self._turn_uid and turn_uid not in self._superseded

    # ==================================================================
    # 取消入口（§2.3.4）
    # ==================================================================

    def request_cancel(self, request_id: str, reason: str = "cancelled") -> CancelAck:
        """统一取消入口。**锁内只做一次字典写入**（无 I/O、无 fsync），然后唤醒执行器。

        回执分两阶段：本方法返回的是**即时接纳回执**（意图已记录）；异步终态由
        :class:`ExecResult` 在提交线程里返回。`accepted=False` 时附带当前终态快照。
        """
        if reason not in _EXECUTOR_STOP:
            raise ValueError(f"未知的取消原因族：{reason!r}")
        with self._lock:
            live = self._live.get(request_id)
            if live is None or live.state == TERMINAL:
                # 回执的第二种形态：申请已被收尾 → 假 + 当前终态快照（§2.3.4）。
                snapshot = live.result if live is not None else self._finished.get(request_id)
                return CancelAck(accepted=False, stage=TERMINAL, terminal=snapshot)
            if live.state == CLEANING:
                # §2.3.4：cleaning 里的重复取消只记 anomaly，不改变停止原因。
                duplicate = True
            else:
                duplicate = False
                self._cancel_intents[request_id] = _CancelIntent(reason, self._clock())
            stage = live.state
            handle = live.handle if live.state == RUNNING else None
            needs_close = stage in (PENDING_CONFIRM, APPROVED_NOT_STARTED)
            stamp = self._cancel_intents[request_id].ts_mono if not duplicate else self._clock()
        if duplicate:
            self._anomaly("cancel_duplicate", live)
            return CancelAck(accepted=True, intent_ts_mono=stamp, stage=CLEANING)
        # 锁外：关闭确认框（GUI 适配器可能是 queued signal）、唤醒执行器（执行器自己无 I/O）。
        if needs_close:
            self.broker.close(request_id, reason)
        if handle is not None:
            handle.cancel(_EXECUTOR_STOP[reason])
        return CancelAck(accepted=True, intent_ts_mono=stamp, stage=stage)

    def _cancel_intent(self, request_id: str) -> _CancelIntent | None:
        with self._lock:
            return self._cancel_intents.get(request_id)

    # ==================================================================
    # 提交（T1–T11）
    # ==================================================================

    def submit(self, submission: Submission) -> ExecResult:
        """模型一次 `exec_shell` 调用的完整处理：闸门 → 确认 → 原子段 → 收尾。

        外层兜住一切异常：**执行类调用不许向工具层抛出**（§2.5.1 末段：handler 按状态
        全包异常，否则外层异常分支又是一次潜在审计旁路），并且按 §2.3.7 的异常分派表
        决定写 `exec_denied` 还是走收尾。
        """
        try:
            return self._submit(submission)
        except BaseException as exc:  # noqa: BLE001 - 执行边界：任何异常都要落成终态
            return self._dispatch_exception(submission, exc)

    def _dispatch_exception(self, submission: Submission, exc: BaseException) -> ExecResult:
        """§2.3.7 的异常分派：未进原子段 → `denied/internal_error`；已进 → 收尾出终态。"""
        context = _Context(attempt_id=uuid.uuid4().hex, submission=submission)
        with self._lock:
            live = next(
                (
                    item
                    for item in self._live.values()
                    if item.turn_uid == submission.turn_uid and not item.terminal
                ),
                None,
            )
            state = None if live is None else live.state
            handle = None if live is None else live.handle
        detail = f"{type(exc).__name__}: {exc}"
        if live is not None and state in (STARTING, RUNNING, CLEANING):
            # 已 Resume 过：**不得**写 exec_denied（§2.3.7 异常分派表）。
            if handle is not None:
                try:
                    handle.cancel("internal_error")
                    outcome = handle.wait()
                except BaseException:  # noqa: BLE001
                    outcome = _synthetic_outcome(live, status="result_unknown", code="internal_error")
            else:
                outcome = _synthetic_outcome(live, status="result_unknown", code="internal_error")
            return self._finish_outcome(context, live, outcome)
        return self._finish_denied(context, live, "internal_error", detail=detail)

    def _submit(self, submission: Submission) -> ExecResult:
        attempt_id = uuid.uuid4().hex
        context = _Context(attempt_id=attempt_id, submission=submission)

        # ---- 闸门第 1–4 步（T1） --------------------------------------
        failure = self._early_gate(submission)
        if failure is not None:
            return self._finish_denied(context, None, failure)

        # ---- 闸门第 5 步：schema / 路径 / 配方 / 分级（锁外，可能碰文件系统） ----
        try:
            candidate = self.port.evaluate(submission)
        except RequestRejected as exc:
            self._release_slot()
            return self._finish_denied(context, None, exc.code, detail=exc.detail)
        except Exception as exc:  # noqa: BLE001 - 未进原子段的未预期异常
            self._release_slot()
            return self._finish_denied(context, None, "internal_error",
                                       detail=f"{type(exc).__name__}: {exc}")

        # ---- 闸门第 6 步：指纹账本（候选指纹，此时还没有 request_id） --------
        duplicate = self._ledger_hit(submission.turn_uid, candidate.fingerprint)
        if duplicate is not None:
            self._release_slot()
            return self._finish_denied(
                context,
                None,
                "duplicate_request",
                fingerprint=candidate.fingerprint,
                replayed_from=duplicate.request_id,
            )

        # ---- 闸门第 7 步：T2 构造请求 ---------------------------------
        request_id = uuid.uuid4().hex
        try:
            request = self.port.build(candidate, request_id)
        except RequestRejected as exc:
            self._release_slot()
            return self._finish_denied(context, None, exc.code, detail=exc.detail)
        except Exception as exc:  # noqa: BLE001
            self._release_slot()
            return self._finish_denied(context, None, "internal_error",
                                       detail=f"{type(exc).__name__}: {exc}")

        live = _Live(
            request=request,
            attempt_id=attempt_id,
            session_id=submission.session_id,
            character=submission.character,
            turn_uid=submission.turn_uid,
        )
        with self._lock:
            self._live[request_id] = live

        # T2：exec_request{pending} **fsync**；失败 → denied/audit_blocked + latch
        digest = request.request_digest()
        try:
            self.audit.append(
                audit_module.build_event(
                    "exec_request",
                    attempt_id=attempt_id,
                    request_id=request_id,
                    session_id=submission.session_id,
                    turn_uid=submission.turn_uid,
                    character=submission.character,
                    source="coordinator",
                    request_digest=digest,
                    **_request_event_fields(request),
                    decision="pending",
                )
            )
        except audit_module.AuditWriteError as exc:
            self.latch_up("audit_blocked", self.audit.path)
            return self._finish_denied(context, live, "audit_blocked", detail=str(exc))

        # ---- T5/T6/T7/T8/T9/T9b：确认 ----------------------------------
        decision = self._ask_confirmation(live, digest)
        if decision is None:  # on_shown 的审计失败已经处理（denied/audit_blocked + latch）
            return self._finish_denied(context, live, "audit_blocked")

        denial = self._apply_decision(live, decision)
        if denial is not None:
            # 未批准：终态已定（T6/T7/T8/T9b/取消/T10a）
            code, extra = denial
            return self._finish_denied(context, live, code, **extra)

        # ---- T9 之后的 stale 重算（§2.3.3 第 2 步的确认侧） -----------
        stale = self._recheck(request, live)
        if stale is not None:
            return self._finish_denied(context, live, "request_stale", detail=stale)

        # ---- T11–T17：原子段 + 收尾 -----------------------------------
        return self._atomic_and_settle(context, live)

    # ---- 闸门 -----------------------------------------------------------

    def _early_gate(self, submission: Submission) -> str | None:
        """闸门第 1–4 步（顺序不得重排，§2.3.5）。返回拒绝码或 `None`。

        通过时**占槽**（连续口径：从被接纳到收尾完成始终占槽）。
        """
        with self._lock:
            if self._latch is not None:
                return "denied_exec_disabled"
            if not self._turn_valid(submission.turn_uid):
                return "turn_superseded"
            if submission.turn_uid in self._revoked:
                # T7 之后：本回合后续执行请求在这里就被挡掉，不进 schema、不弹窗、不扣预算。
                return "turn_revoked_after_denial"
            if self._slot is not None:
                return "denied_busy"
            if self._turn_confirm_used >= CONFIRM_BUDGET:
                return "denied_budget"
            if TURN_EXEC_BUDGET_S - self._turn_exec_used_s < 1.0:
                return "denied_budget"
            self._slot = _Reservation(attempt_id=uuid.uuid4().hex, since=self._clock())
            return None

    def _release_slot(self) -> None:
        with self._lock:
            self._slot = None
            self._cond.notify_all()

    def _ledger_hit(self, turn_uid: str, fingerprint: str) -> LedgerEntry | None:
        """闸门第 6 步（T3/T4/T4b）：命中账本且类别不是 `execution_failed` → 拒绝。

        `execution_failed` 放行（T4b：零执行过、授权已消费 → 允许重新申请）；
        latch 置位时第 1 步已经拦住，轮不到这里。账本按回合隔离，新回合清空。
        """
        with self._lock:
            entry = self._turn_ledger.get(fingerprint)
            if entry is None:
                return None
            if entry.category in (LEDGER_EXECUTION_FAILED,):
                return None
            return entry

    # ---- 确认 -----------------------------------------------------------

    def _ask_confirmation(self, live: _Live, digest: str) -> confirm_module.ConfirmDecision | None:
        """T5–T9b：展示确认框、等决定。：return None 表示 T5 的审计写失败（已处置）。

        `on_shown` **只记标记**（不写审计、不扣预算）：真 GUI 里它在 GUI 线程上被调用，
        审计 fsync 不许在那里发生（§2.5.7）。扣预算与 `exec_request{shown}` 由协调器线程
        在 `ask()` 返回后立刻补做——「实际展示」这个事实已经由 `on_shown` 确定。
        """
        presentation = self._presentation(live)
        shown = {"flag": False}
        deadline = self._clock() + CONFIRM_TIMEOUT_S

        def on_shown() -> None:
            # 只记标记：真 GUI 里这里跑在 GUI 线程上，审计 fsync 不许在那里发生（§2.5.7）。
            shown["flag"] = True

        decision = self.broker.ask(
            presentation, request_digest=digest, deadline_mono=deadline, on_shown=on_shown
        )

        if shown["flag"]:
            if not self._note_shown(live, digest):
                return None

        # 迟到决定丢弃（T8）：即使 broker 说 allow，过了 deadline 也按 expired。
        if self._clock() > deadline and decision.decision == confirm_module.DECISION_ALLOW:
            decision = confirm_module.ConfirmDecision(decision.request_id, confirm_module.DECISION_EXPIRED)
        return decision

    def _note_shown(self, live: _Live, digest: str) -> bool:
        """T5：扣确认预算（1/N）+ 账本标记已展示 + `exec_request{shown}`。失败返回 False。

        **扣在哪个回合**按展示时的回合归属：确认框展示之后才被新输入取代的请求，它那次
        展示属于**旧回合**（旧回合的计数已经被清掉了），不许记到新回合头上。
        """
        with self._lock:
            current = live.turn_uid == self._turn_uid and live.turn_uid not in self._superseded
            if current:
                self._turn_confirm_used += 1
                fingerprint = live.request.fingerprint
                if fingerprint not in self._turn_ledger:
                    self._turn_ledger[fingerprint] = LedgerEntry(LEDGER_SHOWN, live.request_id)
            live.shown = True
        try:
            self.audit.append(
                audit_module.build_event(
                    "exec_request",
                    attempt_id=live.attempt_id,
                    request_id=live.request_id,
                    session_id=live.session_id,
                    turn_uid=live.turn_uid,
                    character=live.character,
                    source="confirm",
                    request_digest=digest,
                    **_request_event_fields(live.request),
                    decision="shown",
                )
            )
        except audit_module.AuditWriteError:
            self.latch_up("audit_blocked", self.audit.path)
            return False
        return True

    def _apply_decision(
        self, live: _Live, decision: confirm_module.ConfirmDecision
    ) -> tuple[str, dict] | None:
        """按迁移表落状态。批准返回 ``None``；否则返回 `(code, 额外字段)`。"""
        with self._lock:
            # 失效优先于用户决定：新输入（T9b）与取消意图都在这里生效。
            if not self._turn_valid(live.turn_uid):
                return "turn_superseded", {}
            intent = self._cancel_intents.get(live.request_id)
            if intent is not None:
                return "cancelled_before_start", {}
            if decision.decision == confirm_module.DECISION_DENY:
                # T7：用户拒绝 = 本回合后续所有执行请求硬拒绝。
                self._revoked.add(live.turn_uid)
                return "denied_by_user", {}
            if decision.decision == confirm_module.DECISION_EXPIRED:
                return "expired", {}
            if decision.decision == confirm_module.DECISION_NO_SURFACE:
                return "denied_no_surface", {}
            if decision.decision == confirm_module.DECISION_SUPERSEDED:
                return "turn_superseded", {}
            if decision.decision == confirm_module.DECISION_CANCELLED:
                return "cancelled_before_start", {}
            if decision.decision != confirm_module.DECISION_ALLOW:
                return "internal_error", {}
            live.state = APPROVED_NOT_STARTED

        # T9：exec_approved{allow} **fsync**；失败 → denied/audit_blocked + latch、零执行。
        digest = live.request.request_digest()
        try:
            self.audit.append(
                audit_module.build_event(
                    "exec_approved",
                    attempt_id=live.attempt_id,
                    request_id=live.request_id,
                    session_id=live.session_id,
                    turn_uid=live.turn_uid,
                    character=live.character,
                    source="confirm",
                    request_digest=digest,
                    decision="allow",
                )
            )
        except audit_module.AuditWriteError:
            self.latch_up("audit_blocked", self.audit.path)
            return "audit_blocked", {}
        return None

    def _presentation(self, live: _Live) -> confirm_module.ConfirmPresentation:
        request = live.request
        return confirm_module.ConfirmPresentation(
            request_id=live.request_id,
            recipe_id=request.recipe_id,
            effective_tier=int(request.effective_tier),
            argv_display=tuple(audit_module.redact_secret_like(token) for token in request.final_argv),
            cwd_role=request.cwd_role,
            timeout_s=int(request.timeout_s),
            title="确认执行",
            risk_lines=confirm_module.risk_lines_for(int(request.effective_tier)),
            tier_lines=tuple(reason.text for reason in request.tier_reasons),
        )

    # ---- 重算 -----------------------------------------------------------

    def _recheck(self, request, live: _Live | None = None) -> str | None:
        """T9 的重算（§2.3.3 第 2 步的确认侧）：代次 / 身份 / digest / cwd。

        返回 None 或 §2.7.4 的码。**只在锁外调用**（要读文件系统算身份）。
        """
        if self._gate.generation != request.workspace_gen:
            return "stale_at_commit"
        try:
            return self.port.verify(request)
        except Exception as exc:  # noqa: BLE001 - 重算自己失败 = 证明不了没变
            return "identity_changed" if "identity" in str(exc) else "stale_at_commit"

    # ==================================================================
    # 原子段（T11–T17）
    # ==================================================================

    def _atomic_and_settle(self, context: "_Context", live: _Live) -> ExecResult:
        request = live.request
        # ---- T11a：原子段入口前置检查前的取消意图（零执行、授权未消费） ----
        with self._lock:
            if live.request_id in self._cancel_intents:
                return self._finish_denied(context, live, "cancelled_before_start")
            if not self._turn_valid(live.turn_uid):
                return self._finish_denied(context, live, "turn_superseded")
            if live.consumed:
                self._anomaly("already_consumed", live)
                return live.result or self._finish_denied(context, live, "internal_error")

        # ---- 第 2 步：重算（锁外）。失败 → denied/request_stale、授权不消费 ----
        stale = self._recheck(request, live)
        if stale is not None:
            return self._finish_denied(context, live, "request_stale", detail=stale)

        # ---- 第 3 步：预留执行预算（§2.3.3 第 3 步） ----
        with self._lock:
            remaining = TURN_EXEC_BUDGET_S - self._turn_exec_used_s
        timeout_s = min(float(request.timeout_s), remaining)
        if timeout_s < 1.0:
            return self._finish_denied(context, live, "denied_budget")

        # ---- 第 4 步：消费授权（一次性）→ starting → 阶段记录 approved fsync ----
        with self._lock:
            if live.consumed:
                self._anomaly("already_consumed", live)
                return live.result or self._finish_denied(context, live, "internal_error")
            live.consumed = True
            live.state = STARTING
        if not self._write_approved_record(live):
            return self._finish_outcome(
                context,
                live,
                _synthetic_outcome(live, status="failed_to_start", code="phase_record_failed"),
            )

        # ---- 第 5/6/7/8/9 步：执行器的原子段（接缝见 LaunchHooks） ----
        spec = self._launch_spec(live, timeout_s)
        hooks = executor_module.LaunchHooks(
            on_spawned=lambda pid: self._hook_spawned(live, pid),
            commit=lambda pid, resume: self._hook_commit(live, pid, resume),
            on_stopping=lambda stop: self._hook_stopping(live, stop),
        )
        self._audit_approved_consumed(live)
        handle = self._launcher(spec, hooks=hooks)
        live.handle = None if handle.outcome is not None else handle

        if handle.outcome is not None:
            # 原子段内失败：终态已由执行器收尾（含清理失败的覆盖）。
            return self._finish_outcome(context, live, handle.outcome)

        # ---- 第 10 步：collecting（锁外，fsync 失败只 latch，不打断执行） ----
        with self._lock:
            live.state = RUNNING
            # 提交点与「handle 发布」之间到达的取消意图：`request_cancel` 那时还拿不到
            # handle（只能记意图），所以在这里补一次唤醒——否则意图要等到进程自己
            # 结束（最长到超时）才生效，那就是丢取消。
            intent = self._cancel_intents.get(live.request_id)
        if intent is not None:
            handle.cancel(_EXECUTOR_STOP[intent.reason])
        self._write_collecting_record(live)

        testhooks.hit(testhooks.HOOK_BEFORE_WAIT)
        outcome = handle.wait()
        return self._finish_outcome(context, live, outcome)

    # ---- 原子段的三个接缝 -----------------------------------------------

    def _write_approved_record(self, live: _Live) -> bool:
        """J1：`phase=approved` 阶段记录（含最小信封字段）fsync。失败 → latch、零执行。"""
        record = audit_module.PhaseRecord(
            request_id=live.request_id,
            phase="approved",
            ts=_now_iso(),
            attempt_id=live.attempt_id,
            session_id=live.session_id,
            character=live.character,
            request_digest=live.request.request_digest(),
            turn_uid=live.turn_uid,
            recipe_id=live.request.recipe_id,
        )
        try:
            self.phases.write(record)
        except audit_module.PhaseRecordError:
            self.latch_up("phase_record_failed", self.phases.root)
            return False
        live.record = record
        return True

    def _audit_approved_consumed(self, live: _Live) -> None:
        """T11：`exec_approved{consumed}`。写失败 → latch（终态随后由执行器侧失败落表）。"""
        try:
            self.audit.append(
                audit_module.build_event(
                    "exec_approved",
                    attempt_id=live.attempt_id,
                    request_id=live.request_id,
                    session_id=live.session_id,
                    turn_uid=live.turn_uid,
                    character=live.character,
                    source="coordinator",
                    request_digest=live.request.request_digest(),
                    decision="consumed",
                )
            )
        except audit_module.AuditWriteError:
            self.latch_up("audit_blocked", self.audit.path)

    def _hook_spawned(self, live: _Live, pid: int) -> None:
        """J5：pid + 创建时间 + 映像路径进阶段记录（fsync）。失败 → 不许执行。"""
        identity = observe_module.ProcessIdentity(pid=int(pid), creation_time=None, image_path=None)
        try:
            identity = self._identity_reader(int(pid))
        except Exception:  # noqa: BLE001 - 读不出身份不是失败（窗口甲/乙的诚实边界）
            identity = observe_module.ProcessIdentity(int(pid), None, None)
        assert live.record is not None
        record = replace(
            live.record,
            pid=int(pid),
            process_creation_time=identity.creation_time,
            image_path=identity.image_path,
        )
        try:
            self.phases.write(record)
        except audit_module.PhaseRecordError:
            self.latch_up("phase_record_failed", self.phases.root)
            raise executor_module.LaunchAbort("phase_record_failed", detail="J5 阶段记录写入失败") from None
        live.record = record

    def _hook_commit(self, live: _Live, pid: int, resume: Callable[[], None]) -> None:
        """第 9 步提交临界区（§2.3.3）：**唯一**的取消/启动线性化点。

        顺序固定，不得交换：`gate.lock` → `coordinator.lock` → a 取消检查 →
        b 最终检查 → c `phase=launched` fsync → d `ResumeThread`。

        - a（T11b/J8c）：取消先赢 → 不 Resume，抛 `LaunchAbort("cancelled_before_launch")`。
        - b（T12b/J8b）：最终检查失败 → 不 Resume，抛 `LaunchAbort(<code>)`
          （`turn_superseded` / `stale_at_commit` / `identity_changed` / `cwd_missing`）。
        - c（J8）：写失败 → 不 Resume，抛 `LaunchAbort("phase_record_failed")`。
        - d（J8d）：`ResumeThread` 失败 → `LaunchAbort("resume")`；成功 → 状态 `running`。
        """
        # J7：exec_launch 审计 fsync（临界区之前，§2.3.3 第 8 步）。失败零执行 + latch。
        try:
            self.audit.append(
                audit_module.build_event(
                    "exec_launch",
                    attempt_id=live.attempt_id,
                    request_id=live.request_id,
                    session_id=live.session_id,
                    turn_uid=live.turn_uid,
                    character=live.character,
                    source="launcher",
                    request_digest=live.request.request_digest(),
                    exe_identity=[list(pair) for pair in live.request.exe_identity],
                    pid=int(pid),
                    phase="launched",
                )
            )
        except audit_module.AuditWriteError:
            self.latch_up("audit_blocked", self.audit.path)
            raise executor_module.LaunchAbort("audit_blocked", detail="J7 exec_launch 写入失败") from None

        testhooks.hit(testhooks.HOOK_BEFORE_COMMIT_PAUSE)

        with self._gate.lock:
            with self._lock:
                testhooks.hit(testhooks.HOOK_IN_COMMIT_BEFORE_CHECK)

                # a. 取消检查（T11b / 9a）
                intent = self._cancel_intents.get(live.request_id)
                if intent is not None:
                    live.state = CLEANING
                    live.stop_reason = "cancelled_before_launch"
                    live.stop_code = "cancelled_before_launch"
                    raise executor_module.LaunchAbort(
                        "cancelled_before_launch", status="cancelled", detail="取消先赢（未 Resume）"
                    )

                # b. 最终检查（T12b / 9b）：回合有效性（含新输入的失效发布）、代次、
                #    digest、身份、cwd。任何一项失败都**不 Resume**。
                code = self._final_check(live)
                if code is not None:
                    live.state = CLEANING
                    live.stop_reason = "final_check_failed"
                    live.stop_code = code
                    raise executor_module.LaunchAbort(code, detail=f"提交临界区最终检查失败：{code}")

                testhooks.hit(testhooks.HOOK_IN_COMMIT_AFTER_CHECK)

                # c. phase=launched fsync（崩溃后「可能已执行」的唯一分界线）
                assert live.record is not None
                try:
                    self.phases.write(live.record.advance("launched"))
                except audit_module.PhaseRecordError:
                    self.latch_up("phase_record_failed", self.phases.root)
                    live.state = CLEANING
                    live.stop_reason = "launch_failed"
                    raise executor_module.LaunchAbort(
                        "phase_record_failed", detail="J8 阶段记录 launched 写入失败"
                    ) from None
                live.record = live.record.advance("launched")

                # d. Resume（在锁内！提交点 = ResumeThread 成功）
                try:
                    resume()
                except executor_module.JobError as exc:
                    live.state = CLEANING
                    live.stop_reason = "resume_failed"
                    live.stop_code = "resume"
                    raise executor_module.LaunchAbort("resume", detail=exc.detail) from None
                live.state = RUNNING
                live.started_mono = self._clock()

        testhooks.hit(testhooks.HOOK_COMMITTED)

    def _final_check(self, live: _Live) -> str | None:
        """9b 的最终检查（调用方已持两把锁）：返回失败码或 None。"""
        if not self._turn_valid(live.turn_uid):
            return "turn_superseded"
        if self._gate.generation != live.request.workspace_gen:
            return "stale_at_commit"
        try:
            verify_code = self.port.verify(live.request)
        except Exception:  # noqa: BLE001 - 重算自己失败 = 证明不了没变
            return "identity_changed"
        if verify_code is not None:
            return verify_code
        return None

    def _hook_stopping(self, live: _Live, stop: str) -> None:
        """进入 `cleaning`（第 ⑦ 步）：记停止原因 + 冻结执行时长。**不得抛异常**。"""
        family = _STOP_FAMILY.get(stop, "internal_error")
        with self._lock:
            if live.started_mono is not None:
                live.exec_elapsed_s = max(0.0, self._clock() - live.started_mono)
            if live.state in (RUNNING, STARTING):
                live.state = CLEANING
            if live.stop_reason is None:
                live.stop_reason = family
                live.stop_code = family
        if live.record is not None and live.record.stop_reason is None:
            try:
                record = replace(live.record, stop_reason=family)
                self.phases.write(record.advance("cleaning"))
                live.record = record.advance("cleaning")
            except (audit_module.PhaseRecordError, audit_module.PhaseOrderError):
                self.latch_up("phase_record_failed", self.phases.root)

    def _write_collecting_record(self, live: _Live) -> None:
        if live.record is None:
            return
        try:
            record = live.record.advance("collecting")
            self.phases.write(record)
            live.record = record
        except (audit_module.PhaseRecordError, audit_module.PhaseOrderError):
            # 记录停在 `launched` 已经表达了「可能已执行」，不打断正在跑的任务。
            self.latch_up("phase_record_failed", self.phases.root)

    def _launch_spec(self, live: _Live, timeout_s: float):
        request = live.request
        return executor_module.LaunchSpec(
            request_id=live.request_id,
            argv=tuple(request.final_argv),
            cwd=request.cwd,
            env=dict(request.env_map),
            timeout_s=float(timeout_s),
            stdout_limit_bytes=request.output_budget.stdout_limit_bytes,
            stderr_limit_bytes=request.output_budget.stderr_limit_bytes,
            model_body_limit_bytes=request.output_budget.model_body_limit_bytes,
        )

    # ==================================================================
    # 终态（唯一出口）
    # ==================================================================

    def _finish_denied(
        self,
        context: "_Context",
        live: _Live | None,
        code: str,
        *,
        fingerprint: str | None = None,
        replayed_from: str | None = None,
        detail: str = "",
    ) -> ExecResult:
        """未进入原子段的终态：只写 `exec_denied`（§2.3.1），不写 `exec_end`。

        `status` 恒为 `denied`、`reason` 由 `(denied, code)` 按 §2.7.4 反查——**不接受**
        调用方传 status/reason：这一类终态在表里只有一种 status，让调用方各传一次就是
        给「把 code 当 status」这类笔误留门（本阶段真的犯过一次）。
        """
        status = "denied"
        try:
            reason = audit_module.terminal_reason(status, code)
        except audit_module.AuditSchemaError:
            self._anomaly("terminal_lost", live)
            code = "internal_error"
            reason = audit_module.terminal_reason(status, code)
        request_id = None if live is None else live.request_id
        event_kwargs: dict[str, object] = {}
        if fingerprint is not None:
            event_kwargs["fingerprint"] = fingerprint
        if replayed_from is not None:
            event_kwargs["replayed_from"] = replayed_from
        written = self._append_denied(context, live, status, reason, code, event_kwargs)
        result = ExecResult(
            request_id=request_id,
            status=status,
            code=code,
            reason=reason,
            audit_written=written,
            detail=detail,
        )
        self._settle(live, result, status, code, request_id=request_id, fingerprint=fingerprint, replayed_from=replayed_from)
        return result

    def _append_denied(
        self,
        context: "_Context",
        live: _Live | None,
        status: str,
        reason: str,
        code: str,
        extras: Mapping[str, object],
    ) -> bool:
        try:
            self.audit.append(
                audit_module.build_event(
                    "exec_denied",
                    attempt_id=live.attempt_id if live else context.attempt_id,
                    request_id=live.request_id if live else None,
                    session_id=live.session_id if live else context.submission.session_id,
                    turn_uid=live.turn_uid if live else context.submission.turn_uid,
                    character=live.character if live else context.submission.character,
                    source="coordinator",
                    status=status,
                    reason=reason,
                    code=code,
                    request_digest=None if live is None else live.request.request_digest(),
                    **extras,
                )
            )
        except (audit_module.AuditWriteError, audit_module.AuditSchemaError):
            self.latch_up("audit_blocked", self.audit.path)
            return False
        return True

    def _finish_outcome(self, context: "_Context", live: _Live, outcome) -> ExecResult:
        """收尾顺序 ①–⑥（§2.3.7）：只由这一条路径产生 `exec_end`。"""
        status, code = outcome.status, outcome.code
        try:
            row = audit_module.terminal_row(status, code)
        except audit_module.AuditSchemaError:
            # 表外组合是缺陷：不许把缺陷当成终态写出去，也不许留一个没有终态的请求。
            self._anomaly("terminal_lost", live)
            status, code = "result_unknown", "internal_error"
            row = audit_module.terminal_row(status, code)
        if row.sets_latch:
            # §2.7.4 的「置 latch」列：`cleanup_failed` 全族 + `audit_blocked` +
            # `phase_record_failed`。latch 是进程内粘滞的，这里只是把原因与路径记准。
            self.latch_up(code, self.phases.root if status == "failed_to_start" else self.config_dir)
        reason = audit_module.terminal_reason(status, code)
        stop_reason, stop_code = stop_event_for(outcome)

        # exec_stop：触发停止只记原因，不出终态（§2.3.7）。清理失败时仍记原始原因。
        self._append_stop(live, stop_reason, stop_code, phase=live.record.phase if live.record else "cleaning")

        # ② exec_end fsync
        credential_phase = live.record.phase if live.record is not None else "cleaning"
        audit_written = self._append_end(live, outcome, status, code, reason, stop_reason, credential_phase)

        # ③ 终态凭据写阶段记录（fsync）
        credential = audit_module.TerminalCredential(
            status=status,
            code=code,
            exit_code=outcome.exit_code,
            duration_ms=int(outcome.duration_ms),
            out_bytes=int(outcome.out_bytes),
            err_bytes=int(outcome.err_bytes),
            truncated=bool(outcome.truncated),
            phase=credential_phase,
            audit_written=audit_written,
            original_stop_reason=stop_reason if outcome.status == "cleanup_failed" else None,
            original_exit_code=outcome.original_exit_code if outcome.status == "cleanup_failed" else None,
        )
        credential_ok = self._write_credential(live, credential)

        # ④ 替身目录处置（尝试级：失败不改写终态、不置 latch）
        self._dispose_sandbox(live)

        # ⑤⑥ 只有「① 已证明完成 + ②③ 已落盘」才写 done、删记录
        settled_cleanly = bool(outcome.job_clean) and audit_written and credential_ok
        self._close_record(live, settled_cleanly=settled_cleanly)

        result = ExecResult(
            request_id=live.request_id,
            status=status,
            code=code,
            reason=reason,
            exit_code=outcome.exit_code,
            out_bytes=int(outcome.out_bytes),
            err_bytes=int(outcome.err_bytes),
            truncated=bool(outcome.truncated),
            duration_ms=int(outcome.duration_ms),
            stdout=bytes(getattr(outcome, "stdout", b"") or b""),
            stderr=bytes(getattr(outcome, "stderr", b"") or b""),
            audit_written=audit_written,
            detail=str(getattr(outcome, "detail", "") or ""),
        )
        self._settle(live, result, status, code, request_id=live.request_id)
        return result

    def _append_stop(self, live: _Live, reason: str, code: str, *, phase: str) -> None:
        try:
            self.audit.append(
                audit_module.build_event(
                    "exec_stop",
                    attempt_id=live.attempt_id,
                    request_id=live.request_id,
                    session_id=live.session_id,
                    turn_uid=live.turn_uid,
                    character=live.character,
                    source="coordinator",
                    reason=reason,
                    code=code,
                    request_digest=live.request.request_digest(),
                    phase=phase,
                )
            )
        except (audit_module.AuditWriteError, audit_module.AuditSchemaError):
            self.latch_up("audit_blocked", self.audit.path)

    def _append_end(
        self,
        live: _Live,
        outcome,
        status: str,
        code: str,
        reason: str,
        stop_reason: str,
        phase: str,
    ) -> bool:
        extras: dict[str, object] = {
            "exit_code": outcome.exit_code,
            "duration_ms": int(outcome.duration_ms),
            "out_bytes": int(outcome.out_bytes),
            "err_bytes": int(outcome.err_bytes),
            "truncated": bool(outcome.truncated),
            "phase": phase,
        }
        if outcome.status == "cleanup_failed":
            extras["original_stop_reason"] = stop_reason
            extras["original_exit_code"] = outcome.original_exit_code
        try:
            self.audit.append(
                audit_module.build_event(
                    "exec_end",
                    attempt_id=live.attempt_id,
                    request_id=live.request_id,
                    session_id=live.session_id,
                    turn_uid=live.turn_uid,
                    character=live.character,
                    source="coordinator",
                    status=status,
                    reason=reason,
                    code=code,
                    request_digest=live.request.request_digest(),
                    **extras,
                )
            )
        except audit_module.AuditWriteError:
            # 审计自身失败不再递归写审计（§2.3.7）：保留真实结果 + latch。
            self.latch_up("audit_blocked", self.audit.path)
            return False
        except audit_module.AuditSchemaError:
            self._anomaly("terminal_lost", live)
            return False
        return True

    def _write_credential(self, live: _Live, credential: audit_module.TerminalCredential) -> bool:
        if live.record is None:
            record = audit_module.PhaseRecord(
                request_id=live.request_id,
                phase="approved",
                ts=_now_iso(),
                attempt_id=live.attempt_id,
                session_id=live.session_id,
                character=live.character,
                request_digest=live.request.request_digest(),
                turn_uid=live.turn_uid,
                recipe_id=live.request.recipe_id,
            )
        else:
            record = live.record
        try:
            updated = replace(record, terminal=credential)
            self.phases.write(updated)
        except audit_module.PhaseRecordError:
            # 记录不推进（停在 cleaning）：恢复按「无凭据」处理（§2.5.5）。
            self.latch_up("phase_record_failed", self.phases.root)
            return False
        live.record = updated
        return True

    def _dispose_sandbox(self, live: _Live) -> None:
        try:
            layout = env_module.sandbox_layout(self.config_dir, live.request_id)
        except env_module.EnvContractError:
            return
        if not env_module.dispose_sandbox(layout):
            self._anomaly("sandbox_cleanup_failed", live)

    def _close_record(self, live: _Live, *, settled_cleanly: bool) -> None:
        """⑤ `phase=done` + ⑥ 删 in-flight 文件；不成立就停在 ④（§2.3.7）。"""
        if not settled_cleanly or live.record is None:
            return
        try:
            record = live.record.advance("done")
            self.phases.write(record)
        except (audit_module.PhaseRecordError, audit_module.PhaseOrderError):
            self.latch_up("phase_record_failed", self.phases.root)
            return
        live.record = record
        self.phases.delete(live.request_id)

    def _settle(
        self,
        live: _Live | None,
        result: ExecResult,
        status: str,
        code: str,
        *,
        request_id: str | None,
        fingerprint: str | None = None,
        replayed_from: str | None = None,
    ) -> None:
        """发布终态：更新账本、结算预算、释放槽位、唤醒等待者（§2.3.5 / §1.6）。"""
        with self._lock:
            if live is not None:
                live.state = TERMINAL
                live.terminal = True
                live.result = result
                live.handle = None
                if live.started_mono is not None and live.exec_elapsed_s <= 0.0:
                    live.exec_elapsed_s = max(0.0, self._clock() - live.started_mono)
                if live.turn_uid == self._turn_uid:
                    # 运行中任务不因回合切换而迁移：预算只记它创建时的那个回合（T20）。
                    self._turn_exec_used_s += live.exec_elapsed_s
                self._cancel_intents.pop(request_id, None)
                self._live.pop(request_id, None)
                self._finished[request_id] = result
                while len(self._finished) > 64:  # 只为回执服务的有界快照，不做历史记录
                    self._finished.pop(next(iter(self._finished)))
            fingerprint = fingerprint if fingerprint is not None else (
                None if live is None else live.request.fingerprint
            )
            if fingerprint is not None:
                category = ledger_category(status, code)
                if status == "denied" and code == "request_stale":
                    # 「环境已变，不视为同一已决请求」：把 T5 的占位账本撤掉。
                    self._turn_ledger.pop(fingerprint, None)
                elif category is not None:
                    entry = self._turn_ledger.get(fingerprint)
                    if entry is None:
                        self._turn_ledger[fingerprint] = LedgerEntry(
                            category, request_id or ("" if replayed_from is None else replayed_from)
                        )
                    else:
                        self._turn_ledger[fingerprint] = LedgerEntry(category, entry.request_id)
            self._slot = None
            self._cond.notify_all()

    # ==================================================================
    # 崩溃恢复（§2.5.5）：规则 0 / 0.5 / 1 / 2 / 3 / 4 / 5
    # ==================================================================

    def recover(self) -> RecoveryReport:
        """启动时跑一次：扫 in-flight 记录 → 观察一次 → 三步判定 → 终态/凭据/done → 删记录。

        **恢复不读审计日志**（规则 0）：结论只依赖 per-request 阶段记录，因此日志轮转
        不影响任何判断。同一条记录在同一轮扫描里被命中两次只记
        `exec_anomaly(recovery_repeated)`。
        """
        with self._lock:
            if self._recovered:
                return RecoveryReport()
            self._recovered = True

        records, corrupt = self.phases.scan()
        replayed = inferred = disposed = not_disposed = quarantined = 0
        latches: list[str] = []
        seen: set[str] = set()

        for request_id in corrupt:
            outcome = self._recover_corrupt(request_id)
            if outcome == "failed":
                latches.append("recovery_write_failed")
            elif outcome == "quarantined":
                quarantined += 1

        for record in records:
            if record.request_id in seen:
                self._recover_anomaly("recovery_repeated", record)
                continue
            seen.add(record.request_id)
            kind, disposition = self._recover_record(record)
            if kind == "replayed":
                replayed += 1
            elif kind == "inferred":
                inferred += 1
            elif kind == "failed":
                latches.append("recovery_write_failed")
            if disposition is True:
                disposed += 1
            elif disposition is False:
                not_disposed += 1
                latches.append("recovery_cleanup_failed")

        # 残留替身目录的**确定性**清扫（§2.6.4）：没有 in-flight 记录对应就删。
        live_ids = {record.request_id for record in records if self.phases.exists(record.request_id)}
        swept = audit_module.sweep_orphan_sandboxes(self.config_dir, live_request_ids=live_ids)
        for name in swept:
            self._anomaly_sink("orphan_swept")
            self._append_recovery_anomaly("orphan_swept", name)

        return RecoveryReport(
            scanned=len(records) + len(corrupt),
            replayed=replayed,
            inferred=inferred,
            disposed=disposed,
            not_disposed=not_disposed,
            quarantined=quarantined,
            swept=len(swept),
            latches=tuple(dict.fromkeys(latches)),
        )

    # ---- 单条记录的处置 --------------------------------------------------

    def _recover_record(self, record: audit_module.PhaseRecord) -> tuple[str, bool | None]:
        """一条记录的完整处置，返回 `(终态输出种类, 能否删记录)`。

        两个维度**必须分开返回**：`kind` 回答「要不要追加终态」（replayed / inferred），
        `disposition` 回答「能不能写 done + 删记录」。合在一个返回值里就是 v0.7 那处
        「观察结论直接当删除依据」的错误。
        """
        disposition = self._dispose_residual(record)

        if record.terminal is not None:
            if not record.terminal.audit_written:
                # 规则 2(a)：凭据重放（reason 按 (status, code) 反查原族，**不写 recovered**）。
                if not self._replay_terminal(record):
                    return "failed", disposition
                if not self._mark_audit_written(record):
                    return "failed", disposition
            kind = "replayed"
        else:
            # 规则 2 的无凭据分支：按 phase 推断（reason 一律 recovered）。
            if not self._infer_terminal(record):
                return "failed", disposition
            kind = "inferred"

        # ④ 替身目录处置（尝试级：失败只记 sandbox_cleanup_failed，不阻塞 ⑤⑥）
        self._recover_dispose_sandbox(record)

        if not disposition:
            # 结论 = not_disposed：**保留记录 + latch**，下次重启重试（规则 4）。
            self.latch_up("recovery_cleanup_failed", self.phases.root)
            return kind, False

        # ⑤⑥：写 done（fsync）+ 删记录
        if not self._recover_finish(record):
            return "failed", disposition
        return kind, True

    def _dispose_residual(self, record: audit_module.PhaseRecord) -> bool:
        """规则 1 的三步：步 1 观察 → 步 2 独立证据覆盖 → 步 3 落 disposed/not_disposed。

        返回 True = `disposed`（可以写 done + 删记录），False = `not_disposed`。
        """
        if record.pid is None:
            # §2.4.4「不带 pid 的记录」：不进观察结果表、**不置 latch**，按与结果 2 相同的
            # 逻辑允许删记录，但记 orphan_present 作诊断（窗口乙的诚实边界）。
            self._recover_anomaly("orphan_present", record)
            return True

        try:
            observation = self._observer(
                int(record.pid),
                creation_time=record.process_creation_time,
                image_path=record.image_path,
            )
        except Exception:  # noqa: BLE001 - 观察失败不是「不存在」，保守按结果 3
            observation = observe_module.Observation(observe_module.OBSERVATION_UNKNOWN, "观察抛异常")

        # 步 1 只观察，不下结论；步 2 只覆盖「job_* 类 + 结果 3」这一支。
        if observation.result == observe_module.OBSERVATION_REUSED:
            self._recover_anomaly("orphan_present", record)
            return True
        if observation.result in (
            observe_module.OBSERVATION_MISSING,
            observe_module.OBSERVATION_TERMINATED,
        ):
            return True
        if observation.result == observe_module.OBSERVATION_UNKNOWN:
            if self._kernel_covered(record):
                # 上一宿主已退出 ⟹ Job 句柄已被内核全部关闭 ⟹ KILL_ON_JOB_CLOSE 对已入组
                # 成员必然生效（§0.3 的保证范围，不是对实现行为的推测）。覆盖**只在这一支**
                # 发生，且只在第 2 步——第 1 步就写死「结果 3 ⟹ 保留」会让它永远走不到。
                self._recover_anomaly("orphan_present", record)
                return True
            return False
        # 结果 4b：身份已确认但退出未被证明 → 与内核事实矛盾，覆盖永不适用。
        return False

    @staticmethod
    def _kernel_covered(record: audit_module.PhaseRecord) -> bool:
        """`job_*` 类的判定按**证据来源**：`cleanup_failed` 的这几个码只可能来自 J10–J12。"""
        terminal = record.terminal
        if terminal is None or terminal.status != "cleanup_failed":
            return False
        return terminal.code in audit_module.KERNEL_COVERED_CLEANUP_CODES

    # ---- 终态输出 --------------------------------------------------------

    def _replay_terminal(self, record: audit_module.PhaseRecord) -> bool:
        credential = record.terminal
        if credential is None:  # pragma: no cover - 调用点已判
            return False
        extra: dict[str, object] = {}
        if credential.original_stop_reason is not None:
            extra["original_stop_reason"] = credential.original_stop_reason
        if credential.original_exit_code is not None:
            extra["original_exit_code"] = credential.original_exit_code
        event = audit_module.build_event(
            "exec_end",
            source="recovery",
            reason=credential.reason,
            status=credential.status,
            code=credential.code,
            request_digest=record.request_digest,
            attempt_id=record.attempt_id,
            request_id=record.request_id,
            session_id=record.session_id,
            turn_uid=record.turn_uid,
            character=record.character,
            exit_code=credential.exit_code,
            duration_ms=credential.duration_ms,
            out_bytes=credential.out_bytes,
            err_bytes=credential.err_bytes,
            truncated=credential.truncated,
            phase=credential.phase,
            **extra,
        )
        return self._append_recovery_event(event)

    def _infer_terminal(self, record: audit_module.PhaseRecord) -> bool:
        """无凭据 → 按 phase 推断终态（`reason:"recovered"`，code 只取表内三个值）。"""
        phase = record.phase
        if phase == "done":
            self._recover_anomaly("terminal_lost", record)
        if phase == "approved":
            status, code = "failed_to_start", "crash_before_resume"
        else:
            status, code = "result_unknown", "crash_during_run"
        extra: dict[str, object] = {"phase": phase}
        if record.stop_reason is not None:
            extra["original_stop_reason"] = record.stop_reason
        event = audit_module.build_event(
            "exec_end",
            source="recovery",
            reason="recovered",
            status=status,
            code=code,
            request_digest=record.request_digest,
            attempt_id=record.attempt_id,
            request_id=record.request_id,
            session_id=record.session_id,
            turn_uid=record.turn_uid,
            character=record.character,
            exit_code=None,
            duration_ms=0,
            out_bytes=0,
            err_bytes=0,
            truncated=False,
            **extra,
        )
        if not self._append_recovery_event(event):
            return False
        credential = audit_module.TerminalCredential(
            status=status,
            code=code,
            exit_code=None,
            duration_ms=0,
            out_bytes=0,
            err_bytes=0,
            truncated=False,
            phase=phase,
            audit_written=True,
            original_stop_reason=record.stop_reason,
        )
        return self._write_recovery_record(replace(record, terminal=credential))

    def _recover_corrupt(self, request_id: str) -> str:
        """损坏/未知 phase 的记录：追加 `result_unknown/phase_corrupt` 再移进 corrupt 目录。"""
        event = audit_module.build_event(
            "exec_end",
            source="recovery",
            reason="recovered",
            status="result_unknown",
            code="phase_corrupt",
            request_id=request_id,
            attempt_id="",
            session_id="",
            turn_uid="",
            character="",
            request_digest=None,
            exit_code=None,
            duration_ms=0,
            out_bytes=0,
            err_bytes=0,
            truncated=False,
            phase="cleaning",
        )
        if not self._append_recovery_event(event):
            return "failed"
        target = self.phases.quarantine(request_id)
        return "quarantined" if target is not None else "failed"

    # ---- 恢复期的写 ------------------------------------------------------

    def _append_recovery_event(self, event: Mapping) -> bool:
        try:
            self.audit.append(event)
        except (audit_module.AuditWriteError, audit_module.AuditSchemaError):
            # 规则 4：保留记录 + latch，下次重启重试。**不许**删掉记录假装处理过。
            self.latch_up("recovery_write_failed", self.audit.path)
            return False
        return True

    def _append_recovery_anomaly(self, label: str, request_id: str | None) -> None:
        event = audit_module.build_event(
            "exec_anomaly",
            source="recovery",
            code=label,
            request_id=request_id,
            attempt_id="",
            session_id="",
            turn_uid="",
            character="",
            request_digest=None,
        )
        self._append_recovery_event(event)

    def _recover_anomaly(self, label: str, record: audit_module.PhaseRecord) -> None:
        self._anomaly_sink(label)
        self._append_recovery_anomaly(label, record.request_id)

    def _mark_audit_written(self, record: audit_module.PhaseRecord) -> bool:
        credential = record.terminal
        if credential is None:  # pragma: no cover - 调用点已判
            return False
        updated = replace(record, terminal=replace(credential, audit_written=True))
        return self._write_recovery_record(updated)

    def _write_recovery_record(self, record: audit_module.PhaseRecord) -> bool:
        try:
            self.phases.write(record)
        except audit_module.PhaseRecordError:
            self.latch_up("recovery_write_failed", self.phases.root)
            return False
        return True

    def _recover_finish(self, record: audit_module.PhaseRecord) -> bool:
        try:
            self.phases.write(record.advance("done"))
        except (audit_module.PhaseRecordError, audit_module.PhaseOrderError):
            self.latch_up("recovery_write_failed", self.phases.root)
            return False
        if not self.phases.delete(record.request_id):
            self.latch_up("recovery_write_failed", self.phases.root)
            return False
        return True

    def _recover_dispose_sandbox(self, record: audit_module.PhaseRecord) -> None:
        try:
            layout = env_module.sandbox_layout(self.config_dir, record.request_id)
        except env_module.EnvContractError:
            return
        if not env_module.dispose_sandbox(layout):
            self._recover_anomaly("sandbox_cleanup_failed", record)


# --------------------------------------------------------------------------
# 内部工具
# --------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _Context:
    attempt_id: str
    submission: Submission


def _envelope_kwargs(live: _Live | None) -> dict:
    if live is None:
        return {"attempt_id": "", "request_id": None, "session_id": "", "turn_uid": "", "character": ""}
    return {
        "attempt_id": live.attempt_id,
        "request_id": live.request_id,
        "session_id": live.session_id,
        "turn_uid": live.turn_uid,
        "character": live.character,
    }


def _request_event_fields(request) -> dict:
    """`exec_request` 的专属字段（§2.5.3 允许列表；全部来自不可变请求快照）。"""
    return {
        "recipe_id": request.recipe_id,
        "recipe_version": int(request.recipe_version),
        "policy_version": request.policy_version,
        "effective_tier": int(request.effective_tier),
        "tier_reasons": [[reason.code, reason.text] for reason in request.tier_reasons],
        "argv_digest": _digest({"argv": list(request.final_argv)}),
        "argv_display": [audit_module.redact_secret_like(token) for token in request.final_argv],
        "cwd": request.cwd,
        "cwd_role": request.cwd_role,
        "workspace_fingerprint": request.workspace_fingerprint,
        "workspace_gen": int(request.workspace_gen),
        "env_fingerprint": request.env_fingerprint,
        "env_semantic_fingerprint": request.env_semantic_fingerprint,
        "content_digests": [list(pair) for pair in request.content_digests],
        "dir_identity": request.dir_identity,
        "timeout_s": int(request.timeout_s),
        "output_budget": {
            "stdout_limit_bytes": request.output_budget.stdout_limit_bytes,
            "stderr_limit_bytes": request.output_budget.stderr_limit_bytes,
            "model_body_limit_bytes": request.output_budget.model_body_limit_bytes,
        },
        "fingerprint": request.fingerprint,
    }


def _digest(payload) -> str:
    from .policy import digest as policy_digest

    return policy_digest(payload)


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


def _synthetic_outcome(live: _Live, *, status: str, code: str):
    """协调器自己造一个终态（只用于「进程从未创建」的失败，等价于 J4 之前的收尾）。"""
    reason = audit_module.terminal_reason(status, code)
    return executor_module.ExecutionOutcome(
        request_id=live.request_id,
        status=status,
        reason=reason,
        code=code,
        exit_code=None,
        out_bytes=0,
        err_bytes=0,
        truncated=False,
        duration_ms=0,
        cleanup_ms=0,
        stop=_LAUNCH_STOP_REASON.get(code, "launch_failed"),
        job_clean=True,
        detail="协调器在原子段入口失败（进程未创建）",
    )
