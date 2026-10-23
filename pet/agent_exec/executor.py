# -*- coding: utf-8 -*-
"""受控执行 v2 的执行器（SPEC §1.8 / §2.4 / §2.6 / §2.7 的执行部分）。

职责边界：本模块**只**做「把一条已批准的 argv 变成一份确定的终态」。确认框、审计
写盘、状态机与预算在阶段三/四，不在这里。

一次执行的完整顺序（每一步的失败都不许降级成「继续跑」）：

```
（替身目录与空环境由可信侧在建请求时准备好，见下）
J2 建 Job → J3 配置 → J4 挂起创建 → J6 入组 → J8d Resume
→ 三条件观测（根退出 + Job 空 + 管道 EOF）→ J10 终止 → J11 等空 → J12 关句柄
```

**替身目录与环境的归属**：`env.build_environment` 只算路径（值进 `request_digest`，
所以路径必须在**建请求时**就固定），`env.create_sandbox` 负责建目录。两者都由可信侧
在建请求/提交时调用——`LaunchSpec.cwd` 指过去时必须已存在且为空（§2.6.4 的
`cwd_missing` 是 J8b 最终检查的结论）。本模块**不**建普通执行的替身目录，也不删它
（收尾第 ④ 步属阶段三）；唯一例外是启用探针，它是自己的替身的主人，跑完就删。

三条容易写错的硬约束（都是 §1.8 拍板的）：

1. **根进程退出 ≠ 完成**：完成判定是**三条件**——根进程句柄真的退出、Job 的
   `ActiveProcesses == 0`、两条管道都到 EOF。只有根退出就判完成是缺陷。
2. **输出到限立刻杀，不是「停止读取继续等」**（§2.7.1）：stdout/stderr **分别**
   限额（默认各 256 KiB），任一触限即 `TerminateJobObject`，终态 `output_limit`。
3. **清理失败不许假装干净**（§2.4.3 J11/J12）：`ActiveProcesses` 归零证明不了或
   `CloseHandle(job)` 失败 → `cleanup_failed`（覆盖原终态，原原因进 `original_*`）。

`stdin` 是 `NUL`（§2.4.2）：执行是批处理语义，不提供交互输入，子进程读 stdin
立刻得到 EOF。

测试 seam：`job._api()`——返回的 `WinDLL` 实例上给某个内核调用赋假实现即可注入失败
（`ctypes` 的查找走 `__getattr__`，实例属性优先）。产品代码里没有任何失败开关。
"""

from __future__ import annotations

import os
import threading
import time
from dataclasses import dataclass
from types import MappingProxyType
from typing import Callable, Mapping

from . import audit as audit_module
from . import env as env_module
from . import job as job_module
from .job import JobError

__all__ = [
    "ENABLE_ELEVATED_TOKEN",
    "ENABLE_PLATFORM_UNSUPPORTED",
    "ENABLE_PROBE_FAILED",
    "DecodedOutput",
    "Enablement",
    "ExecutionHandle",
    "ExecutionOutcome",
    "LaunchSpec",
    "PROBE_OUTPUT_LIMIT_BYTES",
    "PROBE_TIMEOUT_S",
    "check_enablement",
    "decode_stream",
    "execute",
    "start",
]

#: 启用自检探针的固定命令（§2.4.1）：`/d` 关掉 `Command Processor\AutoRun`，
#: 否则 `cmd /c exit 0` 并不保证「只执行退出」。
PROBE_ARGV_TAIL = ("/d", "/c", "exit 0")
PROBE_TIMEOUT_S = 5.0
PROBE_OUTPUT_LIMIT_BYTES = 4096

#: 读线程 join 有界（§2.4.2）。
READER_JOIN_LIMIT_S = 2.0
#: 收停止信号后给读线程的收尾时间（它是**非阻塞**判活循环，正常 10ms 量级就退出）。
READER_STOP_GRACE_S = 0.5
#: 单次读取块 = §2.7.1 的「8 KiB 探测块」。
READ_BLOCK = 8 * 1024
#: 无数据时的判活间隔：读线程只在这个粒度上等，**绝不在内核里阻塞读**——否则清理期
#: 关不掉 fd（同进程里 `CloseHandle` 会被挂起的同步读拖住，结算就再也回不来）。
#: 实测（`.scratch/personal-agent/bench_steady_postfix.py`）：空转任务里每流约
#: 65 次 `PeekNamedPipe`/s，本进程 CPU ≈ 1.1% 单核（对照：不轮询的观测循环 0.14%）；
#: 换成 20ms 会让 `execute(python -c pass)` 的中位数从 47.0ms 掉到 61.7ms
#: （EOF 检测被量化到间隔上），10ms 与 5ms 的中位数一样，所以取 10ms。
READ_POLL_INTERVAL_S = 0.01
#: Job 清空轮询间隔（只在 kill 之后用；不是任何断言的时序依据）。
POLL_INTERVAL_S = 0.02

ENABLE_PLATFORM_UNSUPPORTED = "platform_unsupported"
ENABLE_ELEVATED_TOKEN = "elevated_token"
ENABLE_PROBE_FAILED = "probe_failed"

#: 终态的 `(status, reason, code)` 三元组——**唯一来源是 §2.7.4 的完整表**（阶段三
#: 把它搬到 `audit.TERMINAL_ROWS`，这里只做投影，不再另存一份手抄表）。表外组合一律
#: 是缺陷：`ExecutionOutcome.__post_init__` 与 `audit.AuditSchemaError` 各校验一次。
_OUTCOME_TRIPLES = frozenset((row.status, row.reason, row.code) for row in audit_module.TERMINAL_ROWS)

#: 内核层 code → 启动期的 `(status, reason)`（清理类另走 `_CLEANUP_CODES`）。
#: 阶段三接上协调器后新增的码：提交临界区/取消先赢/审计阻塞都在原子段内，因此都写
#: `exec_end`（§2.3.1：事件类型由「是否已进入原子段」决定）。映射逐条对 §2.5.3 的
#: 「J1–J7 失败 → 审计输出」表。
_LAUNCH_REASON_BY_CODE = {
    "job_create": "launch_failed",
    "job_config": "launch_failed",
    "spawn": "launch_failed",
    "job_assign": "launch_failed",
    "resume": "resume_failed",
    "phase_record_failed": "launch_failed",
    "audit_blocked": "launch_failed",
    "cancelled_before_launch": "cancelled_before_launch",
    "turn_superseded": "final_check_failed",
    "stale_at_commit": "final_check_failed",
    "identity_changed": "final_check_failed",
    "cwd_missing": "final_check_failed",
}
_CLEANUP_CODES = frozenset(
    {"terminate_failed", "wait_failed", "job_not_empty", "job_query_failed", "job_close_failed"}
)

