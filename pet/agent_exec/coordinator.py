# -*- coding: utf-8 -*-
"""执行协调器：请求 / 确认 / 审计 / 预算 / 取消 / 启动的统一状态机（SPEC §2.3）。

本模块是 §2.3.2 迁移表 T1–T20 的**唯一落点**，每个方法/分支的 docstring 里标了它
实现的是哪一行。写代码时守住下面四条，缺一条都是协议破坏：

1. **状态只在协调器内迁移**（§2.3.2 标题）。所有迁移都发生在
   ``ExecCoordinator._lock`` 内；别的线程（输入线程、GUI「停止」）只**发布意图**
   （``request_cancel`` / ``cancel_turn`` / ``request_turn_supersede``），不写终态、不写审计。
   提交线程在确认等待与执行等待上是**阻塞**的，但它释放锁等待，所以不是「持锁阻塞」。
2. **锁序固定**：``WorkspaceGate._lock`` → ``ExecCoordinator._lock``（§2.3.6）。取消入口与
   新输入发布**只**取协调器锁；写工具**只**取 gate 锁——没有任何路径反向取锁，因此无死锁
   （回合切换里的 ``gate.reset_touched()`` 因此在协调器锁**外**调用）。
3. **提交临界区是唯一的取消/启动线性化点**（§2.3.3 第 9 步）：取消检查 → 最终检查 →
   阶段记录 ``launched`` fsync → ``ResumeThread`` 全程持有两把锁。``Resume`` 由
   :class:`pet.agent_exec.executor.LaunchHooks` 在锁内调用，所以「检查」与「Resume」
   之间不存在可插入的窗口（U11d 的两个卡点各验一次）；``_hook_commit`` 另做**持锁校验**
   与 **Resume 恰好一次**校验（接缝违约 = 零 Resume + ``failed_to_start/internal_error``）。
4. **终态只有一个出口**：:meth:`ExecCoordinator._emit_terminal`。收尾顺序固定为
   ① 进程清理（执行器已完成，``job_clean`` 表达结论）→ ② ``exec_end`` fsync →
   ③ 终态凭据写阶段记录 → ④ 删替身目录 → ⑤ ``phase=done`` → ⑥ 删 in-flight 文件
   （§2.3.7）。**①②③ 任一步失败或 ① 未证明完成 → 不写 ⑤、不删 ⑥**。
5. **终态出口幂等**（§2.3.1 / T19）：``_finish_outcome`` / ``_finish_denied`` 先做一次
   **认领**（``_claim_terminal``），重入只记 ``exec_anomaly(already_terminal)``、**不写第二条
   终态**。**消费前的拒绝出口**（``_finish_denied``）另走 :meth:`ExecCoordinator._claim_denied`：
   「授权是否已被消费 / 终态是否已被认领」与「认领本次拒绝」必须在**同一锁内**一次决定——
   拒绝与消费互斥，否则锁外重算失败的进入会抢走在途进入的终态与槽位。
6. **槽位按所有者释放**（T1）：``_Reservation`` 记 ``attempt_id``，只有它自己的终态路径能
   释放槽位——被 ``denied_busy`` 拒掉的第二个请求绝不能替别人交还单槽。
7. **fail-closed**（§2.5.6）：审计/阶段记录写失败一律 latch + 零执行（含「已批准但
   ``exec_approved{consumed}`` 写不出去」这一条）；latch 一旦置位，**已接纳但未启动**的请求
   在原子段入口与提交临界区两处都会被拦下，**正在运行**的任务按 T16 终止。
8. **审计值脱敏**（§2.5.3 / §2.5.4）：``argv_display`` / ``cwd`` / ``exe_identity`` 里的
   路径一律相对化到「工作区 / 配置目录 / 用户主目录」三个根之下，绝不落整条绝对路径
   （``C:\\Users\\<用户名>\\…`` 是最容易顺手写进日志的东西）。

「请求从哪来」不在这里：配方解析、路径校验、分级、环境构造、身份计算属于阶段四的
装配层，通过 :class:`RequestPort` 注入（`evaluate` → `build` → `verify` 三次调用，
分别对应闸门第 5 步、第 7 步 T2、提交前/临界区内的重算）。本模块因此只做状态机，
不碰 recipes/env/schema——它要能被几十条时序用例在无窗口、无网络的进程里跑。

**回合来源**（v3 §2.11-V1 的 v2 增补）：每个回合带 ``origin ∈ {user, scheduler}``
（默认 ``user``）。回合的「当前值 / 预算 / 指纹账本」按来源各自独立，因此
``request_turn_supersede()`` **只失效同来源的回合**——用户随手一句话不会撕掉待确认的
定时回合，新的定时 occurrence 也不会撕掉用户正在确认的请求。``user`` 来源的行为与
增补前逐位一致（来源缺省就是 ``user``，只有一个来源在用时看到的世界没有变化）。
"""

from __future__ import annotations

import contextlib
import os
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
    "ORIGINS",
    "ORIGIN_SCHEDULER",
    "ORIGIN_USER",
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
    "SCHEDULER_CONFIRM_BUDGET",
    "Submission",
    "TURN_EXEC_BUDGET_S",
    "WorkspaceGate",
    "confirm_budget_for",
    "exec_timeout_for",
    "ledger_category",
    "stop_event_for",
]

#: 回合来源（v3 §2.11-V1）：``user`` = 用户新输入建立的回合，``scheduler`` = 定时任务
#: 每次 occurrence 铸造的回合（没有用户输入）。**来源是回合的属性，不是请求的属性**：
#: 它决定「谁能失效谁」与「确认预算给几次」。词表定义在 ``audit``（审计要校验它），
#: 这里只做转发，避免两份真相。
ORIGIN_USER = audit_module.ORIGIN_USER
ORIGIN_SCHEDULER = audit_module.ORIGIN_SCHEDULER
ORIGINS = audit_module.ORIGINS

#: 确认预算（§2.3.5 常量）：按 T5 实际展示扣减，驳回与超时同样计数。
CONFIRM_BUDGET = 3
#: 定时回合的确认预算（v3 §2.11-V2）：一次 occurrence 一次申请，不累计、不跨 occurrence
#: 结转。给 3 只会让「点允许」变成肌肉记忆（v2 §1.4「确认 UI 永不记忆授权」在周期性
#: 动作上尤其要守住）。
SCHEDULER_CONFIRM_BUDGET = 1
#: 按来源取确认预算。未知来源按**用户档**处理这件事不可以发生——``Submission`` 在构造
#: 时就拒绝表外来源，所以这里的 ``KeyError`` 是编码错误的硬信号，不是运行期分支。
_CONFIRM_BUDGET_BY_ORIGIN = {ORIGIN_USER: CONFIRM_BUDGET, ORIGIN_SCHEDULER: SCHEDULER_CONFIRM_BUDGET}
#: 回合执行预算（§2.3.5 常量）：只累计**实际运行时间**，不含确认等待与清理。
#: 这是**默认**预算：单条配方声明的上限比它更长时按配方放宽（见 `exec_timeout_for`），
#: 因此抬一条 pytest 的 600 秒不需要把每条命令的刹车一起抬五倍。
TURN_EXEC_BUDGET_S = 120.0
#: 单次确认等待上限（T8）。
CONFIRM_TIMEOUT_S = 60.0
#: 来源行（v3 §2.11-B1）的长度上限：它是**一行说明**，不是第二个数据区。
SOURCE_NOTE_LIMIT = 400


def exec_timeout_for(request_timeout_s: float, used_s: float) -> float:
    """本次执行实际可用的超时（§2.3.3 第 3 步）。

    `min(配方上限, 回合预算 - 本回合已用)`，其中回合预算 = `max(TURN_EXEC_BUDGET_S, 配方上限)`：

    - 既有配方（上限 ≤ 120 秒）的结果与改动前**逐位相同**（`min(cap, 120 - used)`），
      所以这条放宽不改变任何现存命令的可用时间；
    - 只有 600 秒这类长配方会拿到它自己声明的预算，且仍然不能超过「本条配方的上限」；
    - 长任务跑完之后 `used` 已经把预算吃掉，后续请求照旧在入口被 `denied_budget` 挡住
      ——放宽的是**一条**命令的可用时间，不是回合的总量。
    """
    cap = float(request_timeout_s)
    budget = max(TURN_EXEC_BUDGET_S, cap)
    return min(cap, budget - max(0.0, float(used_s)))