# --------------------------------------------------------------------------
# 输入：一条执行规格
# --------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class LaunchSpec:
    """执行器要的一切，全部来自可信侧（配方解析 + 环境构造 + 请求快照）。

    `argv[0]` 必须是绝对路径：可执行文件只认可信绝对路径，拒绝 PATH 查找、拒绝工作区
    内同名程序（§1.1）。本类型不面向模型——模型只能提交 `recipe_id + typed params`。
    """

    request_id: str
    argv: tuple[str, ...]
    cwd: str
    env: Mapping[str, str]
    timeout_s: float
    stdout_limit_bytes: int = 256 * 1024
    stderr_limit_bytes: int = 256 * 1024
    model_body_limit_bytes: int = 8 * 1024

    def __post_init__(self) -> None:
        if type(self.request_id) is not str or not self.request_id:
            raise ValueError("request_id 必须是非空 str")
        object.__setattr__(self, "argv", tuple(self.argv))
        if not self.argv or any(type(token) is not str for token in self.argv):
            raise ValueError("argv 必须是非空 str 序列")
        if not os.path.isabs(self.argv[0]):
            raise ValueError("argv[0] 必须是绝对路径（绝不查 PATH）")
        if type(self.cwd) is not str or not os.path.isabs(self.cwd):
            raise ValueError("cwd 必须是绝对路径")
        object.__setattr__(self, "env", MappingProxyType(dict(self.env)))
        if not self.env:
            raise ValueError("env 不得为空（环境必须由 env.build_environment 构造）")
        timeout = float(self.timeout_s)
        if not timeout > 0:
            raise ValueError("timeout_s 必须 > 0")
        object.__setattr__(self, "timeout_s", timeout)
        for name in ("stdout_limit_bytes", "stderr_limit_bytes", "model_body_limit_bytes"):
            value = getattr(self, name)
            if type(value) is not int or value <= 0:
                raise ValueError(f"{name} 必须是正整数")

    @classmethod
    def from_request(cls, request) -> "LaunchSpec":
        """从阶段一的 `ExecutionRequest` 取冻结快照（env 直接用那份，不二次读进程环境）。"""
        return cls(
            request_id=request.request_id,
            argv=tuple(request.final_argv),
            cwd=request.cwd,
            env=dict(request.env_map),
            timeout_s=float(request.timeout_s),
            stdout_limit_bytes=request.output_budget.stdout_limit_bytes,
            stderr_limit_bytes=request.output_budget.stderr_limit_bytes,
            model_body_limit_bytes=request.output_budget.model_body_limit_bytes,
        )


class LaunchAbort(RuntimeError):
    """原子段接缝要求「不 Resume、走 J4b 收尾」时抛它（§2.3.3 第 9 步的 a/b/c 三条失败路）。

    `status` 让「取消先赢」（`cancelled`）与「启动期失败」（`failed_to_start`）分开落表，
    其余字段与 `JobError` 一样只带原因码——终态映射仍走 `_LAUNCH_REASON_BY_CODE`。
    """

    def __init__(self, code: str, *, status: str = "failed_to_start", detail: str = "") -> None:
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code
        self.status = status
        self.detail = detail


@dataclass(frozen=True, slots=True)
class LaunchHooks:
    """协调器插进原子段的三个接缝（§2.3.3 第 5 / 9 步与第 ⑦ 步）。

    这三个接缝是**线性化协议的全部落点**，缺一个就会退回「先 Resume 再检查」的老问题：

    - `on_spawned(pid)`（J5）：把 pid + 创建时间 + 映像路径写进阶段记录并 fsync。写失败
      必须抛 `LaunchAbort("phase_record_failed")`——「无法记录执行阶段时不允许执行」。
    - `commit(pid, resume)`（第 9 步提交临界区）：协调器在这里持 `WorkspaceGate._lock`
      → `ExecCoordinator._lock`，按 **a 取消检查 → b 最终检查 → c `phase=launched`
      fsync → d `resume()`** 的顺序做完；要求不 Resume 时抛 `LaunchAbort`。因为 `resume`
      是由接缝在锁内调用的，所以**写入既插不到最终检查之前、也插不到检查与 Resume
      之间**（U11d 的两个卡点各验一次）。

      **交给接缝的 `resume` 是一次性代理，不是 `SuspendedProcess.resume` 本身**：
      裸方法交出去，接缝可以在锁外调、可以调两次（第二次把挂起计数继续往下减，是内核
      事实层面的误用，不是 Python 异常）。代理只有三种状态——`armed`（只在
      `commit()` 回调执行期间）/ `used` / `closed`：`closed` 之后调用、或第二次调用
      一律抛 `LaunchAbort("internal_error")`。回调返回后 `start()` 还要求
      `process.resumed` 为真（没 Resume 就说明接缝违约）。
    - `on_stopping(stop)`（第 ⑦ 步）：进入 `cleaning` 的时刻，把停止原因写进阶段记录
      并追加 `exec_stop`（协调器做；`exited` 族的 `code` 要等退出码，故由协调器在收尾
      路径补写）。**不得抛异常**（协调器自己兜；收尾链不允许被一个观测者打断）。

    `hooks=None` 时的行为兼容声明（可验证，不是「逐字节相同」）：
    **步骤序列完全相同**（建 Job → 挂起创建 → 入组 → Resume → 观测 → 收尾），
    **异常面变宽了一档**——提交段现在兜 `BaseException` 而不是只兜 `JobError`，
    因此「接缝/替身抛出的非 `JobError` 异常」也不再穿透，而是走 J4b 收尾；
    另外 Resume 之后抛异常改为按运行期清理收（见 `start()`）。阶段二的执行器用例
    全部不受影响（它们不传 hooks，也没有非 `JobError` 异常从提交段穿出）。
    """

    on_spawned: Callable[[int], None] | None = None
    commit: Callable[[int, Callable[[], None]], None] | None = None
    on_stopping: Callable[[str], None] | None = None


# --------------------------------------------------------------------------
# 输出：一份终态
# --------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ExecutionOutcome:
    """一次执行的终态 + 结算凭据（§2.7.4 三元组 + §2.7.3 摘要行的数据面）。

    `original_*` 只在 `cleanup_failed` 覆盖原终态时有值（§2.3.7：原原因进
    `original_stop_reason` / `original_exit_code`）。`stdout`/`stderr` 是**原始字节**
    （解码在 `decode_stream`，回传模型的截断在调用方）。

    两个时长**分账**（§2.7.5）：`duration_ms` 是执行时长，进入 `cleaning` 即冻结；
    `cleanup_ms` 是清理时长（≤10s 且占槽，不计入回合执行预算）。
    """

    request_id: str
    status: str
    reason: str
    code: str
    exit_code: int | None
    out_bytes: int
    err_bytes: int
    truncated: bool
    duration_ms: int
    cleanup_ms: int = 0
    stdout: bytes = b""
    stderr: bytes = b""
    stop: str = ""
    job_clean: bool = True
    original_status: str | None = None
    original_code: str | None = None
    original_exit_code: int | None = None
    detail: str = ""

    def __post_init__(self) -> None:
        triple = (self.status, self.reason, self.code)
        if triple not in _OUTCOME_TRIPLES:
            raise ValueError(f"({self.status}, {self.reason}, {self.code}) 不在 §2.7.4 的表内")

    @property
    def ok(self) -> bool:
        return self.status == "completed"


def _describe(exc: BaseException) -> str:
    """异常 → 一行可读描述（进 `detail`，不带堆栈、不带敏感内容）。"""
    return f"{type(exc).__name__}: {exc}"


def _cleanup_code(exc: BaseException, default: str) -> str:
    """异常 → §2.7.4 的清理原因码。非 `JobError` 或码不在清理集合里 → `default`。

    只允许表内的清理码进终态：注入的 `OSError` 之类没有 `.code`，直接取会造出
    表外的 `(status, reason, code)`，`ExecutionOutcome` 会拒绝构造。
    """
    code = getattr(exc, "code", None)
    return code if isinstance(code, str) and code in _CLEANUP_CODES else default


@dataclass(frozen=True, slots=True)
class _CleanupReport:
    """收尾链的结论：采到的输出 + 「清理是否被证明完成」。

    `failure is None` 才等于干净；`problems` 是降级细节（进 `detail`，不改终态）。
    """

    exit_code: int | None
    stdout: bytes
    stderr: bytes
    truncated: bool
    reader_error: BaseException | None
    failure: str | None
    problems: tuple[str, ...]


def _make_outcome(
    *,
    request_id: str,
    status: str,
    reason: str,
    code: str,
    exit_code: int | None,
    duration_ms: int,
    cleanup_ms: int,
    stop: str,
    stdout: bytes = b"",
    stderr: bytes = b"",
    truncated: bool = False,
    job_clean: bool = True,
    detail: str = "",
    original: tuple[str, str] | None = None,
    original_exit_code: int | None = None,
) -> ExecutionOutcome:
    """构造终态；`original` 非空表示清理失败覆盖了原终态（§2.7.4 的 cleanup 行）。"""
    if original is not None:
        return ExecutionOutcome(
            request_id=request_id,
            status="cleanup_failed",
            reason="cleanup_failed",
            code=code,
            exit_code=exit_code,
            out_bytes=len(stdout),
            err_bytes=len(stderr),
            truncated=truncated,
            duration_ms=duration_ms,
            cleanup_ms=cleanup_ms,
            stdout=stdout,
            stderr=stderr,
            stop=stop,
            job_clean=False,
            original_status=original[0],
            original_code=original[1],
            original_exit_code=original_exit_code,
            detail=detail,
        )
    return ExecutionOutcome(
        request_id=request_id,
        status=status,
        reason=reason,
        code=code,
        exit_code=exit_code,
        out_bytes=len(stdout),
        err_bytes=len(stderr),
        truncated=truncated,
        duration_ms=duration_ms,
        cleanup_ms=cleanup_ms,
        stdout=stdout,
        stderr=stderr,
        stop=stop,
        job_clean=job_clean,
        detail=detail,
    )


# --------------------------------------------------------------------------
# 采集：每流一个读线程，各有界
# --------------------------------------------------------------------------


class _StreamReader(threading.Thread):
    """一条输出流的读线程（§2.4.2 / §2.7.1）。

    - 缓冲**有界**：最多存 `limit` 字节；`len(buffer)` **达到**上限即判定触限，通知
      执行器杀进程（**不等待下一块、不有界丢弃后继续跑**）。
    - **不在内核里阻塞读**：先用 `job.pipe_available` 判活（非阻塞），确认有数据才
      `os.read`。这条约束是清理有界的前提（见 `READ_POLL_INTERVAL_S`）。
    - 到 EOF / 触限 / 收停止信号即退出；异常先回调 `on_error`，**不静默退出**
      （否则「输出不完整」会被写成成功）。
    """

    def __init__(
        self,
        *,
        label: str,
        fd: int,
        limit: int,
        on_limit: Callable[[str], None],
        on_error: Callable[[str, BaseException], None],
        stopping: threading.Event,
        finished: Callable[[], None],
    ) -> None:
        super().__init__(name=f"exec-reader-{label}", daemon=True)
        self.label = label
        self._fd = fd
        self._limit = int(limit)
        self._on_limit = on_limit
        self._on_error = on_error
        self._stopping = stopping
        self._finished = finished
        self.buffer = bytearray()
        self.eof = False
        self.overflow = False
        self.error: BaseException | None = None

    def run(self) -> None:  # noqa: D401 - 线程体
        try:
            while True:
                if self._stopping.is_set():
                    return
                available = job_module.pipe_available(self._fd)
                if available is None:
                    self.eof = True
                    return
                if available == 0:
                    self._stopping.wait(READ_POLL_INTERVAL_S)
                    continue
                chunk = os.read(self._fd, min(available, READ_BLOCK))
                if not chunk:
                    self.eof = True
                    return
                room = self._limit - len(self.buffer)
                if room <= 0:
                    self._mark_overflow()
                    return
                self.buffer.extend(chunk[:room])
                if len(self.buffer) >= self._limit:
                    # 「达到上限」就触发（§2.7.1 的「到上限 → output_limit」）：
                    # 满额后再去等下一块会让「恰好写满上限然后卡住」的进程拖到超时。
                    self._mark_overflow()
                    return
        except BaseException as exc:  # 读线程里任何异常都必须上报，不静默退出
            if not self._stopping.is_set():
                self.error = exc
                self._on_error(self.label, exc)
        finally:
            self._finished()

    def _mark_overflow(self) -> None:
        self.overflow = True
        self._on_limit(self.label)


# --------------------------------------------------------------------------
# 执行句柄
# --------------------------------------------------------------------------