def confirm_budget_for(origin: str) -> int:
    """该来源一个回合的确认预算（§2.3.5 + v3 §2.11-V2）。"""
    try:
        return _CONFIRM_BUDGET_BY_ORIGIN[origin]
    except KeyError:
        raise ValueError(f"未知的回合来源：{origin!r}") from None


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
    "app_exit": "cancelled_running",
    "timeout": "timeout",
    "output_limit": "output_limit",
    "internal_error": "internal_error",
}
#: 取消原因 → 未进入原子段时的拒绝码（§2.3.2 T10c：应用退出写 `denied/app_exit`，
#: 它不是「用户取消」，所以不能落成 `cancelled_before_start`）。
_CANCEL_DENIAL = {"app_exit": "app_exit"}
#: `_recheck` 可以原样落成 `denied/<code>` 的重算码（§2.7.4 的 denied 族）。
#: 其余重算码（`stale_at_commit` / `identity_changed` / `cwd_missing`）在 T9 路径上
#: 一律落 `denied/request_stale`。
_DENIED_RECHECK_CODES = frozenset({"request_stale", "session_closed", "policy_changed"})
#: 提交临界区里「已置 latch」的哨兵（不落审计）：T12b 的 code 集合是封闭的四个值，
#: 「执行功能在提交前被禁用」没有对应码，因此按**取消先赢**（零 Resume）落
#: `cancelled/cancelled_before_launch`，真实原因由 latch 自己表达。
_LATCH_AT_COMMIT = "<latch>"
#: 执行器的停止标签 → `(exec_stop.reason, exec_stop.code)`（§2.5.3 第一张表）。
#: `exited` 的 code（`ok` / `non_zero_exit`）要等退出码读出来，因此它在 `None` 这一档：
#: 进入 cleaning 时不写 `exec_stop`，由收尾路径在知道退出码之后补写。
_STOP_RECORD: dict[str, tuple[str, str | None]] = {
    "exited": ("exited", None),
    "timeout": ("timeout", "timeout"),
    "output_limit": ("output_limit", "output_limit"),
    "cancelled_running": ("cancelled", "cancelled_running"),
    "internal_error": ("internal_error", "internal_error"),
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
    """一次执行请求的**原始输入**（模型 tool_call 的参数包原样交给 `RequestPort`）。

    ``origin`` 是**回合来源**（v3 §2.11-V1）：默认 ``user``，定时任务铸造回合时显式传
    ``scheduler``。表外取值在这里就拒（``ValueError``），不允许它悄悄落成 user——来源
    决定「谁能失效谁的回合」，标错来源等于把定时回合当成用户回合撕掉。

    ``source_note`` 是**可信端给的来源行**（v3 §2.11-B1）：只有调度器一侧从
    `task.title + 原定时刻` 生成，模型的参数包里没有这个字段（`exec_tool` 不转发它）。
    它只进展示（`ConfirmPresentation.source_lines`），**不进** `request_digest`——授权
    仍然只绑定被执行的那份快照；也**不进**审计信封。只接受单行、有上限：来源行若能被
    拆成多段，就能假装成第二条来源或第二段提示。
    """

    turn_uid: str
    session_id: str = ""
    character: str = ""
    payload: object = None
    origin: str = ORIGIN_USER
    source_note: str = ""

    def __post_init__(self) -> None:
        if self.origin not in ORIGINS:
            raise ValueError(f"origin 不在 {list(ORIGINS)} 内：{self.origin!r}")
        note = self.source_note
        if type(note) is not str:
            raise TypeError("source_note 必须是 str")
        if "\n" in note or "\r" in note:
            raise ValueError("source_note 必须是单行（来源行不能拆成多段）")
        if len(note) > SOURCE_NOTE_LIMIT:
            raise ValueError(f"source_note 最多 {SOURCE_NOTE_LIMIT} 个字符")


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
      返回深不可变的 :class:`ExecutionRequest`。**它是有副作用的**（建替身）：在返回之前
      任何一步失败都允许已经建出目录，拒绝时抛 :class:`pet.agent_exec.schema.RequestRejected`
      即可——替身目录由协调器按 `request_id` 处置（`_dispose_sandbox_for`），不需要 port
      自己清（也不许指望它清）。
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

    写工具的锁内顺序**固定**（v0.5 修正，本条 v0.9 再修正一次）：① 规范化目标路径 →
    ② 检查保护根 → ③ 执行写入 → ④ 递增代次并记入触及集合。**①② 也在锁内**——把它们
    留在锁外会给出一个「检查通过、写入前目标被别的写者改成受保护路径」的窗口，而这两步
    就是「说不写就绝不碰」的全部依据。第 ①② 步失败 = 目标未被动过 + 旧代次；
    一旦进入第 ③ 步，**无论写入返回成功还是抛错**，第 ④ 步都在异常路径上执行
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
        #: 持锁标记：只有「经过 :meth:`hold` 的临界区」才记，供提交临界区做持锁校验。
        self._holder: int | None = None
        self._depth = 0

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

    def touched_paths_with_generation(self) -> tuple[tuple[str, int], ...]:
        """`(规范化真实路径, 递增代次)` 快照——升档历史要用代次判「是不是本回合写的」。"""
        with self._lock:
            return tuple((path, generation) for path, generation in self._touched.items())

    def set_anomaly_sink(self, sink: Callable[[str], None] | None) -> None:
        """装配层注入诊断出口（协调器自己创建 gate 时走构造函数，外部创建的走这里）。"""
        self._anomaly_sink = sink

    def is_protected(self, path: str) -> bool:
        target = _norm_path(path)
        return any(target == root or target.startswith(root + "\\") or target.startswith(root + "/")
                   for root in self._protected)

    # ---- 持锁标记（提交临界区的持锁校验用） -------------------------------

    @contextlib.contextmanager
    def hold(self):
        """在锁内跑一段临界区，并在锁内记下持锁线程（供 :meth:`is_held_by_current_thread`）。

        提交临界区（§2.3.3 第 9 步）必须「持两把锁」才能 Resume，而「持锁」这件事在
        `RLock` 上没有公开查询接口——所以这里自己记账。用普通 `with gate.lock` 拿锁的
        写工具不记（它们不需要这个校验），但锁本身是同一把。
        """
        with self._lock:
            self._holder = threading.get_ident()
            self._depth += 1
            try:
                yield
            finally:
                self._depth -= 1
                if self._depth <= 0:
                    self._depth = 0
                    self._holder = None

    def is_held_by_current_thread(self) -> bool:
        return self._holder == threading.get_ident() and self._depth > 0

    # ---- 写入 ------------------------------------------------------------

    def write(self, target: str, writer: Callable[[str], object]) -> object:
        """在 gate 锁内完成一次工作区写入；返回写入器的返回值。

        :raise ProtectedPathError: 目标命中保护根（**不动目标、不递增代次**）。
        """
        with self._lock:
            normalized = _norm_path(target)          # ① 规范化（锁内）
            if self.is_protected(normalized):        # ② 保护根（锁内）
                raise ProtectedPathError(f"目标落在保护根之下，拒绝写入：{normalized}")
            try:
                result = writer(target)              # ③ 写入
            except BaseException:                    # noqa: BLE001 - 可能碰过目标，代次必须失效
                self._bump_locked(normalized)
                self._note("write_failed_gen_bumped")
                raise
            self._bump_locked(normalized)            # ④ 代次 + 触及集合
            return result

    def _bump_locked(self, normalized: str) -> None:
        self._generation += 1
        self._touched[normalized] = self._generation

    def _note(self, label: str) -> None:
        """记一条诊断（调用方持 gate 锁；sink 只 append 一个标签，不写审计）。"""
        if self._anomaly_sink is not None:
            self._anomaly_sink(label)

    def bump_outside_write(self) -> int:
        """非写工具的代次变化入口（外部程序检测到身份变化时用；测试也用它构造代次）。"""
        with self._lock:
            self._generation += 1
            return self._generation

    def reset_touched(self) -> None:
        """清空「本回合触及路径集合」——回合切换时调用（§2.3.5 的回合隔离）。

        代次**不清**：代次是时序防护，跨回合继续生效。
        """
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
    #: 回合来源（v3 §2.11-V1）：取消/失效/预算/账本都按它归属到**各自的回合**。
    origin: str = ORIGIN_USER
    #: 可信端给的来源行（v3 §2.11-B1）：只进展示快照的 `source_lines`，不进 digest。
    source_note: str = ""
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
    #: 终态出口的认领标记（§2.3.1「最多一条终态」的实现手段）：先认领再写，重入只记
    #: `already_terminal`。与 `terminal` 分开：`terminal` 表示终态**已发布**。
    terminal_claimed: bool = False
    #: `exec_stop` 是否已在「进入 cleaning」那一刻写过（T14–T16 只记原因）。
    stop_recorded: bool = False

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


@dataclass
class _TurnState:
    """一个**来源**的当前回合状态（v3 §2.11-V1）。

    回合的「当前值 / 确认计数 / 执行累计 / 指纹账本」天然是一组，且都必须按来源隔离：
    按来源分开存之后，「用户新输入清空预算」这类动作只清它自己那一份，定时回合的
    计数与账本不受影响。``user`` 来源的这一份就是增补前的四个字段，逻辑逐位一致。
    """

    uid: str = ""
    confirm_used: int = 0
    exec_used_s: float = 0.0
    ledger: dict[str, "LedgerEntry"] = field(default_factory=dict)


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
        #: 审计脱敏用的「占位符 → 根」表（§2.5.3/§2.5.4）：工作区、配置目录、用户主目录。
        #: 用户主目录在这里读一次（`os.path.expanduser`，读 USERPROFILE），因此
        #: `audit.py` 保持纯逻辑、不碰进程环境。
        self._privacy_roots: tuple[tuple[str, str], ...] = _privacy_roots(
            self.workspace_root, self.config_dir
        )

        self._lock = threading.RLock()
        self._cond = threading.Condition(self._lock)
        self._slot: _Reservation | None = None
        self._live: dict[str, _Live] = {}
        self._cancel_intents: dict[str, _CancelIntent] = {}
        self._latch: ExecLatch | None = None

        # 回合（§2.3.5 + v3 §2.11-V1）：**按来源分开**的当前回合、两个预算与指纹账本。
        # `_turn_generation` 是进程级的回合代次（诊断用），`_superseded` / `_revoked`
        # 按 turn_uid 记（回合身份唯一，不需要再按来源分表）。
        self._turns: dict[str, _TurnState] = {origin: _TurnState() for origin in ORIGINS}
        self._turn_generation = 0
        self._superseded: set[str] = set()
        self._revoked: set[str] = set()
        #: 被明确撤销的回合（`cancel_turn`）：按 `(origin, turn_uid)` **成对**记。与
        #: `_superseded` 分开是因为撤销一个回合只许影响那一个回合——同一 turn_uid 落在另一个
        #: 来源上（调度器 occurrence / 别的窗口）不是"同一个回合"，不许被牵连。
        self._cancelled: set[tuple[str, str]] = set()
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
        """**用户来源**的当前回合（v2 既有出口；多来源请用 :meth:`turn_uid_of`）。"""
        return self._turns[ORIGIN_USER].uid

    def turn_uid_of(self, origin: str) -> str:
        """某个来源的当前回合（v3 §2.11-V1：两个来源各自有独立的当前回合）。"""
        with self._lock:
            return self._turns[self._turn_state_of(origin)].uid

    def origin_of(self, turn_uid: str) -> str | None:
        """回合身份 → 来源（对账与诊断用；不认识这个 turn_uid 时返回 ``None``）。"""
        with self._lock:
            for origin, state in self._turns.items():
                if turn_uid and turn_uid == state.uid:
                    return origin
            return None

    def state_of(self, request_id: str) -> str | None:
        with self._lock:
            live = self._live.get(request_id)
            return None if live is None else live.state

    def ledger_snapshot(self, *, origin: str = ORIGIN_USER) -> dict[str, LedgerEntry]:
        with self._lock:
            return dict(self._turns[self._turn_state_of(origin)].ledger)

    def budget_snapshot(self, *, origin: str = ORIGIN_USER) -> tuple[int, float]:
        with self._lock:
            state = self._turns[self._turn_state_of(origin)]
            return state.confirm_used, state.exec_used_s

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

    def in_flight_of_origin(self, origin: str) -> tuple[tuple[str, str, str], ...]:
        """按**来源**取在途请求的 `(request_id, state, turn_uid)` 快照（只读）。

        定时任务（v3 §2.11-V3）需要在"确认等待中"就能拿到 `request_id` 才能撤回：
        `submit()` 要到终态才返回，等它回来已经晚了。这里返回的是**观测**，不改变任何
        状态，也不写审计；调用方按自己的 `turn_uid` 精确挑那一条，不按"最新一条"猜
        （猜错就是把别人的确认框撤掉）。表外来源 → `ValueError`（与 `turn_uid_of` 同规）。
        """
        with self._lock:
            self._turn_state_of(origin)
            return tuple(
                (request_id, live.state, live.turn_uid)
                for request_id, live in self._live.items()
                if live.origin == origin and live.state != TERMINAL
            )

    def in_flight(self) -> tuple[tuple[str, str], ...]:
        """在途请求的 `(request_id, state)` 快照（只读）。

        装配层需要它做 T10c（应用退出）与会话关闭的编排：那些入口要遍历在途请求逐个
        调 `request_cancel(...)`，而**终态仍只由协调器产生**——这里只是把「有谁在飞」
        交出去，不改变任何状态。
        """
        with self._lock:
            return tuple(
                (request_id, live.state)
                for request_id, live in self._live.items()
                if live.state != TERMINAL
            )

    # ==================================================================
    # latch（§2.5.6）
    # ==================================================================

    def latch_up(self, reason: str, path: str = "") -> ExecLatch:
        """置 latch：进程内粘滞，只有「重启 + 用户重新确认启用」能清（§2.5.6）。

        置位是**一次性状态翻转**，它有两个后效，缺一个就是 §2.5.6 没落地：

        1. **已接纳未启动的请求**：``_early_gate``（新请求）、``_atomic_and_settle`` 入口
           与提交临界区三处都会看见 latch 并拦下——最后一道在 ``_final_check`` 里，
           所以「批准之后、Resume 之前才被禁用」也是零 ``Resume``。
        2. **正在运行的任务按 T16 终止**：这里发布取消意图（只发布，不写终态——终态仍
           只由协调器线程的收尾路径产生）。只在**翻转那一次**发布；重复置位不改停止
           原因（§2.3.4「cleaning 里的重复取消只记 anomaly」）。
        """
        with self._lock:
            flipped = self._latch is None
            if flipped:
                stamp = time.strftime("%Y-%m-%dT%H:%M:%S%z")
                self._latch = ExecLatch(reason=reason, path=path or self.config_dir, ts=stamp)
            latch = self._latch
            running = (
                tuple(
                    live.request_id
                    for live in self._live.values()
                    if live.state in (STARTING, RUNNING)
                )
                if flipped
                else ()
            )
        for request_id in running:
            try:
                # 「会话关闭/应用退出」同一族：运行中任务按 T16 终止（归并出
                # `cancelled/cancelled_running`），不是悄悄让它跑完。
                self.request_cancel(request_id, "cancelled")
            except BaseException:  # noqa: BLE001 - latch 本身就在错误路径上，不许再抛
                continue
        return latch

    def _anomaly_sink(self, label: str) -> None:
        with self._lock:
            self._anomalies.append(label)

    def _anomaly(
        self,
        label: str,
        live: _Live | None = None,
        *,
        digest: str | None = None,
        request_id: str | None = None,
    ) -> None:
        """记一条 `exec_anomaly`（诊断事件；不改变状态、不计终态）。

        `request_id` 只在没有 `_Live` 时用（例如 `build` 半途失败后的替身处置）：诊断
        行仍要说清是哪个请求留下的垃圾。
        """
        self._anomaly_sink(label)
        envelope = _envelope_kwargs(live)
        if live is None and request_id is not None:
            envelope["request_id"] = request_id
        event = audit_module.build_event(
            "exec_anomaly",
            source="coordinator",
            code=label,
            request_digest=digest,
            **envelope,
        )
        try:
            self.audit.append(event)
        except audit_module.AuditWriteError:
            self.latch_up("audit_blocked", self.audit.path)

    # ==================================================================
    # 回合管理（§2.3.5）
    # ==================================================================

    def request_turn_supersede(self, new_turn_uid: str, *, origin: str = ORIGIN_USER) -> tuple[str, ...]:
        """发布一个**新回合**（T9b 的发布点）：用户新输入（``origin="user"``）或定时任务
        的一次 occurrence（``origin="scheduler"``，v3 §2.11-V1）。

        **只做快速发布**：递增回合代次、把**同来源**的旧 `turn_uid` 放进失效集合、清空
        **该来源**的两个预算与指纹账本，并把当时的 `pending_confirm` /
        `approved_not_started` 记进待失效列表。**不写终态、不写审计**——终态仍只由
        协调器产生（§2.3.5 第 2 步）。

        **只失效同来源的回合**（v3 §2.11-V1）：用户随手打一句话不许撕掉待确认的定时
        回合，反过来也一样。实现上是两条独立事实：① 只把同来源的旧 uid 记进失效集合、
        只重置同来源的预算/账本；② 待失效列表按 `live.origin` 过滤——跨来源的确认框
        连 dismiss 都不发（那条 dismiss 就是「撕掉」本身）。

        它仍然要取协调器锁，而锁可能正被提交临界区的 fsync 占用，所以「发布何时可见」
        没有硬上界；准确口径是：**发布先获锁 → 提交临界区第 9b 步必然看见失效
        （T12b，零 Resume）；提交先获锁 → 已过 9d，按 T20 保留运行中任务**。

        锁外只做一件事：给待失效的确认框发 **dismiss**（`broker.close`）。这不是状态转换，
        而是「叫醒正在等用户点击的协调器线程」——GUI 适配器内部用 queued signal 把它送回
        自己的线程，所以它不违反「GUI 只在 GUI 线程操作」。不叫醒的话，T9b 就得等用户
        真的点一下才有机会执行，那是缺陷不是设计。

        返回需要关闭确认框的 request_id 列表（只有**同来源**的）。
        """
        if not new_turn_uid:
            raise ValueError("new_turn_uid 不得为空")
        self._turn_state_of(origin)  # 表外来源在这里就炸（来源标错 = 回合归属标错）
        with self._lock:
            state = self._turns[origin]
            old = state.uid
            self._turn_generation += 1
            if old:
                self._superseded.add(old)
            state.uid = str(new_turn_uid)
            state.confirm_used = 0
            state.exec_used_s = 0.0
            state.ledger.clear()
            affected = tuple(
                live.request_id
                for live in self._live.values()
                if live.origin == origin and live.state in (PENDING_CONFIRM, APPROVED_NOT_STARTED)
            )
            running = tuple(
                live.request_id
                for live in self._live.values()
                if live.origin == origin and live.state in (STARTING, RUNNING, CLEANING)
            )
        for request_id in affected:
            self.broker.close(request_id, "superseded")
        # 回合隔离的另一半：本回合触及路径集合同步清空（§2.3.5）。**在协调器锁外**做——
        # 锁序固定为 gate → coordinator，反向取锁就是死锁来源（§2.3.6）。触及集合是
        # 「升档历史」的共享输入（不参与回合有效性），因此它保持进程级、不分来源。
        self._gate.reset_touched()
        for request_id in running:
            # T20：运行中/清理中不迁移、不终止，只留诊断（新回合的请求会 denied_busy）。
            self._anomaly("turn_switched_while_running", self._live.get(request_id))
        return affected

    def _turn_state_of(self, origin: str) -> str:
        """表外来源 → ``ValueError``（fail-closed：不许静默按 user 处理）。"""
        if origin not in self._turns:
            raise ValueError(f"未知的回合来源：{origin!r}")
        return origin

    def _turn_valid(self, turn_uid: str, origin: str = ORIGIN_USER) -> bool:
        """回合有效性（调用方持锁）：必须是**该来源**的当前回合，且不在失效/撤销集合里。

        两个集合的检查都放在"就地接管"之前：被撤销的回合（:meth:`cancel_turn`）在任何时点
        都不许借"该来源还没有当前回合"重新变成当前回合，否则停止之后一条迟到的提交就能
        走完闸门。撤销集合按 `(origin, turn_uid)` 成对判定——撤销的只是那一个回合。
        """
        if not turn_uid:
            return False
        state = self._turns[self._turn_state_of(origin)]
        if turn_uid in self._superseded or (origin, turn_uid) in self._cancelled:
            return False
        if not state.uid:
            state.uid = turn_uid  # 第一个回合就地接管（每个来源各自接管自己的第一个）
            return True
        return turn_uid == state.uid

    # ==================================================================
    # 取消入口（§2.3.4）
    # ==================================================================

    def request_cancel(self, request_id: str, reason: str = "cancelled") -> CancelAck:
        """统一取消入口。**锁内只做一次字典写入**（无 I/O、无 fsync），然后唤醒执行器。

        回执分两阶段：本方法返回的是**即时接纳回执**（意图已记录）；异步终态由
        :class:`ExecResult` 在提交线程里返回。`accepted=False` 时附带当前终态快照。

        `reason` 的取值是封闭集合，其中 ``"app_exit"`` 是 T10c 的入口（应用退出）：

        - 未进入原子段（`pending_confirm` / `approved_not_started`）→
          `denied/app_exit`（**不是** `cancelled_before_start`：T10c 与 T10a/b 的码不同，
          「应用退出」也不能被当成用户取消记进账本）；
        - 已进入原子段（`starting` / `running`）→ 按 T16 的取消族处理
          （`cancelled/cancelled_before_launch` 或 `cancelled/cancelled_running`），
          因为 `exec_stop` 的停止原因族里没有 `app_exit` 这一项（§2.5.3）。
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

    def cancel_turn(
        self,
        turn_uid: str,
        origin: str = ORIGIN_USER,
        *,
        reason: str = "cancelled",
    ) -> tuple[str, ...]:
        """按**目标回合**撤销：同一把锁内先永久拒该回合的新提交，再登记取消意图（§2.3.4 增补）。

        与 :meth:`request_turn_supersede` 的分工是"撤销一个回合" vs "换一个新回合"，两者
        不可互相代替：

        - 这里**不改任何来源的当前回合**，因此别的窗口/定时回合的确认框与提交一条都不受
          影响。用"切换 user 来源的当前回合"来代替撤销，等于替别的窗口作废了回合（它的
          待确认请求会被 dismiss，它之后的提交会被 `turn_superseded` 硬拒）；
        - 「拒新提交」与「登记取消意图」在**同一把锁内**完成，所以两步之间没有可插入的
          窗口：那一刻还没登记进 ``_live`` 的提交（正卡在 `evaluate`/`build` 里）随后进入
          ``_live`` 时，会在 T9b 的复查里看见"回合已失效"（`turn_superseded`，零执行）；
        - 已经在跑的任务不会因为 T20（"运行中不因回合切换而迁移/终止"）被放过——那条结论
          只描述**切换回合**的语义，本方法是"用户明确要求停这一个回合"。

        只发布意图：终态、审计、账本、预算仍由请求自己的收尾路径产生。`CLEANING` 与已收尾
        的不重复取消，已经登记过意图的也不覆盖（首个原因优先：`app_exit` 不会被降级成
        `cancelled`）。`reason` 与 `request_cancel` 同一套封闭集合。

        返回本次**新登记**意图的 request_id（回执与诊断用，不代表终态）。`turn_uid` 为空
        时返回空元组——认不出回合就不取消，宁可让用户再点一次停止。
        """
        wanted = str(turn_uid or "")
        if not wanted:
            return ()
        if reason not in _EXECUTOR_STOP:
            raise ValueError(f"未知的取消原因族：{reason!r}")
        self._turn_state_of(origin)  # 表外来源在这里就炸（来源标错 = 回合归属标错）
        with self._lock:
            # ① 永久拒绝该回合的新提交：撤销集合按 `(origin, turn_uid)` 成对记，`_turn_valid`
            #    在闸门第 2 步、T9b 复查、原子段入口与提交临界区四处都看它。
            self._cancelled.add((origin, wanted))
            stamp = self._clock()
            notify: list[tuple[str, bool, object | None]] = []
            for request_id, live in self._live.items():
                # ② 只认领自己能认领的那一条：按 `(origin, turn_uid)` 精确匹配。
                if live.origin != origin or live.turn_uid != wanted:
                    continue
                if live.state in (CLEANING, TERMINAL) or request_id in self._cancel_intents:
                    continue
                self._cancel_intents[request_id] = _CancelIntent(reason, stamp)
                notify.append((
                    request_id,
                    live.state in (PENDING_CONFIRM, APPROVED_NOT_STARTED),
                    live.handle if live.state == RUNNING else None,
                ))
        # 锁外：关闭确认框（GUI 适配器可能是 queued signal）、唤醒执行器（执行器自己无 I/O）。
        for request_id, needs_close, handle in notify:
            if needs_close:
                self.broker.close(request_id, reason)
            if handle is not None:
                handle.cancel(_EXECUTOR_STOP[reason])
        return tuple(request_id for request_id, _close, _handle in notify)

    def _cancel_intent(self, request_id: str) -> _CancelIntent | None:
        with self._lock:
            return self._cancel_intents.get(request_id)

    def _cancel_denial_code(self, intent: _CancelIntent) -> str:
        """未进入原子段的取消 → 拒绝码（T11a / T10c）。"""
        return _CANCEL_DENIAL.get(intent.reason, "cancelled_before_start")

    # ==================================================================
    # 提交（T1–T11）
    # ==================================================================

    def submit(self, submission: Submission) -> ExecResult:
        """模型一次 `exec_shell` 调用的完整处理：闸门 → 确认 → 原子段 → 收尾。

        外层兜住一切异常：**执行类调用不许向工具层抛出**（§2.5.1 末段：handler 按状态
        全包异常，否则外层异常分支又是一次潜在审计旁路），并且按 §2.3.7 的异常分派表
        决定写 `exec_denied` 还是走收尾。

        `attempt_id` 在**进入闸门之前**生成并一路带着（`_Context`）：它是单槽的所有权凭据
        （`_Reservation.attempt_id`），异常分派也必须拿同一个 id 才能只释放自己占的槽。
        """
        context = _Context(attempt_id=uuid.uuid4().hex, submission=submission)
        try:
            return self._submit(context)
        except BaseException as exc:  # noqa: BLE001 - 执行边界：任何异常都要落成终态
            return self._dispatch_exception(context, exc)

    def _dispatch_exception(self, context: _Context, exc: BaseException) -> ExecResult:
        """§2.3.7 的异常分派：未进原子段 → `denied/internal_error`；已进 → 收尾出终态。

        **按 `attempt_id` 认自己的 live，不按 `turn_uid`**（T1 的所有权口径）：同一回合
        里可以同时有别的在途请求。按回合找会找到别人的 `_Live`——例如 A 待确认时 B 被
        `denied_busy` 拒掉、异常恰好发生在 B 的拒绝审计上，分派就会拿 A 的 live 替 A 写
        终态、删 A 的 live、交还 A 的槽位，而 A 连批准都还没拿到。`attempt_id` 是这次
        提交自己的身份（与 `_Reservation.attempt_id` 同一个值），只可能匹配到自己那条。
        """
        with self._lock:
            live = next(
                (item for item in self._live.values() if item.attempt_id == context.attempt_id),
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

    def _submit(self, context: "_Context") -> ExecResult:
        submission = context.submission
        attempt_id = context.attempt_id

        # ---- 闸门第 1–4 步（T1） --------------------------------------
        failure = self._early_gate(submission, attempt_id)
        if failure is not None:
            return self._finish_denied(context, None, failure)

        # ---- 闸门第 5 步：schema / 路径 / 配方 / 分级（锁外，可能碰文件系统） ----
        try:
            candidate = self.port.evaluate(submission)
        except RequestRejected as exc:
            return self._finish_denied(context, None, exc.code, detail=exc.detail)
        except Exception as exc:  # noqa: BLE001 - 未进原子段的未预期异常
            return self._finish_denied(context, None, "internal_error",
                                       detail=f"{type(exc).__name__}: {exc}")

        # ---- 闸门第 6 步：指纹账本（候选指纹，此时还没有 request_id） --------
        duplicate = self._ledger_hit(submission.origin, candidate.fingerprint)
        if duplicate is not None:
            return self._finish_denied(
                context,
                None,
                "duplicate_request",
                fingerprint=candidate.fingerprint,
                replayed_from=duplicate.request_id,
            )

        # ---- 闸门第 7 步：T2 构造请求 ---------------------------------
        # `build` 的**事务契约**：它可能已经建出替身目录才失败（建目录 → 算身份 →
        # 算 digest 的中间任何一步都可能拒绝）。协调器不指望 port 自己收拾——拒绝路径
        # 一律按 `request_id` 处置替身（`_dispose_sandbox_for`），因为「拒绝 ≠ 可以留
        # 垃圾」与 T2 之后的每一条拒绝路径同一口径（§2.3.7 ④）。
        request_id = uuid.uuid4().hex
        try:
            request = self.port.build(candidate, request_id)
        except RequestRejected as exc:
            self._dispose_sandbox_for(request_id)
            return self._finish_denied(context, None, exc.code, detail=exc.detail)
        except Exception as exc:  # noqa: BLE001
            self._dispose_sandbox_for(request_id)
            return self._finish_denied(context, None, "internal_error",
                                       detail=f"{type(exc).__name__}: {exc}")

        live = _Live(
            request=request,
            attempt_id=attempt_id,
            session_id=submission.session_id,
            character=submission.character,
            turn_uid=submission.turn_uid,
            origin=submission.origin,
            source_note=submission.source_note,
        )
        with self._lock:
            self._live[request_id] = live

        # ---- T9b 窗口甲：`evaluate` / `build` 期间到达的新输入或取消 ----------
        # 闸门第 2 步看的是「进入这次调用时」的回合；第 5、7 步（schema/路径/建替身/算
        # 身份）是锁外慢操作，跑完可能已经是旧回合了。这里不复查就会出现「旧回合的确认框
        # 在新回合里弹出来」——用户的点击会被当成新回合的授权。拒绝用 `live` 走
        # `_finish_denied`，于是替身目录在本路径上同样被处置（§2.3.7 ④）。
        late = self._turn_still_current(live)
        if late is not None:
            return self._finish_denied(context, live, late)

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
                    origin=submission.origin,
                    character=submission.character,
                    source="coordinator",
                    request_digest=digest,
                    **self._request_event_fields(request),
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
            # 未批准：终态已定（T6/T7/T8/T9b/取消/T10a–c/broker 违约）
            code, extra = denial
            return self._finish_denied(context, live, code, **extra)

        # ---- T9 之后的 stale 重算（§2.3.3 第 2 步的确认侧） -----------
        # T10a：代次/身份/digest 变了 → `denied/request_stale`（撤账本）；
        # T10b：会话切换 / 策略代次变化 → `denied/session_closed` \| `denied/policy_changed`。
        stale = self._recheck(request, live)
        if stale is not None:
            return self._finish_denied(context, live, self._recheck_denial_code(stale), detail=stale)

        # ---- T11–T17：原子段 + 收尾 -----------------------------------
        return self._atomic_and_settle(context, live)

    # ---- 闸门 -----------------------------------------------------------

    def _early_gate(self, submission: Submission, owner_attempt_id: str) -> str | None:
        """闸门第 1–4 步（顺序不得重排，§2.3.5）。返回拒绝码或 `None`。

        通过时**占槽**（连续口径：从被接纳到收尾完成始终占槽），并存下发起者自己的
        `attempt_id`：槽位只归它，别的请求的终态路径不许替它交还（T1 的 `denied_busy`
        曾经把别人正在进行的请求的槽位释放掉，后面的请求就能越过单槽互斥）。
        """
        with self._lock:
            if self._latch is not None:
                return "denied_exec_disabled"
            if not self._turn_valid(submission.turn_uid, submission.origin):
                return "turn_superseded"
            if submission.turn_uid in self._revoked:
                # T7 之后：本回合后续执行请求在这里就被挡掉，不进 schema、不弹窗、不扣预算。
                return "turn_revoked_after_denial"
            if self._slot is not None:
                return "denied_busy"
            turn = self._turns[submission.origin]
            # 预算按来源取（v3 §2.11-V2：定时回合 1 次，用户回合 3 次）。
            if turn.confirm_used >= confirm_budget_for(submission.origin):
                return "denied_budget"
            if TURN_EXEC_BUDGET_S - turn.exec_used_s < 1.0:
                return "denied_budget"
            self._slot = _Reservation(attempt_id=owner_attempt_id, since=self._clock())
            return None

    def _release_slot_locked(self, owner_attempt_id: str | None) -> None:
        """按所有权释放单槽（调用方持锁）：只有槽位登记者自己能放（`None` = 无条件）。"""
        slot = self._slot
        if slot is None:
            return
        if owner_attempt_id is not None and slot.attempt_id != owner_attempt_id:
            # T1：被 `denied_busy` 拒掉的请求**不是**槽的主人，不许交还别人的槽。
            return
        self._slot = None
        self._cond.notify_all()

    def _turn_still_current(self, live: _Live) -> str | None:
        """T9b 窗口甲 / T11a 收尾窗口：返回拒绝码或 `None`（调用方持锁内不做 I/O）。

        取消意图优先于回合失效：取消是「用户/应用明确要求停」，比「回合过期」更强。
        """
        with self._lock:
            intent = self._cancel_intents.get(live.request_id)
            if intent is not None:
                return self._cancel_denial_code(intent)
            if not self._turn_valid(live.turn_uid, live.origin):
                return "turn_superseded"
            return None

    @staticmethod
    def _recheck_denial_code(code: str) -> str:
        """重算失败码 → 未进入原子段的拒绝码（§2.7.4 的 denied 族）。"""
        return code if code in _DENIED_RECHECK_CODES else "request_stale"

    def _ledger_hit(self, origin: str, fingerprint: str) -> LedgerEntry | None:
        """闸门第 6 步（T3/T4/T4b）：命中账本且类别不是 `execution_failed` → 拒绝。

        `execution_failed` 放行（T4b：零执行过、授权已消费 → 允许重新申请）；
        latch 置位时第 1 步已经拦住，轮不到这里。账本按**来源的回合**隔离，新回合清空。
        """
        with self._lock:
            entry = self._turns[self._turn_state_of(origin)].ledger.get(fingerprint)
            if entry is None:
                return None
            if entry.category in (LEDGER_EXECUTION_FAILED,):
                return None
            return entry

    # ---- 确认 -----------------------------------------------------------

    def _ask_confirmation(self, live: _Live, digest: str) -> confirm_module.ConfirmDecision | None:
        """T5–T9b：展示确认框、等决定。：return None 表示 T5 的审计写失败（已处置）。

        `on_shown` **立刻做完 T5 的全部记账**（扣预算 + 账本 + `exec_request{shown}` fsync）：
        T5 的语义是「展示即计数」，把它推迟到作答之后有两个后果——(a) 用户在框上停留
        多久、答复以什么顺序到达，都会改变预算被扣的时机；(b) 若 `ask()` 因为 abort
        路径没回来（例如确认框被销毁而回执丢失），T5 就永久丢了。fsync 在 `on_shown`
        里发生，所以它必须在**协调器线程**上执行（§2.5.7 禁止 GUI 线程写审计；契约写在
        :class:`pet.agent_exec.confirm.ConfirmBroker`）。

        超时（T8）从**实际展示**起算：窗口对象由 broker 在展示那一刻 `start()`，协调器
        读同一份对象做迟到判定——不是从「准备展示」起算（那会把排队时间算进用户预算）。
        """
        presentation = self._presentation(live)
        window = confirm_module.ConfirmDeadline(CONFIRM_TIMEOUT_S)
        shown = {"ok": True}

        def on_shown() -> None:
            if not self._note_shown(live, digest):
                shown["ok"] = False

        decision = self.broker.ask(
            presentation, request_digest=digest, window=window, on_shown=on_shown
        )
        if not shown["ok"]:
            return None

        # 迟到决定丢弃（T8）：即使 broker 说 allow，过了展示起算的 deadline 也按 expired。
        if decision.decision == confirm_module.DECISION_ALLOW and window.expired(self._clock()):
            decision = confirm_module.ConfirmDecision(
                decision.request_id, confirm_module.DECISION_EXPIRED, decision.request_digest
            )
        return decision

    def _note_shown(self, live: _Live, digest: str) -> bool:
        """T5：扣确认预算（1/N）+ 账本标记已展示 + `exec_request{shown}`。失败返回 False。

        **扣在哪个回合**按展示时的回合归属：确认框展示之后才被新输入取代的请求，它那次
        展示属于**旧回合**（旧回合的计数已经被清掉了），不许记到新回合头上。归属要到
        「同来源的当前回合」这一层（v3 §2.11-V1：两个来源的回合互不影响）。
        """
        with self._lock:
            turn = self._turns[live.origin]
            current = live.turn_uid == turn.uid and live.turn_uid not in self._superseded
            if current:
                turn.confirm_used += 1
                fingerprint = live.request.fingerprint
                if fingerprint not in turn.ledger:
                    turn.ledger[fingerprint] = LedgerEntry(LEDGER_SHOWN, live.request_id)
            live.shown = True
        try:
            self.audit.append(
                audit_module.build_event(
                    "exec_request",
                    attempt_id=live.attempt_id,
                    request_id=live.request_id,
                    session_id=live.session_id,
                    turn_uid=live.turn_uid,
                    origin=live.origin,
                    character=live.character,
                    source="confirm",
                    request_digest=digest,
                    **self._request_event_fields(live.request),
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
        """按迁移表落状态。批准返回 ``None``；否则返回 `(code, 额外字段)`。

        **回执必须先验身再用**：批准是一次性授权的交出点，broker 交回的两项都要与当前
        请求对得上——`request_id` 必须是这一个请求，`request_digest` 必须是**它展示给
        用户的那份快照**的摘要。错 id（串框）或错 digest（点了另一个快照的「允许」）
        被当成有效批准，就等于把授权绑到了另一份快照上；因此这里一律拒绝，并写
        `exec_anomaly(decision_mismatch)`。错 id 连「拒绝」都不能算——它说的不是这个
        请求，所以既不撤回合、也不写账本（落 `denied/internal_error`，零执行）。
        """
        mismatch = None
        if decision.request_id != live.request_id:
            mismatch = f"回执的 request_id 不是本请求：{decision.request_id!r}"
        elif decision.decision == confirm_module.DECISION_ALLOW:
            expected = live.request.request_digest()
            if decision.request_digest != expected:
                mismatch = "回执的 request_digest 与展示的快照不一致"
        if mismatch is not None:
            self._anomaly("decision_mismatch", live)
            return "internal_error", {"detail": mismatch}

        with self._lock:
            # 失效优先于用户决定：新输入（T9b）与取消意图都在这里生效。失效只看**同来源**
            # 的当前回合（v3 §2.11-V1）——用户新回合不许把定时回合的批准判成过期。
            if not self._turn_valid(live.turn_uid, live.origin):
                return "turn_superseded", {}
            intent = self._cancel_intents.get(live.request_id)
            if intent is not None:
                return self._cancel_denial_code(intent), {}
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
                    origin=live.origin,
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

    def _request_event_fields(self, request) -> dict:
        """审计用的请求字段（路径已脱敏；见模块级 `_request_event_fields`）。"""
        return _request_event_fields(request, self._privacy_roots)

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
            # 来源行只由可信端（调度器）在 `Submission` 上给出；用户回合为空，
            # 模型的参数包也进不来这一层（`exec_tool` 只转发 recipe/params）。
            source_lines=(live.source_note,) if live.source_note else (),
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
        # ---- 归属先于一切：二次进入不许碰第一次的终态、槽位与 exec_end ----
        # `live.consumed` 必须在**前置拒绝之前**查。反过来的话（本实现上一版），一次
        # 取消 / latch / 回合切换发生在第一次进入已消费授权之后，第二次进入会先看见
        # 前置拒绝码，于是抢到终态认领、写出 `denied/cancelled_before_start`、提前交还
        # 槽位；等第一次真的收尾时 `_claim_terminal` 已经认领过了——**`exec_end` 丢掉**，
        # 而槽位在任务还在跑的时候就被放走（单槽互斥失效）。
        # 授权已被消费 = 第一次进入正在或已经走完它的原子段，它拥有终态与收尾。
        # 终态已被认领（`terminal_claimed` 而授权还没消费）= 另一个进入的重算/预算拒绝
        # 已经锁内认领了出口，本进入同样不拥有它（详见 `_claim_denied`）。
        with self._lock:
            if live.consumed or live.terminal_claimed:
                # T19：二次进入原子段。**不写任何终态**（第一次进入的那条路径负责写），
                # 只记 `already_consumed` / `already_terminal` 并返回既有结果/占位结果。
                self._anomaly("already_consumed" if live.consumed else "already_terminal", live)
                return live.result or _in_progress_result(live)
            # ---- T11a：原子段入口的前置检查（零执行、授权未消费） ----
            blocked = None
            intent = self._cancel_intents.get(live.request_id)
            if intent is not None:
                blocked = self._cancel_denial_code(intent)
            elif self._latch is not None:
                # §2.5.6：latch 置位后**已接纳但未启动**的请求也不许启动。它还没消费
                # 授权，所以按「未进入原子段」落 `denied/denied_exec_disabled`。
                blocked = "denied_exec_disabled"
            elif not self._turn_valid(live.turn_uid, live.origin):
                blocked = "turn_superseded"
        if blocked is not None:
            return self._finish_denied(context, live, blocked)

        # ---- 第 2 步：重算（锁外）。失败 → denied/<码>、授权不消费 ----
        stale = self._recheck(request, live)
        if stale is not None:
            return self._finish_denied(context, live, self._recheck_denial_code(stale), detail=stale)

        # ---- 第 3 步：预留执行预算（§2.3.3 第 3 步） ----
        with self._lock:
            used = self._turns[live.origin].exec_used_s
        timeout_s = exec_timeout_for(request.timeout_s, used)
        if timeout_s < 1.0:
            return self._finish_denied(context, live, "denied_budget")

        # ---- 第 4 步：消费授权（一次性）→ starting → 阶段记录 approved fsync ----
        # 重算在锁外跑过（要读文件系统），期间可能有新输入或取消意图到达。消费授权
        # **之前**必须再复查一次：否则会出现「授权已消费、却按未开始拒绝」的分裂——
        # 授权不退还（§2.3.3 第 4 步）与「零执行」两条同时成立时，账本与用户看到的
        # 结论就互相矛盾。这一段就是 T11a 与 T9b 之间的最后一道闸。
        with self._lock:
            if live.consumed or live.terminal_claimed:
                # 与入口同一口径：另一个进入已经把授权消费掉了（并发二次进入），或已经
                # 锁内认领了拒绝终态，本线程只回占位结果，**不写终态、不释放槽位**——收尾
                # 归它。`consumed` 与 `terminal_claimed` 在这里与 `_claim_denied` 共用同一
                # 把锁，所以「认领拒绝」与「消费授权」不可能同时成立。
                self._anomaly("already_consumed" if live.consumed else "already_terminal", live)
                return live.result or _in_progress_result(live)
            intent = self._cancel_intents.get(live.request_id)
            if intent is not None:
                blocked = self._cancel_denial_code(intent)
            elif self._latch is not None:
                blocked = "denied_exec_disabled"
            elif not self._turn_valid(live.turn_uid, live.origin):
                blocked = "turn_superseded"
            else:
                blocked = None
                live.consumed = True
                live.state = STARTING
        if blocked is not None:
            return self._finish_denied(context, live, blocked)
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
        if not self._audit_approved_consumed(live):
            # §2.5.6 fail-closed：授权已消费、`exec_approved{consumed}` 却写不出去 →
            # **不启动**。这里是「审计写失败 = 零执行」在原子段里的第一道闸（J7 是第二道，
            # 在提交临界区之前），少了它就会出现「有消费、无审计、还跑了」的请求。
            return self._finish_outcome(
                context,
                live,
                _synthetic_outcome(live, status="failed_to_start", code="audit_blocked"),
            )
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
            origin=live.origin,
            recipe_id=live.request.recipe_id,
        )
        try:
            self.phases.write(record)
        except audit_module.PhaseRecordError:
            self.latch_up("phase_record_failed", self.phases.root)
            return False
        live.record = record
        return True

    def _audit_approved_consumed(self, live: _Live) -> bool:
        """T11：`exec_approved{consumed}` fsync。失败 → latch + **不启动**（§2.5.6）。

        返回 False 表示这条审计行没落盘。消费是一条一次性授权的「收据」：收据写不出来
        就启动，等于「授权已消费但审计里查不到消费」——§2.5.6 的禁用语义要求这里
        fail-closed（与 J7 的 `exec_launch` 同一口径，两道闸分别在提交临界区前后）。
        """
        try:
            self.audit.append(
                audit_module.build_event(
                    "exec_approved",
                    attempt_id=live.attempt_id,
                    request_id=live.request_id,
                    session_id=live.session_id,
                    turn_uid=live.turn_uid,
                    origin=live.origin,
                    character=live.character,
                    source="coordinator",
                    request_digest=live.request.request_digest(),
                    decision="consumed",
                )
            )
        except audit_module.AuditWriteError:
            self.latch_up("audit_blocked", self.audit.path)
            return False
        return True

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
          （`turn_superseded` / `stale_at_commit` / `identity_changed` / `cwd_missing`）；
          检查到 latch 时按取消先赢处理（见 `_LATCH_AT_COMMIT` 的说明）。
        - c（J8）：写失败 → 不 Resume，抛 `LaunchAbort("phase_record_failed")`。
        - d（J8d）：`ResumeThread` 失败 → `LaunchAbort("resume")`；成功 → 状态 `running`。

        **接缝防误用**（两处，都是机器可校验的）：
        `resume` 是执行器给的一次性代理（重复调用 / 在提交回调之外调用都会抛
        `LaunchAbort`），这里在调用前再做一次**持锁校验**——`gate.hold()` 记了持锁线程，
        `_lock_is_owned` 查协调器锁；两把锁少一把就零 `Resume` 抛
        `failed_to_start/internal_error`。没有这两道，一次重构就能把「检查 → Resume」
        之间的窗口重新打开，而窗口是看不见的。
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
                    origin=live.origin,
                    character=live.character,
                    source="launcher",
                    request_digest=live.request.request_digest(),
                    exe_identity=audit_module.redact_pairs_for_audit(
                        live.request.exe_identity, self._privacy_roots
                    ),
                    pid=int(pid),
                    phase="launched",
                )
            )
        except audit_module.AuditWriteError:
            self.latch_up("audit_blocked", self.audit.path)
            raise executor_module.LaunchAbort("audit_blocked", detail="J7 exec_launch 写入失败") from None

        testhooks.hit(testhooks.HOOK_BEFORE_COMMIT_PAUSE)

        with self._gate.hold():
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
                #    digest、身份、cwd、latch。任何一项失败都**不 Resume**。
                code = self._final_check(live)
                if code is not None:
                    live.state = CLEANING
                    if code == _LATCH_AT_COMMIT:
                        # 执行功能在「已批准、未 Resume」之间被禁用：零 Resume，按取消先赢
                        # 落 `cancelled/cancelled_before_launch`（T12b 的 code 集合是封闭的
                        # 四个值，没有「被禁用」这一项；真实原因由 latch 自己表达）。
                        live.stop_reason = "cancelled_before_launch"
                        live.stop_code = "cancelled_before_launch"
                        raise executor_module.LaunchAbort(
                            "cancelled_before_launch",
                            status="cancelled",
                            detail="执行功能已被禁用（latch），提交前拦下",
                        )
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

                # d. Resume（在锁内！提交点 = ResumeThread 成功）。调用前做持锁校验。
                self._assert_commit_locks()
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

    def _assert_commit_locks(self) -> None:
        """持锁校验（§2.3.6 锁序）：Resume 必须在 `gate` + `coordinator` 两把锁内。

        `RLock` 没有公开的「是否被当前线程持有」接口，`threading.Condition` 之类的
        stdlib 代码用的就是 `_is_owned()`，所以这里也用它（拿不到探针时按「持有」处理：
        这道校验是防回归的护栏，不是安全边界）。
        """
        gate_held = self._gate.is_held_by_current_thread()
        coord_held = _lock_is_owned(self._lock)
        if not (gate_held and coord_held):
            raise executor_module.LaunchAbort(
                "internal_error",
                detail=f"提交临界区未持有两把锁（gate={gate_held}, coordinator={coord_held}）",
            )

    def _final_check(self, live: _Live) -> str | None:
        """9b 的最终检查（调用方已持两把锁）：返回失败码或 None。

        返回的码要么是 T12b 的四个之一，要么是 `_LATCH_AT_COMMIT` 哨兵。`verify` 交回
        `session_closed` / `policy_changed` 时**不能**原样落表：这两个码只存在于
        `denied` 族（T10b 是未进入原子段的迁移），`failed_to_start` 族里没有它们。
        它们在提交临界区的语义是「这份快照的会话/策略前提已经变了」= 陈旧，因此按
        `stale_at_commit` 落表（理由写在返回值处，不猜）。
        """
        if self._latch is not None:
            return _LATCH_AT_COMMIT
        if not self._turn_valid(live.turn_uid, live.origin):
            return "turn_superseded"
        if self._gate.generation != live.request.workspace_gen:
            return "stale_at_commit"
        try:
            verify_code = self.port.verify(live.request)
        except Exception:  # noqa: BLE001 - 重算自己失败 = 证明不了没变
            return "identity_changed"
        if verify_code is not None:
            # T10b 的两个码在原子段里没有对应终态行（§2.7.4），统一按「快照陈旧」落表。
            return "stale_at_commit" if verify_code in ("session_closed", "policy_changed") else verify_code
        return None

    def _hook_stopping(self, live: _Live, stop: str) -> None:
        """进入 `cleaning`（第 ⑦ 步）：记停止原因 + 冻结执行时长 + `exec_stop`。**不得抛异常**。

        顺序按 §2.3.7「触发停止只记原因，不出终态」：停止原因一确定就写 `exec_stop`
        （尽力 fsync，失败只 latch），**不是**等收尾完成再补写——补写会让「什么时候停的」
        在审计里变成「什么时候收完尾」，且收尾链一旦崩就永远没有停止原因。

        一个例外（申报偏离）：`exited` 这一族的 `exec_stop` 必须带 `code`（`ok` /
        `non_zero_exit`），而退出码要等执行器读完根进程才拿到，所以它在
        `_finish_outcome` 里写（那里已经知道退出码）。其余七族在进入 cleaning 时就写。
        阶段记录 `cleaning` 紧跟在 `exec_stop` 之后写（同一次停止的两条记录，先原因后
        阶段），失败只 latch。
        """
        family = _STOP_RECORD.get(stop, ("internal_error", "internal_error"))
        reason, code = family
        with self._lock:
            if live.started_mono is not None:
                live.exec_elapsed_s = max(0.0, self._clock() - live.started_mono)
            if live.state in (RUNNING, STARTING):
                live.state = CLEANING
            if live.stop_reason is None:
                live.stop_reason = reason
                live.stop_code = code or reason
            phase = live.record.phase if live.record is not None else "cleaning"
            write_stop = code is not None and not live.stop_recorded
            if write_stop:
                live.stop_recorded = True
        # 锁外写（不持协调器锁做 fsync：取消入口与回合发布只等这一把锁）。
        if write_stop:
            self._append_stop(live, reason, code, phase=phase)
        if live.record is not None and live.record.stop_reason is None:
            try:
                record = replace(live.record, stop_reason=reason)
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

        两条附带职责（都不是可选的）：
        - **幂等 + 归属**：拒绝是**消费前**的出口，所以认领走 `_claim_denied`——它在同一
          把锁里同时回答「授权是否已被消费」「终态是否已被认领」并完成认领。授权已被
          消费 = 另一个进入真在跑，本次拒绝只是过期观察：只回占位结果，不写终态、不处置
          替身、不交还槽位（T19 / T11a）。
        - **替身目录处置**：走到这里的请求可能已经建过替身（T2 之后的每一条拒绝路径都是
          这样，包括 T9b 在 `build` 之后的窗口），拒绝不等于「可以留垃圾」。
        """
        claimed = self._claim_denied(live)
        if claimed is not None:
            return claimed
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
        if live is not None:
            # ④ 替身目录处置（尝试级：失败只记 sandbox_cleanup_failed，不改终态）
            self._dispose_sandbox(live)
        self._settle(
            live,
            result,
            status,
            code,
            request_id=request_id,
            owner_attempt_id=live.attempt_id if live is not None else context.attempt_id,
            turn_uid=live.turn_uid if live is not None else context.submission.turn_uid,
            origin=live.origin if live is not None else context.submission.origin,
            fingerprint=fingerprint,
            replayed_from=replayed_from,
        )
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
                    origin=live.origin if live else context.submission.origin,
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
        """收尾顺序 ①–⑥（§2.3.7）：只由这一条路径产生 `exec_end`（幂等，见 `_claim_terminal`）。"""
        claimed = self._claim_terminal(live)
        if claimed is not None:
            return claimed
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
        # 进入 cleaning 时已经写过的那一族不再重复写（`_hook_stopping`）；`exited` 族与
        # 启动期失败必须在这里写——它们要等退出码 / 要等失败码。
        with self._lock:
            already_stopped = live.stop_recorded
            live.stop_recorded = True
        if not already_stopped:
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
        self._settle(
            live,
            result,
            status,
            code,
            request_id=live.request_id,
            owner_attempt_id=live.attempt_id,
            turn_uid=live.turn_uid,
            origin=live.origin,
        )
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
                    origin=live.origin,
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
                    origin=live.origin,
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
                origin=live.origin,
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
        self._dispose_sandbox_for(live.request_id, live)

    def _dispose_sandbox_for(self, request_id: str, live: _Live | None = None) -> None:
        """按 `request_id` 处置替身目录（§2.3.7 ④）。

        `request_id` 是唯一凭据，所以**没有 `_Live` 也要处置**：`build` 半途失败时请求
        对象还不存在，但替身目录可能已经建好了（拒绝路径上的残留就是上一版漏掉的那一类）。
        """
        try:
            layout = env_module.sandbox_layout(self.config_dir, request_id)
        except env_module.EnvContractError:
            return
        if not env_module.dispose_sandbox(layout):
            self._anomaly("sandbox_cleanup_failed", live, request_id=request_id)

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

    def _claim_terminal(self, live: _Live | None) -> ExecResult | None:
        """终态出口的**认领**（§2.3.1「同一 request_id 最多一条终态」/ T19）。

        返回非空 = 本次调用没有出口权：调用方必须直接把它返回，**不写任何审计**
        （第二次 `exec_end` / `exec_denied` 就是这么来的）。重入只记
        `exec_anomaly(already_terminal)`。`live=None` 时没有可认领的对象（未建请求的
        拒绝路径），直接放行。

        **只给已消费授权的收尾路径用**（`_finish_outcome`）；消费前的拒绝出口走
        `_claim_denied`——那里要额外回答「授权是否已被消费」，两者不能共用。
        """
        if live is None:
            return None
        with self._lock:
            if not live.terminal_claimed:
                live.terminal_claimed = True
                return None
            existing = live.result
        self._anomaly("already_terminal", live)
        return existing if existing is not None else _in_progress_result(live)

    def _claim_denied(self, live: _Live | None) -> ExecResult | None:
        """**消费前拒绝出口**的归属决策 + 认领（§2.3.1 / T19 / T11a 的最后一道闸）。

        拒绝与「消费授权」互斥，且这个互斥必须**在同一把锁里一次决定**：仅仅在调用
        `_finish_denied` 之前再查一遍 `live.consumed` 不成立——两次检查之间仍然可以插入
        一次消费。

        上一版的缺陷正是这样：入口 A 过了 `consumed` 检查、在锁外 `_recheck` 上暂停；
        入口 B 消费授权、Resume、真进程跑起来；A 的重算返回 `stale_at_commit` /
        `session_closed` / `policy_changed`，直接走 `_finish_denied` → `_claim_terminal`
        成功：**B 的终态被 A 抢走**（B 收尾时出口已被认领，真实执行没有 `exec_end`），
        槽位也在 B 还在跑的时候被提前交还（单槽互斥失效）。

        三种归属，全在锁内判定：

        - 授权已被消费（`consumed`）= 另一个进入正在/已经走完原子段 → 本次拒绝只是过期
          观察，**只回占位结果**，记 `already_consumed`；
        - 终态已被认领（`terminal_claimed`）= 已经有出口在写（例如并发拒绝先到）→ 同样
          只回占位/既有结果，记 `already_terminal`；
        - 都没有 → 锁内置 `terminal_claimed`，本次调用拥有这条拒绝出口。

        `live=None`（未建请求的拒绝路径）没有可归属的对象，直接放行。
        """
        if live is None:
            return None
        with self._lock:
            if not live.consumed and not live.terminal_claimed:
                live.terminal_claimed = True
                return None
            label = "already_consumed" if live.consumed else "already_terminal"
            existing = live.result
        self._anomaly(label, live)
        return existing if existing is not None else _in_progress_result(live)

    def _settle(
        self,
        live: _Live | None,
        result: ExecResult,
        status: str,
        code: str,
        *,
        request_id: str | None,
        owner_attempt_id: str,
        turn_uid: str,
        origin: str = ORIGIN_USER,
        fingerprint: str | None = None,
        replayed_from: str | None = None,
    ) -> None:
        """发布终态：更新账本、结算预算、释放槽位、唤醒等待者（§2.3.5 / §1.6）。

        两处隔离，缺一个都会串数据：

        - **槽位按所有者释放**（`owner_attempt_id`）：T1 的拒绝（`denied_busy` 等）不是
          槽的主人，不许替别人交还单槽；
        - **账本按回合隔离**（与预算同一口径）：运行中任务不因回合切换而迁移（T20），
          所以旧回合的任务收尾时**不得**把类别写进新回合的账本——否则新回合里同指纹的
          请求会被错判成 `duplicate_request`（那正是「旧回合结果污染新回合账本」）。
          「回合」在这里指 ``(origin, turn_uid)``（v3 §2.11-V1）：定时回合的收尾也不会
          写进用户回合的账本，反之亦然。
        """
        with self._lock:
            turn = self._turns[self._turn_state_of(origin)]
            same_turn = bool(turn_uid) and turn_uid == turn.uid
            if live is not None:
                live.state = TERMINAL
                live.terminal = True
                live.result = result
                live.handle = None
                if live.started_mono is not None and live.exec_elapsed_s <= 0.0:
                    live.exec_elapsed_s = max(0.0, self._clock() - live.started_mono)
                if same_turn:
                    # 运行中任务不因回合切换而迁移：预算只记它创建时的那个回合（T20）。
                    turn.exec_used_s += live.exec_elapsed_s
                self._cancel_intents.pop(request_id, None)
                self._live.pop(request_id, None)
                self._finished[request_id] = result
                while len(self._finished) > 64:  # 只为回执服务的有界快照，不做历史记录
                    self._finished.pop(next(iter(self._finished)))
            fingerprint = fingerprint if fingerprint is not None else (
                None if live is None else live.request.fingerprint
            )
            if fingerprint is not None and same_turn:
                category = ledger_category(status, code)
                if status == "denied" and code == "request_stale":
                    # 「环境已变，不视为同一已决请求」：把 T5 的占位账本撤掉。
                    turn.ledger.pop(fingerprint, None)
                elif category is None and status == "denied":
                    # 硬拒绝族「不写账本」（§2.3.5 的账本表）——那就连 T5 的占位也不能留：
                    # 留着占位会把「展示过、没得到有效决定」在闸门第 6 步变成
                    # `duplicate_request`，等于把「按各自闸门规则重新申请」改成「同回合
                    # 再也不许试」。只撤**占位**，别的类别（executed / expired /
                    # cancelled_before_exec / denied）一条都不动。
                    entry = turn.ledger.get(fingerprint)
                    if entry is not None and entry.category == LEDGER_SHOWN:
                        turn.ledger.pop(fingerprint, None)
                elif category is not None:
                    entry = turn.ledger.get(fingerprint)
                    if entry is None:
                        turn.ledger[fingerprint] = LedgerEntry(
                            category, request_id or ("" if replayed_from is None else replayed_from)
                        )
                    else:
                        turn.ledger[fingerprint] = LedgerEntry(category, entry.request_id)
            self._release_slot_locked(owner_attempt_id)
            self._cond.notify_all()

    # ==================================================================
    # 崩溃恢复（§2.5.5）：规则 0 / 0.5 / 1 / 2 / 3 / 4 / 5
    # ==================================================================

    def recover(self) -> RecoveryReport:
        """启动时跑一次：扫 in-flight 记录 → 观察一次 → 三步判定 → 终态/凭据/done → 删记录。

        **恢复不读审计日志**（规则 0）：结论只依赖 per-request 阶段记录，因此日志轮转
        不影响任何判断。同一条记录在同一轮扫描里被命中两次只记
        `exec_anomaly(recovery_repeated)`。

        **扫描本身失败 = 不知道有什么残留**（§2.5.6 fail-closed）：这时既不宣布恢复完成
        （``_recovered`` 保持 False，下次调用重试），也不假装没有残留——latch 置位、
        报告里如实写 `recovery_cleanup_failed`。上一版把 `_recovered` 提前置真，
        于是「目录读不动」被静默当成「没有需要恢复的记录」。
        """
        with self._lock:
            if self._recovered:
                return RecoveryReport()
        try:
            records, corrupt = self.phases.scan()
        except audit_module.PhaseRecordCorrupt:
            self.latch_up("recovery_cleanup_failed", self.phases.root)
            return RecoveryReport(latches=("recovery_cleanup_failed",))
        with self._lock:
            self._recovered = True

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

        # 记录对象沿调用链**传递**（不是各自 `replace` 一下就丢）：`_mark_audit_written`
        # 把 `audit_written` 置真、`_infer_terminal` 补写凭据，这两处都必须带到
        # ⑤⑥ 的 `phase=done` 写入里。上一版用旧对象写 done，于是 done 记录里
        # `terminal` 是 None / `audit_written=false`——恢复两次就会重放/再推断一遍。
        record = record
        if record.terminal is not None:
            if not record.terminal.audit_written:
                # 规则 2(a)：凭据重放（reason 按 (status, code) 反查原族，**不写 recovered**）。
                if not self._replay_terminal(record):
                    return "failed", disposition
                updated = self._mark_audit_written(record)
                if updated is None:
                    return "failed", disposition
                record = updated
            kind = "replayed"
        else:
            # 规则 2 的无凭据分支：按 phase 推断（reason 一律 recovered）。
            inferred_record = self._infer_terminal(record)
            if inferred_record is None:
                return "failed", disposition
            record = inferred_record
            kind = "inferred"

        # ④ 替身目录处置（尝试级：失败只记 sandbox_cleanup_failed，不阻塞 ⑤⑥）
        self._recover_dispose_sandbox(record)

        if not disposition:
            # 结论 = not_disposed：**保留记录 + latch**，下次重启重试（规则 4）。
            # 记录里此刻已是「最新凭据 + audit_written=true」，所以下次重启只会重试
            # 资源处置，不会重复追加终态（规则 3 的「不重复追加」成立条件）。
            self._write_recovery_record(record)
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
            origin=record.origin,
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

    def _infer_terminal(self, record: audit_module.PhaseRecord) -> "audit_module.PhaseRecord | None":
        """无凭据 → 按 phase 推断终态（`reason:"recovered"`，code 只取表内三个值）。

        返回**写进磁盘的那份新记录**（带凭据、`audit_written=true`），供调用方把它带进
        ⑤⑥ 的 `phase=done` 写入。返回值为空 = 写失败（已 latch）。
        """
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
            origin=record.origin,
            character=record.character,
            exit_code=None,
            duration_ms=0,
            out_bytes=0,
            err_bytes=0,
            truncated=False,
            **extra,
        )
        if not self._append_recovery_event(event):
            return None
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
        updated = replace(record, terminal=credential)
        if not self._write_recovery_record(updated):
            return None
        return updated

    def _recover_corrupt(self, request_id: str) -> str:
        """损坏/未知 phase 的记录：追加 `result_unknown/phase_corrupt` 再移进 corrupt 目录。

        两步都是**必须成立**的：审计行写不出去已经在 `_append_recovery_event` 里 latch；
        把记录移进 `exec-inflight-corrupt/` 失败同样是「这条记录没被处置」——它原地不动，
        下次重启会再扫到。这一支上一版只把 `recovery_write_failed` 填进返回报告，`latch`
        本身没置位（报告说禁用了、执行功能照旧），所以这里自己置。
        """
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
            origin=audit_module.ORIGIN_NONE,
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
        if target is None:
            self.latch_up("recovery_write_failed", self.phases.corrupt_root)
            return "failed"
        return "quarantined"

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
            origin=audit_module.ORIGIN_NONE,
            character="",
            request_digest=None,
        )
        self._append_recovery_event(event)

    def _recover_anomaly(self, label: str, record: audit_module.PhaseRecord) -> None:
        self._anomaly_sink(label)
        self._append_recovery_anomaly(label, record.request_id)

    def _mark_audit_written(self, record: audit_module.PhaseRecord) -> "audit_module.PhaseRecord | None":
        """凭据重放成功后把 `audit_written` 置真并落盘；返回新记录（失败返回 `None`+latch）。"""
        credential = record.terminal
        if credential is None:  # pragma: no cover - 调用点已判
            return None
        updated = replace(record, terminal=replace(credential, audit_written=True))
        if not self._write_recovery_record(updated):
            return None
        return updated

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
        return {
            "attempt_id": "",
            "request_id": None,
            "session_id": "",
            "turn_uid": "",
            "origin": audit_module.ORIGIN_NONE,
            "character": "",
        }
    return {
        "attempt_id": live.attempt_id,
        "request_id": live.request_id,
        "session_id": live.session_id,
        "turn_uid": live.turn_uid,
        "origin": live.origin,
        "character": live.character,
    }