class ExecutionHandle:
    """一次执行的可观测句柄：`start()` 返回它，`wait()` 结算成终态。

    阶段四的协调器在 `wait()` 里阻塞，取消入口（用户点停止 / 会话关闭）从别的线程
    调 `cancel()`；测试也用它做应用可控握手（不赌时序，只断言状态）。
    """

    def __init__(
        self,
        spec: LaunchSpec,
        process: job_module.SuspendedProcess | None = None,
        job: job_module.JobObject | None = None,
        *,
        outcome: ExecutionOutcome | None = None,
        started: float | None = None,
        pid: int | None = None,
        hooks: "LaunchHooks | None" = None,
    ) -> None:
        self._spec = spec
        self._process = process
        self._job = job
        self._hooks = hooks
        self._pid = pid if pid is not None else (process.pid if process is not None else None)
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._stop_reason: str | None = None
        self._stopping_readers = threading.Event()
        self._streams_done = threading.Event()
        self._pending_readers = 0
        self._phase = "running" if outcome is None else "finished"
        self._outcome: ExecutionOutcome | None = outcome
        self._started = time.monotonic() if started is None else started
        self._readers: list[_StreamReader] = []
        self._waiting = False
        self._settled = threading.Event()
        if outcome is not None:
            self._settled.set()

    # ---- 供协调器/测试观测 -------------------------------------------------

    @property
    def request_id(self) -> str:
        return self._spec.request_id

    @property
    def pid(self) -> int | None:
        """根进程 pid。启动期失败的句柄可能没有（`None`）。"""
        return self._pid

    @property
    def root_handle(self) -> int:
        """根进程句柄（U5 直接查它的退出状态，而不是查 Job 里有没有活进程）。"""
        return self._process.process_handle

    @property
    def phase(self) -> str:
        return self._phase

    @property
    def outcome(self) -> ExecutionOutcome | None:
        return self._outcome

    def active_processes(self) -> int:
        """Job 里的活进程数（查询失败直接抛 `job_query_failed`，不当 0 处理）。"""
        return self._job.active_processes()

    def wait_root(self, timeout_ms: int) -> int:
        return self._process.wait_root(timeout_ms)

    # ---- 取消 --------------------------------------------------------------

    def cancel(self, reason: str = "cancelled_running") -> None:
        """记下停止原因并唤醒观测循环；不阻塞、不直接杀进程（清理在 `wait()` 里做）。"""
        self._request_stop(reason)

    def _request_stop(self, reason: str) -> None:
        with self._lock:
            if self._stop_reason is None:
                self._stop_reason = reason
        self._stop_event.set()

    def _current_stop(self) -> str | None:
        with self._lock:
            return self._stop_reason

    # ---- 结算 --------------------------------------------------------------

    def wait(self) -> ExecutionOutcome:
        """跑到三条件成立 / 出现停止原因，然后做收尾并返回终态。

        幂等且**单飞**：第二个调用者等待第一个结算完，不重复跑收尾（重复收尾会对
        已关闭的句柄再关一次、把终态算两遍）。

        **发布是原子的一步**：ownership 判定、终态、`phase` 与 `_waiting` 的更新在
        同一个锁区间内完成，`_settled` 只在发布之后才置位。把「放行下一个 owner」与
        「发布结果」拆成两个临界区是缺陷（实测：第二个调用者在缝里抢到 owner，
        `_observe` 跑两遍、两人拿到不同终态、读线程变 4 个）。

        从 Resume 成功起本方法**不抛异常**：`_run` 已经吞掉并收尾了一切意外（H2），
        这里再兜一层只为「收尾链自己崩了」这种二次故障——那时不只记终态，还要再做
        一遍尽力清理（`_settle_after_crash`），因为崩在半路往往意味着进程、Job 句柄
        与读线程都还活着。
        """
        with self._lock:
            # owner 判定必须与结果读取在同一临界区：否则「刚看到 _waiting=False、
            # 还没看到 _outcome」的第二个调用者会重复收尾。
            if self._outcome is not None:
                return self._outcome
            owner = not self._waiting
            if owner:
                self._waiting = True
        if not owner:
            self._settled.wait()
            with self._lock:
                outcome = self._outcome
            if outcome is None:  # pragma: no cover - 只有结算线程崩溃才会到这里
                raise RuntimeError("结算线程没有产出终态")
            return outcome
        try:
            outcome = self._run()
        except BaseException as exc:  # noqa: BLE001 - 二次故障的兜底（见 docstring）
            outcome = self._settle_after_crash(exc)
        with self._lock:
            self._outcome = outcome
            self._phase = "finished"
            self._waiting = False
        self._settled.set()
        return outcome

    def _settle_after_crash(self, exc: BaseException) -> ExecutionOutcome:
        """收尾链自己崩了（二次故障）：**再做一遍尽力清理**，然后如实落终态。

        只记终态是不够的：崩在半路意味着进程、Job 句柄与读线程可能全都还活着（实测
        `job_open=true` / `readers_alive=2` / 根进程存活）。所以这里独立跑
        一遍与正常收尾同一条清理链，结论如实上报：

        - 清理被证明完成 → `result_unknown/internal_error` + `job_clean=True`；
        - 清理也没成 → `cleanup_failed`（原原因 `result_unknown/internal_error` 进
          `original_*`），绝不宣布干净；
        - 兜底清理**也崩了**（同一个故障点被撞第二次）→ 走「只关句柄」的最短路径再试
          一次：句柄必须被处置，但没等清空就不许宣布干净，终态保持 `result_unknown`。

        本方法不抛异常：兜底路径再抛出去就既没有终态、也没有记账依据。
        """
        cleaning_started = time.monotonic()
        execution_ms = int((cleaning_started - self._started) * 1000)
        reason_detail = f"收尾链异常：{_describe(exc)}"
        self._request_stop("internal_error")
        try:
            report = self._cleanup("internal_error", root_exited=False)
        except BaseException as nested:  # noqa: BLE001 - 兜底清理自身崩溃
            # 与首次清理撞同一故障点：整条链不再可信，但「只关句柄」这条最短路径必须
            # **独立再试一次**——否则进程、Job 句柄与读端会原样泄漏（实测：三次尝试都
            # 撞同一故障点后 `job_open=true`、根进程仍存活）。
            release_problems: list[str] = []
            release_codes: list[str] = []

            def note(code: str | None, message: str = "") -> None:
                if code is not None:
                    release_codes.append(code)
                if message:
                    release_problems.append(message)

            self._close_handles_only(note)
            detail = f"{reason_detail}；兜底清理也失败：{_describe(nested)}"
            if release_problems:
                detail = f"{detail}；只关句柄也没成：{'；'.join(release_problems)}"
            if release_codes:
                return _make_outcome(
                    request_id=self._spec.request_id,
                    status="cleanup_failed",
                    reason="cleanup_failed",
                    code=release_codes[0],
                    exit_code=None,
                    duration_ms=execution_ms,
                    cleanup_ms=int((time.monotonic() - cleaning_started) * 1000),
                    stop="internal_error",
                    job_clean=False,
                    detail=detail,
                    original=("result_unknown", "internal_error"),
                )
            return _make_outcome(
                request_id=self._spec.request_id,
                status="result_unknown",
                reason="internal_error",
                code="internal_error",
                exit_code=None,
                duration_ms=execution_ms,
                cleanup_ms=int((time.monotonic() - cleaning_started) * 1000),
                stop="internal_error",
                job_clean=False,
                detail=f"{detail}；已用最短路径关闭 Job 与进程句柄（未等清空，故不宣布干净）",
            )
        cleanup_ms = int((time.monotonic() - cleaning_started) * 1000)
        detail_text = "；".join((reason_detail, *report.problems))
        try:
            if report.failure is not None:
                return _make_outcome(
                    request_id=self._spec.request_id,
                    status="cleanup_failed",
                    reason="cleanup_failed",
                    code=report.failure,
                    exit_code=report.exit_code,
                    duration_ms=execution_ms,
                    cleanup_ms=cleanup_ms,
                    stop="internal_error",
                    stdout=report.stdout,
                    stderr=report.stderr,
                    truncated=report.truncated,
                    job_clean=False,
                    detail=f"{detail_text}；兜底清理未证明完成",
                    original=("result_unknown", "internal_error"),
                    original_exit_code=report.exit_code,
                )
            return _make_outcome(
                request_id=self._spec.request_id,
                status="result_unknown",
                reason="internal_error",
                code="internal_error",
                exit_code=report.exit_code,
                duration_ms=execution_ms,
                cleanup_ms=cleanup_ms,
                stop="internal_error",
                stdout=report.stdout,
                stderr=report.stderr,
                truncated=report.truncated,
                job_clean=True,
                detail=detail_text,
            )
        except BaseException as nested:  # pragma: no cover - 只有记录出表外码才会到这里
            # 兜底路径绝不许向外抛：抛出去第二个调用者会永远等 `_settled`。
            return _make_outcome(
                request_id=self._spec.request_id,
                status="result_unknown",
                reason="internal_error",
                code="internal_error",
                exit_code=None,
                duration_ms=execution_ms,
                cleanup_ms=cleanup_ms,
                stop="internal_error",
                job_clean=False,
                detail=f"{detail_text}；终态构造失败：{_describe(nested)}",
            )

    # ---- 主循环 ------------------------------------------------------------

    def _run(self) -> ExecutionOutcome:
        """观测 → 收尾。**从 Resume 成功起，本方法不向外抛异常**（H2）。

        `_observe` 里任何未预期异常（读线程构造/启动失败、观测循环自己崩掉……）都必须
        走同一条收尾链：杀 Job、等清空、收线程、关句柄，然后落 `result_unknown`
        （§2.7.4：已 Resume 后的未预期异常）。「抛出去让调用方自己收」= 孤儿进程 + 无终态。
        """
        try:
            return self._observe()
        except BaseException as exc:  # noqa: BLE001 - 这条兜底就是缺陷的修复点
            return self._finish(
                "internal_error",
                root_exited=False,
                detail=f"{type(exc).__name__}: {exc}",
            )

    def _observe(self) -> ExecutionOutcome:
        self._start_readers()
        spec = self._spec
        deadline = self._started + spec.timeout_s
        root_exited = False
        stop: str | None = None
        detail = ""

        while True:
            stop = self._current_stop()
            if stop is not None:
                break
            now = time.monotonic()
            if now >= deadline:
                self._request_stop("timeout")
                stop = "timeout"
                break
            if not root_exited:
                slice_ms = max(1, int(min(50.0, (deadline - now) * 1000.0)))
                result = self._process.wait_root(slice_ms)
                if result == job_module.WAIT_OBJECT_0:
                    root_exited = True
                elif result != job_module.WAIT_TIMEOUT:
                    self._request_stop("internal_error")
                    stop = "internal_error"
                    detail = f"WaitForSingleObject(根进程) 返回 {result:#x}"
                    break
                continue
            # 根已退出 ≠ 完成：还要等两条管道 EOF（事件驱动）且 Job 里没有活进程。
            if not self._streams_done.is_set():
                self._streams_done.wait(0.05)
                continue
            try:
                active = self._job.active_processes()
            except JobError as exc:
                # 单次查询失败**不是**清理失败：这里只说明「完成判定证不出来」，
                # 清理阶段仍然照常做一遍（含它自己的重试预算），见 `_finish`。
                self._request_stop("internal_error")
                stop = "internal_error"
                detail = f"Job 查询失败：{exc.detail or exc.code}"
                break
            if active == 0:
                stop = "exited"
                break
            time.sleep(POLL_INTERVAL_S)

        return self._finish(stop, root_exited=root_exited, detail=detail)

    # ---- 收尾 --------------------------------------------------------------

    def _finish(self, stop: str, *, root_exited: bool, detail: str = "") -> ExecutionOutcome:
        spec = self._spec
        # 进入 cleaning：执行计时在这里冻结（§2.7.5：预算到进 cleaning 停止计）。
        execution_ms = int((time.monotonic() - self._started) * 1000)
        cleaning_started = time.monotonic()
        # 第 ⑦ 步：把停止原因交给协调器（阶段记录 `cleaning` + stop_reason）。
        # **观测者不许打断收尾链**——收尾里任何一步抛出去都会留下孤儿进程。
        if self._hooks is not None and self._hooks.on_stopping is not None:
            try:
                self._hooks.on_stopping(stop)
            except BaseException:  # noqa: BLE001 - 观测者失败不改收尾路径
                pass
        report = self._cleanup(stop, root_exited=root_exited)
        cleanup_ms = int((time.monotonic() - cleaning_started) * 1000)
        base_status, base_code = self._classify(stop, report.exit_code, report.reader_error)
        detail_text = "；".join(part for part in (detail, *report.problems) if part)

        if report.failure is not None:
            return _make_outcome(
                request_id=spec.request_id,
                status="cleanup_failed",
                reason="cleanup_failed",
                code=report.failure,
                exit_code=report.exit_code,
                duration_ms=execution_ms,
                cleanup_ms=cleanup_ms,
                stop=stop,
                stdout=report.stdout,
                stderr=report.stderr,
                truncated=report.truncated,
                job_clean=False,
                detail=(
                    f"清理未证明完成（原终态 {base_status}/{base_code}）"
                    f"{('：' + detail_text) if detail_text else ''}"
                ),
                original=(base_status, base_code),
                original_exit_code=report.exit_code,
            )

        return _make_outcome(
            request_id=spec.request_id,
            status=base_status,
            reason=self._reason_for(base_status),
            code=base_code,
            exit_code=report.exit_code,
            duration_ms=execution_ms,
            cleanup_ms=cleanup_ms,
            stop=stop,
            stdout=report.stdout,
            stderr=report.stderr,
            truncated=report.truncated,
            detail=detail_text,
        )

    def _cleanup(self, stop: str, *, root_exited: bool) -> "_CleanupReport":
        """收尾链：J10 → J11 → 收线程 → J12。**每一步都独立兜异常**。

        两条硬约束：

        1. 任何一步抛都只记失败码，不许让后面的步骤被跳过。原来只兜 `JobError`，于是
           内核层抛出的 `OSError` 会穿透整条链：Job 句柄不关、进程句柄不关、读线程收
           不到停信号，活进程与活读线程原样留下（实测 `job_open=true` /
           `readers_alive=2` / 根进程存活）。
        2. 关 Job 与关进程句柄这两条**释放路径**放在**真正嵌套的** `finally` 里：即便
           某个守卫、甚至「取采集结论」这一步自己抛了，句柄的释放也「始终被尝试」。把
           采集留在同一层 `finally` 的第一行是缺陷——它一抛就把下面两条释放路径一起
           截断（实测三次尝试同点失败、`job_open=true`、根进程存活）。

        返回结论（`failure is None` = 清理被证明完成）；本方法不向调用方抛异常。
        """
        failure: str | None = None
        problems: list[str] = []

        def record(code: str | None, message: str = "") -> None:
            nonlocal failure
            if code is not None and failure is None:
                failure = code
            if message:
                problems.append(message)

        # 只有在「我们没杀它」的前提下退出码才是有意义的自然退出码。
        exit_code: int | None = None
        if root_exited:
            try:
                exit_code = self._process.exit_code()
            except BaseException as exc:  # noqa: BLE001 - 读不出退出码只是证明不了成功
                record("wait_failed", f"读退出码失败：{_describe(exc)}")

        stdout = b""
        stderr = b""
        truncated = False
        reader_error: BaseException | None = None
        streams_stuck = False
        try:
            if stop != "exited":  # 三条件已成立：Job 已空，无需再杀
                # J10：返回 0 也要继续等清空（不是结束）。
                try:
                    self._job.terminate()
                except BaseException as exc:  # noqa: BLE001
                    record("terminate_failed", f"TerminateJobObject 失败：{_describe(exc)}")
                try:
                    if not self._wait_job_empty(job_module.CLEANUP_LIMIT_S):  # J11
                        record("job_not_empty", "清理上限内 ActiveProcesses 未归零")
                except JobError as exc:
                    # 查询预算耗尽 → 无法证明已清空（§2.4.2），落 cleanup_failed。
                    record(exc.code, f"等 Job 清空失败：{exc.detail or exc.code}")
                except BaseException as exc:  # noqa: BLE001
                    record("wait_failed", f"等 Job 清空失败：{_describe(exc)}")

            # 采集收尾有界、可取消（读线程是非阻塞判活循环，停信号 10ms 量级生效）。
            # 顺序固定：先让读线程把管道读到 EOF（保住输出），再兜底送停信号。
            drain_budget = READER_STOP_GRACE_S if failure is not None else READER_JOIN_LIMIT_S
            try:
                streams_stuck = self._stop_readers(drain_budget)
            except BaseException as exc:  # noqa: BLE001
                streams_stuck = True
                record("wait_failed", f"收读线程失败：{_describe(exc)}")
                self._stopping_readers.set()  # 别让读线程永远等下去
        finally:
            # 以下是**释放路径**：前面的步骤无论成功、失败还是抛异常，都必须走到。
            # 采集放在**再内一层** try 里：采集（以及它的记账）同样可能抛，抛出去就会
            # 把 `job.close()` / `process.close()` 截断——那等于把「采不到输出」升级成
            # 「句柄全泄漏、进程还活着」（实测：三次尝试撞同一故障点，`job_open=true`、
            # 根进程存活）。
            try:
                stdout, stderr, truncated, reader_error = self._collect_streams(problems)
            except BaseException as exc:  # noqa: BLE001 - 采不到 = 输出不完整，不是不释放
                reader_error = exc
                problems.append(f"读采集缓冲失败：{_describe(exc)}")
            finally:
                streams_stuck = self._release_handles(record, streams_stuck=streams_stuck)

        if streams_stuck:
            problems.append("读线程未能在期限内退出：输出可能不完整")
        return _CleanupReport(
            exit_code=exit_code,
            stdout=stdout,
            stderr=stderr,
            truncated=truncated,
            reader_error=reader_error,
            failure=failure,
            problems=tuple(problems),
        )

    def _collect_streams(self, problems: list[str]) -> tuple[bytes, bytes, bool, BaseException | None]:
        """取已收采集结论（在释放句柄之前调用）。取不到时不吞：转成 `reader_error`。"""
        try:
            stdout = bytes(self._readers[0].buffer) if self._readers else b""
            stderr = bytes(self._readers[1].buffer) if len(self._readers) > 1 else b""
            truncated = any(reader.overflow for reader in self._readers)
            reader_error = next((r.error for r in self._readers if r.error is not None), None)
        except BaseException as exc:  # noqa: BLE001 - 拿不到结论 = 输出不完整
            problems.append(f"读采集缓冲失败：{_describe(exc)}")
            return b"", b"", False, exc
        return stdout, stderr, truncated, reader_error

    def _release_handles(self, record, *, streams_stuck: bool) -> bool:
        """释放链：J12 → 兜底 join → 关进程/线程/读端句柄。**每步独立兜异常**。

        `job.close()` 与 `process.close()` 是两条独立的释放路径，任何一步抛（不管抛的
        是 `JobError` 还是内核层的 `OSError`）都不许让另一条不被尝试。返回更新后的
        `streams_stuck`：Job 句柄一关，`KILL_ON_JOB_CLOSE` 会杀掉组内成员，管道随之
        EOF，读线程可能就在这一步退了。
        """
        try:
            self._job.close()  # J12
        except BaseException as exc:  # noqa: BLE001
            record(_cleanup_code(exc, "job_close_failed"),
                   f"CloseHandle(job) 失败：{_describe(exc)}")
        if streams_stuck:
            # Job 句柄关了之后组内成员已由 `KILL_ON_JOB_CLOSE` 杀掉 → 管道会走到 EOF，
            # 再给读线程一次有界机会（有线程还活着时宁可泄漏一个读端，也不挂死结算）。
            try:
                streams_stuck = self._join_readers(READER_STOP_GRACE_S)
            except BaseException as exc:  # noqa: BLE001
                record("wait_failed", f"再 join 读线程失败：{_describe(exc)}")
        try:
            self._process.close(close_streams=not streams_stuck)
        except BaseException as exc:  # noqa: BLE001
            record(_cleanup_code(exc, "job_close_failed"),
                   f"关进程/线程/读端句柄失败：{_describe(exc)}")
        return streams_stuck

    def _close_handles_only(self, record) -> None:
        """最短释放路径：只关 Job 与进程/读端句柄，不采集、不 join、不等清空。

        兜底清理与首次清理撞同一故障点（整条链已不可信）时用：句柄仍然必须被处置，
        否则根进程与 Job 会原样泄漏。读线程还活着时**不关读端**——宁可泄漏两个 fd，
        也不在可能被挂起读占用的同步管道句柄上把结算线程挂死。
        """
        try:
            self._job.close()
        except BaseException as exc:  # noqa: BLE001
            record(_cleanup_code(exc, "job_close_failed"),
                   f"只关句柄：CloseHandle(job) 失败：{_describe(exc)}")
        try:
            readers_alive = any(reader.is_alive() for reader in self._readers)
        except BaseException:  # noqa: BLE001 - 判不出就按「还活着」处理（保守：不关读端）
            readers_alive = True
        try:
            self._process.close(close_streams=not readers_alive)
        except BaseException as exc:  # noqa: BLE001
            record(_cleanup_code(exc, "job_close_failed"),
                   f"只关句柄：关进程/线程/读端句柄失败：{_describe(exc)}")

    @staticmethod
    def _classify(stop: str, exit_code: int | None, reader_error: BaseException | None) -> tuple[str, str]:
        """停止原因 + 退出码 → `(status, code)`（§2.7.4；读线程异常一律 result_unknown）。"""
        if reader_error is not None:
            # 输出不完整时即使退出码为 0 也不得判 completed（§2.7.4 末段）。
            return "result_unknown", "internal_error"
        if stop == "exited":
            if exit_code is None:
                return "result_unknown", "internal_error"  # 读不到退出码 = 证明不了成功
            return ("completed", "ok") if exit_code == 0 else ("non_zero_exit", "non_zero_exit")
        if stop == "timeout":
            return "timeout", "timeout"
        if stop == "output_limit":
            return "output_limit", "output_limit"
        if stop == "cancelled_running":
            return "cancelled", "cancelled_running"
        return "result_unknown", "internal_error"

    @staticmethod
    def _reason_for(status: str) -> str:
        return {
            "completed": "exited",
            "non_zero_exit": "exited",
            "timeout": "timeout",
            "output_limit": "output_limit",
            "cancelled": "cancelled",
            "result_unknown": "internal_error",
        }[status]

    # ---- 读线程 ------------------------------------------------------------

    def _start_readers(self) -> None:
        """建并启动两条读线程。

        半截状态（第一条起来了、第二条 `start()` 抛）必须能被收尾链正确处理：
        `self._readers` 只收**已启动**的线程（未启动的线程不能 join），并且启动失败
        的那条要把 `_pending_readers` 的计数还回去，否则 `_streams_done` 永远不成立。
        """
        targets = (
            ("stdout", self._process.stdout_fd, self._spec.stdout_limit_bytes),
            ("stderr", self._process.stderr_fd, self._spec.stderr_limit_bytes),
        )
        self._pending_readers = len(targets)
        for label, fd, limit in targets:
            reader = _StreamReader(
                label=label,
                fd=fd,
                limit=limit,
                on_limit=self._on_output_limit,
                on_error=self._on_reader_error,
                stopping=self._stopping_readers,
                finished=self._on_reader_finished,
            )
            try:
                reader.start()
            except BaseException:
                self._on_reader_finished()  # 这条永远不会 finish，把计数还回去
                raise
            self._readers.append(reader)

    def _on_output_limit(self, label: str) -> None:
        self._request_stop("output_limit")

    def _on_reader_error(self, label: str, exc: BaseException) -> None:
        self._request_stop("internal_error")

    def _on_reader_finished(self) -> None:
        with self._lock:
            self._pending_readers -= 1
            if self._pending_readers <= 0:
                self._streams_done.set()

    def _join_readers(self, budget: float) -> bool:
        """在 `budget` 内 join 全部读线程，返回「还有线程活着」。"""
        deadline = time.monotonic() + budget
        for reader in list(self._readers):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                reader.join(remaining)
            except RuntimeError:  # pragma: no cover - 未启动的线程（本层不会收进列表）
                pass
        return any(reader.is_alive() for reader in self._readers)

    def _stop_readers(self, drain_budget: float = READER_JOIN_LIMIT_S) -> bool:
        """有界收线程（§2.4.2）。返回「仍有线程活着」。

        两段式，顺序不能反：先给线程 `drain_budget` 时间去读到管道 EOF（保住输出），
        再用停信号把它们顶出来。**不靠关 fd 来取消阻塞读**——同一个进程里对挂起的
        同步管道读调 `CloseHandle` 会被拖住，那条路会把结算线程挂死（H3）。

        清理已经失败（进程可能还活着、管道不会有 EOF）时调用方传一个更短的
        `drain_budget`：此时等满 2s 也等不到任何东西，只会白占结算时间。
        """
        if self._join_readers(drain_budget):
            self._stopping_readers.set()
            return self._join_readers(READER_STOP_GRACE_S)
        return False

    def _wait_job_empty(self, limit_s: float) -> bool:
        """J11：在清理上限内等 `ActiveProcesses == 0`。

        `QueryInformationJobObject` 连续失败超过重试预算（3 次 / 3s，§2.4.2）→ 抛
        `job_query_failed`；**绝不把查询失败当成 0**。
        """
        deadline = time.monotonic() + limit_s
        consecutive_failures = 0
        first_failure: float | None = None
        while True:
            try:
                if self._job.active_processes() == 0:
                    return True
                consecutive_failures = 0
                first_failure = None
            except JobError:
                consecutive_failures += 1
                if first_failure is None:
                    first_failure = time.monotonic()
                if consecutive_failures >= 3 or (time.monotonic() - first_failure) >= 3.0:
                    raise
            if time.monotonic() >= deadline:
                return False
            time.sleep(POLL_INTERVAL_S)