def _privacy_roots(workspace_root: str, config_dir: str) -> tuple[tuple[str, str], ...]:
    """审计脱敏的「占位符 → 根」表（§2.5.3/§2.5.4）。

    三个根覆盖真实执行路径：工作区（argv 里的目标）、配置目录（替身目录与审计文件）、
    用户主目录（`C:\\Users\\<用户名>` 这一段是最容易顺手落盘的东西）。主目录在这里读一次
    —— `audit.py` 因此保持纯逻辑，不碰进程环境。
    """
    roots: list[tuple[str, str]] = [
        ("<workspace>", str(workspace_root)),
        ("<config>", str(config_dir)),
    ]
    try:
        home = os.path.expanduser("~")
    except Exception:  # noqa: BLE001 - 读不出主目录只是少脱敏一层，不改行为
        home = ""
    if home and home not in (str(workspace_root), str(config_dir)):
        roots.append(("<home>", home))
    return tuple(roots)


def _lock_is_owned(lock) -> bool:
    """锁是否被当前线程持有（RLock 没有公开接口；stdlib 的 Condition 同样用 `_is_owned`）。"""
    probe = getattr(lock, "_is_owned", None)
    if probe is None:  # pragma: no cover - 非 CPython 实现
        return True
    try:
        return bool(probe())
    except Exception:  # noqa: BLE001 - 探针自己失败时按「持有」处理（这是护栏不是边界）
        return True