# --------------------------------------------------------------------------
# 入口
# --------------------------------------------------------------------------


def start(spec: LaunchSpec, *, hooks: "LaunchHooks | None" = None) -> ExecutionHandle:
    """J2–J8d：建 Job → 挂起创建 → 入组 → Resume，返回可观测句柄。

    任一步失败都**不会有目标代码运行**，返回的句柄直接携带失败终态；清理失败会覆盖
    成 `cleanup_failed`（原终态进 `original_*`）。本函数不抛异常（内核失败也是终态）。

    `hooks` 是阶段三协调器的三个接缝（J5 落盘、第 9 步提交临界区、进入 cleaning）。
    不传时行为与阶段二完全一致：建 → 挂起 → 入组 → Resume 一气呵成。
    """
    started = time.monotonic()
    try:
        job = job_module.JobObject.create()
    except JobError as exc:
        return _terminal_handle(spec, status="failed_to_start", code=exc.code,
                                detail=exc.detail, started=started)

    try:
        process = job_module.spawn_suspended(
            spec.argv, cwd=spec.cwd, env_block=env_module.environment_block(spec.env),
        )
    except (JobError, env_module.EnvContractError) as exc:
        # 环境块在这里构造失败 = 请求本身有问题（阶段四在请求期就会拒），落 J4 的 spawn。
        code = exc.code if isinstance(exc, JobError) else "spawn"
        # `spawn_suspended` 已经证明了自己创建的进程退出（见其 docstring）；它自己那一步
        # 失败时 `code` 是清理类的码、原原因在 `original_code` 里，这里照 §2.7.4 的
        # cleanup 行落终态，不许把它降级成一句「启动失败、资源干净」。
        original_code = getattr(exc, "original_code", None)
        close_code = _close_job(job)
        if original_code is not None or close_code is not None:
            return _cleanup_failed_handle(
                spec,
                code=code if original_code is not None else close_code,
                detail=str(exc),
                started=started,
                original=("failed_to_start", original_code or code),
            )
        return _terminal_handle(spec, status="failed_to_start", code=code,
                                detail=str(exc), started=started)

    # J5：pid + 创建时间 + 映像路径落盘（fsync）。写不出来 = 崩溃后无法定位这个进程，
    # 所以「记录不了阶段」就不许执行（§2.4.3 J5）。
    if hooks is not None and hooks.on_spawned is not None:
        try:
            hooks.on_spawned(process.pid)
        except BaseException as exc:  # noqa: BLE001 - 接缝里的任何失败都必须收尾
            status, code, detail = _abort_of(exc, default_code="phase_record_failed")
            return _abort_suspended(spec, job, process, base_status=status, base_code=code,
                                    detail=detail, started=started, pid=process.pid)

    try:
        job.assign(process.process_handle)  # J6
    except JobError as exc:
        return _abort_suspended(spec, job, process, base_status="failed_to_start",
                                base_code=exc.code, detail=exc.detail, started=started,
                                pid=process.pid)

    try:
        if hooks is not None and hooks.commit is not None:
            # 第 9 步：提交临界区。`resume` 由接缝在锁内调用，所以「最终检查」与
            # `ResumeThread` 之间不存在可被写入或取消插入的窗口。
            # 交出去的是**一次性代理**：接缝拿到的不是裸的 `process.resume`。
            resume_state = {"phase": "armed"}

            def resume_once() -> None:
                if resume_state["phase"] == "used":
                    raise LaunchAbort(
                        "internal_error", detail="commit 回调二次调用 resume（接缝违约）"
                    )
                if resume_state["phase"] != "armed":
                    raise LaunchAbort(
                        "internal_error", detail="resume 在提交回调之外被调用（接缝违约）"
                    )
                resume_state["phase"] = "used"
                process.resume()

            try:
                hooks.commit(process.pid, resume_once)
            finally:
                # 回调一返回就作废代理：接缝若把它存起来稍后再调，必须立刻炸掉。
                resume_state["phase"] = "closed"
            if not process.resumed:
                raise LaunchAbort("internal_error", detail="提交临界区没有调用 resume（接缝违约）")
        else:
            process.resume()  # J8d
    except BaseException as exc:  # noqa: BLE001 - 同上：取消先赢/检查失败/Resume 失败都要收尾
        if process.resumed:
            # **Resume 之后**抛异常 ≠ 启动失败：目标代码可能已经在跑（甚至已经跑完），
            # 按「未执行」落 `failed_to_start` 就是谎报。这里把句柄交回去，让调用方走
            # 运行期收尾（终止整棵 Job → 有界等清空 → `result_unknown/internal_error`）。
            handle = ExecutionHandle(
                spec, process, job, started=started, pid=process.pid, hooks=hooks
            )
            handle.cancel("internal_error")
            return handle
        status, code, detail = _abort_of(exc, default_code="internal_error")
        return _abort_suspended(spec, job, process, base_status=status, base_code=code,
                                detail=detail, started=started, pid=process.pid)

    return ExecutionHandle(spec, process, job, hooks=hooks)