def _in_progress_result(live: _Live) -> ExecResult:
    """二次进入时「第一次还没收尾」的占位结果（不写任何审计、不改状态）。

    T19 的要求是「不新增终态记录」：这时真正的终态会由第一次进入的那条路径产生，
    这里只能如实回答「结果还没定」——把 `result_unknown/internal_error` 交出去是表内
    组合，且比编一个 `completed` 诚实。
    """
    return ExecResult(
        request_id=live.request_id,
        status="result_unknown",
        code="internal_error",
        reason="internal_error",
        detail="同一请求被二次提交；本次不再写终态，真实终态由第一次提交给出",
    )


def _request_event_fields(request, roots: Iterable[tuple[str, str]]) -> dict:
    """`exec_request` 的专属字段（§2.5.3 允许列表；全部来自不可变请求快照）。

    路径一律按 §2.5.4 相对化：`argv_display` 与 `cwd` 原文里含着用户名与盘结构，
    绝对路径不进审计（`argv_digest` 仍然对完整 argv 取摘要，保真度不丢）。
    """
    return {
        "recipe_id": request.recipe_id,
        "recipe_version": int(request.recipe_version),
        "policy_version": request.policy_version,
        "effective_tier": int(request.effective_tier),
        "tier_reasons": [[reason.code, reason.text] for reason in request.tier_reasons],
        "argv_digest": _digest({"argv": list(request.final_argv)}),
        "argv_display": audit_module.redact_argv_for_audit(request.final_argv, roots),
        "cwd": audit_module.redact_path_for_audit(request.cwd, roots),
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