def _abort_of(exc: BaseException, *, default_code: str) -> tuple[str, str, str]:
    """接缝抛出的异常 → `(status, code, detail)`（未预期异常落 `internal_error`）。"""
    if isinstance(exc, LaunchAbort):
        return exc.status, exc.code, exc.detail or str(exc)
    if isinstance(exc, JobError):
        return "failed_to_start", exc.code, exc.detail or str(exc)
    return "failed_to_start", default_code, f"{type(exc).__name__}: {exc}"


def execute(spec: LaunchSpec) -> ExecutionOutcome:
    """`start()` + `wait()`。测试与探针用；协调器走 `start()` 以便中途取消。"""
    return start(spec).wait()


def _close_job(job: job_module.JobObject) -> str | None:
    """关 Job 句柄，返回失败码（None = 关成功）。失败不当成「资源已处置」。"""
    try:
        job.close()
    except JobError as exc:
        return exc.code
    return None


def _cleanup_failed_handle(
    spec: LaunchSpec,
    *,
    code: str,
    detail: str,
    started: float,
    original: tuple[str, str],
    exit_code: int | None = None,
) -> ExecutionHandle:
    """启动期清理失败的终态句柄（`cleanup_failed` 覆盖原终态，§2.7.4）。

    启动期没有独立的 `cleaning` 阶段（目标代码从未运行），所以 `cleanup_ms` 记 0：
    终止/关句柄的耗时落在 `duration_ms` 里（那是「启动到失败」的全部时间）。
    """
    outcome = _make_outcome(
        request_id=spec.request_id,
        status="cleanup_failed",
        reason="cleanup_failed",
        code=code,
        exit_code=exit_code,
        duration_ms=int((time.monotonic() - started) * 1000),
        cleanup_ms=0,
        stop="launch_failed",
        job_clean=False,
        detail=detail,
        original=original,
        original_exit_code=exit_code,
    )
    return ExecutionHandle(spec, outcome=outcome, started=started)


def _terminal_handle(
    spec: LaunchSpec, *, status: str, code: str, detail: str, started: float,
) -> ExecutionHandle:
    """构造一个「什么都没跑」的终态句柄（父进程还什么都没创建）。"""
    outcome = _make_outcome(
        request_id=spec.request_id,
        status=status,
        reason=_LAUNCH_REASON_BY_CODE.get(code, "launch_failed"),
        code=code,
        exit_code=None,
        duration_ms=int((time.monotonic() - started) * 1000),
        cleanup_ms=0,
        stop="launch_failed",
        detail=detail,
    )
    return ExecutionHandle(spec, outcome=outcome, started=started)


def _abort_suspended(
    spec: LaunchSpec,
    job: job_module.JobObject,
    process: job_module.SuspendedProcess,
    *,
    base_status: str,
    base_code: str,
    detail: str,
    started: float,
    pid: int | None = None,
) -> ExecutionHandle:
    """J4b：证明挂起进程真的退出了，再落终态（§2.4.3 的失败关闭子协议）。

    `TerminateProcess` 返回 0 或 `WaitForSingleObject` 不是 `WAIT_OBJECT_0` → 终态不是
    「启动失败」而是 `cleanup_failed/terminate_failed|wait_failed` + latch（不假装干净）。
    句柄关闭失败同样是清理降级（§2.4.3 J12 覆盖进程 / 线程 / Job 三种句柄）。
    """
    execution_ms = int((time.monotonic() - started) * 1000)
    cleaning_started = time.monotonic()
    failure_code: str | None = None
    terminate_exit_code: int | None = None
    failure_detail = detail
    try:
        terminate_exit_code = process.terminate_checked()
    except JobError as exc:
        failure_code = exc.code
        failure_detail = exc.detail
    try:
        process.close()
    except JobError as exc:
        failure_detail = f"{failure_detail}；{exc.detail}" if failure_detail else exc.detail
        failure_code = failure_code or exc.code
    close_code = _close_job(job)
    if close_code is not None:
        if failure_code is None:
            failure_detail = f"CloseHandle(job) 失败：{close_code}"
        failure_code = failure_code or close_code

    cleanup_ms = int((time.monotonic() - cleaning_started) * 1000)
    if failure_code is not None:
        outcome = _make_outcome(
            request_id=spec.request_id,
            status="cleanup_failed",
            reason="cleanup_failed",
            code=failure_code,
            exit_code=terminate_exit_code,
            duration_ms=execution_ms,
            cleanup_ms=cleanup_ms,
            stop="launch_failed",
            job_clean=False,
            detail=failure_detail,
            original=(base_status, base_code),
            original_exit_code=terminate_exit_code,
        )
    else:
        outcome = _make_outcome(
            request_id=spec.request_id,
            status=base_status,
            reason=_LAUNCH_REASON_BY_CODE.get(base_code, "launch_failed"),
            code=base_code,
            exit_code=terminate_exit_code,
            duration_ms=execution_ms,
            cleanup_ms=cleanup_ms,
            stop="launch_failed",
            detail=failure_detail,
        )
    return ExecutionHandle(spec, outcome=outcome, started=started, pid=pid)


# --------------------------------------------------------------------------
# 启用自检探针（§2.4.1）
# --------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Enablement:
    """执行功能是否可用（启用期结论，不是请求级终态）。"""

    enabled: bool
    code: str | None = None
    detail: str = ""
    outcome: ExecutionOutcome | None = None
    sandbox_disposed: bool | None = None


def probe_spec(config_dir: str, request_id: str) -> tuple[LaunchSpec, env_module.SandboxLayout]:
    """探针的 `LaunchSpec` + 替身布局：与真实执行**同一条代码路径**，只换配方。"""
    layout = env_module.sandbox_layout(config_dir, request_id)
    env_module.create_sandbox(layout)
    system_root = job_module.system_root()
    built = env_module.build_environment(layout, system_root=system_root)
    argv = (os.path.join(system_root, "System32", "cmd.exe"), *PROBE_ARGV_TAIL)
    spec = LaunchSpec(
        request_id=request_id,
        argv=argv,
        cwd=layout.cwd,
        env=built,
        timeout_s=PROBE_TIMEOUT_S,
        stdout_limit_bytes=PROBE_OUTPUT_LIMIT_BYTES,
        stderr_limit_bytes=PROBE_OUTPUT_LIMIT_BYTES,
        model_body_limit_bytes=PROBE_OUTPUT_LIMIT_BYTES,
    )
    return spec, layout


def run_probe(config_dir: str, *, request_id: str | None = None) -> Enablement:
    """跑一次启用自检：建替身 → 构空环境 → 同一套 launcher/Job/完成判定/清理。

    通过条件（§2.4.1）：退出码 0、`ActiveProcesses` 归零。任一不成立 → 不可用（禁止
    「探针失败但继续启用」）。输出只计数不保留。替身删不掉的记警告级，不改结论。
    """
    probe_id = request_id or f"probe-{time.strftime('%Y%m%dT%H%M%S')}-{os.getpid()}"
    try:
        spec, layout = probe_spec(config_dir, probe_id)
    except (env_module.EnvContractError, env_module.SandboxError) as exc:
        return Enablement(enabled=False, code=ENABLE_PROBE_FAILED, detail=f"探针替身准备失败：{exc}")
    except JobError as exc:
        return Enablement(enabled=False, code=exc.code, detail=f"探针准备失败：{exc.detail or exc}")

    outcome = execute(spec)
    disposed = env_module.dispose_sandbox(layout)
    if outcome.status != "completed" or not outcome.job_clean:
        return Enablement(
            enabled=False,
            code=outcome.code if outcome.status != "completed" else ENABLE_PROBE_FAILED,
            detail=(
                f"启用自检失败：{outcome.status}/{outcome.code}"
                f"（退出码 {outcome.exit_code}）——{outcome.detail or '清理未证明完成'}"
            ),
            outcome=outcome,
            sandbox_disposed=disposed,
        )
    return Enablement(enabled=True, detail="启用自检通过", outcome=outcome, sandbox_disposed=disposed)


def check_enablement(config_dir: str, *, probe_request_id: str | None = None) -> Enablement:
    """§2.4.1 的平台前置 → 提权检查 → 自检探针。

    「不具备该保证的平台整体禁用执行功能」，**不得静默退化为普通 `Popen`**；提权
    令牌同理。工作区与保护根重叠的检查属 §2.6.6（需要工作区根，由协调器在启用时
    与本函数结果一起判定），不在本函数里。
    """
    if not job_module.platform_available():
        return Enablement(
            enabled=False,
            code=ENABLE_PLATFORM_UNSUPPORTED,
            detail="本平台没有 Windows Job Object 的生命周期保证，执行功能整体不可用",
        )
    try:
        elevated = job_module.token_is_elevated()
    except (JobError, OSError) as exc:
        return Enablement(
            enabled=False,
            code=ENABLE_PLATFORM_UNSUPPORTED,
            detail=f"无法确认令牌提权状态，按不可用处理：{exc}",
        )
    if elevated:
        return Enablement(
            enabled=False,
            code=ENABLE_ELEVATED_TOKEN,
            detail="应用以提权令牌运行：执行功能整体拒绝启用（§2.4.1）",
        )
    return run_probe(config_dir, request_id=probe_request_id)


# --------------------------------------------------------------------------
# 解码（§2.7.2）：一律 bytes 采集，utf-8 + errors='replace'，不猜 GBK/CP936
# --------------------------------------------------------------------------

_BINARY_UNDECODABLE_RATIO = 0.30


@dataclass(frozen=True, slots=True)
class DecodedOutput:
    """一条流的解码结果（`binary=True` 时 `text` 是 `[binary <N> bytes]`）。"""

    text: str
    total_bytes: int
    binary: bool


def _undecodable_byte_count(raw: bytes) -> int:
    """真正解不出来的**字节数**（§2.7.2 的比例分母是原始字节，不是解码后的字符）。

    `errors="surrogateescape"` 把每个非法字节映射成单独一个 `U+DC80..U+DCFF`，因此
    统计这些代理字符就得到非法字节数；**合法的 `U+FFFD` 文本字符**（`EF BF BD`）是
    正常解码结果，不会被算成解码错误（用 `text.count("\\ufffd")` 会把它误判成二进制）。
    """
    probe = raw.decode("utf-8", errors="surrogateescape")
    return sum(1 for char in probe if "\udc80" <= char <= "\udcff")


def decode_stream(raw: bytes) -> DecodedOutput:
    """§2.7.2：含 NUL 或不可解码字节比例 >30% → 标 `binary_output`，正文替换为占位。"""
    total = len(raw)
    if total == 0:
        return DecodedOutput(text="", total_bytes=0, binary=False)
    if b"\x00" in raw:
        return DecodedOutput(text=f"[binary {total} bytes]", total_bytes=total, binary=True)
    if _undecodable_byte_count(raw) / total > _BINARY_UNDECODABLE_RATIO:
        return DecodedOutput(text=f"[binary {total} bytes]", total_bytes=total, binary=True)
    return DecodedOutput(text=raw.decode("utf-8", errors="replace"), total_bytes=total, binary=False)
