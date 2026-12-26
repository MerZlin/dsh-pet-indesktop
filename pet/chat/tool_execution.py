# -*- coding: utf-8 -*-
"""K5：工具执行的统一语义——deadline / 取消 / 有界重试的公共底座。

**为什么单独一个模块**：执行语义（还剩多少时间、能不能继续、要不要退避）是横切
关注点，`agent_tools.py` 不该继续承接它，文件处理/网络模块也不该各写一套计时与
取消判断。这里只有**纯机制**，没有任何工具知识：

1. **deadline 用单调时钟**（`time.monotonic`，可注入），有效预算取"回合剩余"与
   "工具自报上限"的**最小值**（:meth:`Deadline.clip` / :meth:`Deadline.from_limits`）。
2. **取消是合作的**：线程本地执行作用域（:func:`execution_scope`）里放着真实的
   `threading.Event`；循环/分页/网络读里调用 :func:`checkpoint` 才知道有没有人按停。
   **不杀线程、不假装超时**：不会合作的同步动作只由注册表做"执行前检查 + 完成后
   如实标记"，绝不会出现"后台还在写、界面报取消成功"。
3. **状态码统一**（下面那组常量）：取消 `tool_cancelled`、超时 `tool_timeout`；
   停不下来但**已经做完**的动作标成 `*_finishing`——结果照真（做完了就是做完了），
   只是说清"是停下之后才做完的"。审计、工作记录与进度行用的是同一组码。
4. **有界重试策略**（:class:`RetryPolicy`）：指数退避 + 有界 jitter，只给明确的
   幂等读取用；重试允许的失败种类由**网络层**判定（它才知道是传输失败还是 4xx），
   这里只负责"等多久、最多几次、能不能等"。

调用方式（工具内部，不需要改 handler 签名）::

    tool_execution.checkpoint()          # 循环里；没有作用域时是无害的 no-op
    if tool_execution.cancel_requested(): ...
    left = tool_execution.remaining_seconds()   # None = 没有预算

作用域由 `ToolRegistry.run_stream` 建立并负责清理；直接调用 handler 的旧路径
（测试、脚本、其它模块）没有作用域，检查点全部退化成空操作——旧调用逐字节不变。
"""

from __future__ import annotations

import random
import threading
import time
from dataclasses import dataclass
from typing import Callable

#: 工具声明的取消方式。
#: - ``cooperative``：工具在循环/分页/网络读里调 :func:`checkpoint`，可以中途停；
#: - ``precheck``：同步原子动作（受控执行等），只能在**执行前**检查，做完后才如实标记。
CANCEL_COOPERATIVE = 'cooperative'
CANCEL_PRECHECK = 'precheck'
CANCEL_MODES = (CANCEL_COOPERATIVE, CANCEL_PRECHECK)

#: 统一状态码（审计 / 工作记录 / 进度行共用同一组，绝不各说一套）。
CODE_CANCELLED = 'tool_cancelled'
CODE_TIMEOUT = 'tool_timeout'
CODE_CANCELLED_FINISHING = 'tool_cancelled_finishing'
CODE_TIMEOUT_FINISHING = 'tool_timeout_finishing'
#: 停下类（动作**没有**完成）。
STOP_CODES = frozenset({CODE_CANCELLED, CODE_TIMEOUT})
#: 收尾类（动作**已经**完成，只是停下来的指令来得更早）。
FINISHING_CODES = frozenset({CODE_CANCELLED_FINISHING, CODE_TIMEOUT_FINISHING})

#: 取消/超时的固定文案。位置在工具结果里，因此必须说清"已经做过的不会回滚"。
CANCEL_TEXT = (
    '这一轮已经停止：在检查点停下了，没有继续做下去；'
    '停下之前已经做出的改动不会回滚（需要的话请让我核对当前状态）。'
)
TIMEOUT_TEXT = (
    '这一轮的时间预算用完了（超时），在检查点停下了，没有继续做下去；'
    '停下之前已经做出的改动不会回滚。'
)


class ExecutionStop(Exception):
    """执行被中止（取消或超时）。注册表把它翻成 ``ToolOutcome``，不炸对话。"""

    code = CODE_CANCELLED

    def __init__(self, message: str = ''):
        text = str(message or '')
        super().__init__(text)
        self.message = text


class ToolCancelled(ExecutionStop):
    """用户取消（或回合已被撤销）。"""

    code = CODE_CANCELLED


class ToolTimeout(ExecutionStop):
    """时间预算用完了。"""

    code = CODE_TIMEOUT


# ---------------------------------------------------------------- deadline

class Deadline:
    """一个**绝对**的时间预算（构造时起算，单调时钟，可注入）。

    ``clock`` 必须返回单调递增的秒数（默认 ``time.monotonic``）；测试注入替身即可
    在零等待的前提下证明"超时会发生"，不需要 sleep。
    """

    __slots__ = ('_clock', '_started', '_limit')

    def __init__(self, seconds, *, clock: Callable[[], float] | None = None):
        self._clock = clock or time.monotonic
        if seconds is None:
            self._started = None
            self._limit = None
        else:
            self._limit = max(0.0, float(seconds))
            self._started = self._clock()

    @property
    def limit(self) -> float | None:
        return self._limit

    def remaining(self) -> float | None:
        """还剩多少秒；``None`` = 没有预算。"""
        if self._limit is None:
            return None
        return self._limit - (self._clock() - self._started)

    def expired(self) -> bool:
        left = self.remaining()
        return left is not None and left <= 0.0

    def clip(self, seconds) -> 'Deadline':
        """取最小值：``seconds`` 为 ``None`` 时原样返回（工具不额外限时）。"""
        if seconds is None:
            return self
        if self._limit is None:
            return Deadline(seconds, clock=self._clock)
        left = self.remaining()
        if left is None or left <= 0.0:
            return self  # 已经过期：保持"过期"，不要因为别人给了大预算就复活
        return Deadline(min(float(seconds), left), clock=self._clock)

    @classmethod
    def from_limits(cls, *limits, clock: Callable[[], float] | None = None) -> 'Deadline | None':
        """把若干秒数合成一个预算（取最小值）；全为 ``None`` 时返回 ``None``。"""
        values = [float(item) for item in limits if item is not None]
        if not values:
            return None
        return cls(min(values), clock=clock)


# ---------------------------------------------------------------- 执行作用域

@dataclass(frozen=True)
class ActiveTool:
    """进程内"正在跑的一条工具"的归属快照（停止提示按它决定说谁的话）。

    ``cancel_id`` 是它所在回合那个 ``threading.Event`` 的身份（不是内容）：停止按钮
    只有拿到**同一个**事件对象，才能确认"这条工具属于我要停的那个回合"。只靠
    "进程里只有一条在跑"来判断，会在两个窗口/调度器并发时播报别人的工具名。
    """

    tool: str
    cancel_mode: str = CANCEL_PRECHECK
    cancel_id: int = 0
    turn: str = ''


class _Scope:
    """一次工具执行的上下文（线程本地，不做跨线程共享）。"""

    __slots__ = ('cancel', 'deadline', 'retry', 'tool', 'cancel_mode', 'turn')

    def __init__(self, *, cancel, deadline, retry, tool, cancel_mode, turn=''):
        self.cancel = cancel
        self.deadline = deadline
        self.retry = retry
        self.tool = tool
        self.cancel_mode = cancel_mode
        self.turn = str(turn or '')

    def __repr__(self) -> str:  # pragma: no cover - 仅调试用
        return (f'_Scope(tool={self.tool!r}, cancel_mode={self.cancel_mode!r}, '
                f'deadline={self.deadline!r})')


_LOCAL = threading.local()
_ACTIVE_LOCK = threading.Lock()
#: 进程内"正在跑什么工具"，按线程登记**归属**（工具名 + 取消方式 + 该回合的取消事件身份
#: + 回合 id）。停止按钮要用它说真话，而且只能说**自己那个回合**的话。
_ACTIVE: dict[int, ActiveTool] = {}


class _ScopeContext:
    """``execution_scope`` 的实现体：用 ``__enter__``/``__exit__`` 而不是生成器上下文。

    原因很直接：这个作用域**每次工具调用**都要进出一次。``@contextlib.contextmanager``
    实测比手写类慢 3–4 倍（两万多文件的遍历里检查点也要读它建立的作用域），
    换成一个薄类之后单次进出从 ~2.8 µs 降到 ~0.7 µs。
    """

    __slots__ = ('_scope', '_previous', '_ident', '_registered', '_done')

    def __init__(self, scope: _Scope):
        self._scope = scope
        self._previous = None
        self._ident = 0
        self._registered = False
        self._done = False

    def __enter__(self):
        scope = self._scope
        self._previous = getattr(_LOCAL, 'scope', None)
        _LOCAL.scope = scope
        self._ident = threading.get_ident()
        self._registered = bool(scope.tool)
        if self._registered:
            with _ACTIVE_LOCK:
                _ACTIVE[self._ident] = ActiveTool(
                    tool=scope.tool, cancel_mode=scope.cancel_mode,
                    cancel_id=(id(scope.cancel) if scope.cancel is not None else 0),
                    turn=scope.turn)
        return scope

    def __exit__(self, exc_type, exc, tb):
        if self._done:      # 幂等：被重复退出也不许把别人的作用域清掉
            return False
        self._done = True
        if self._registered:
            with _ACTIVE_LOCK:
                _ACTIVE.pop(self._ident, None)
        _LOCAL.scope = self._previous
        return False


def execution_scope(*, cancel_event=None, deadline=None, retry=None,
                    tool: str = '', cancel_mode: str = CANCEL_PRECHECK, turn: str = '') -> _ScopeContext:
    """建立一次工具执行的作用域（嵌套时内层为准，退出时恢复外层）。

    ``tool`` 非空时同时登记到进程级"正在跑的工具"表里（含该回合的 cancel_event 身份与
    回合 id，停止提示据此判断"这条工具属于谁"），退出时清掉；异常路径同样清理。
    """
    return _ScopeContext(_Scope(
        cancel=cancel_event, deadline=deadline, retry=retry,
        tool=str(tool or ''), cancel_mode=str(cancel_mode or CANCEL_PRECHECK), turn=turn))


def current_scope() -> _Scope | None:
    return getattr(_LOCAL, 'scope', None)


def active_tool() -> dict[int, ActiveTool]:
    """进程内正在执行的工具（线程号 → :class:`ActiveTool`）；没有则空字典。"""
    with _ACTIVE_LOCK:
        return dict(_ACTIVE)


def active_tools_for(cancel_event) -> tuple:
    """**属于这个取消事件**的活动工具（没有归属信息 → 空元组，调用方保持静默）。"""
    if cancel_event is None:
        return ()
    wanted = id(cancel_event)
    with _ACTIVE_LOCK:
        return tuple(record for record in _ACTIVE.values() if record.cancel_id == wanted)


def cancel_requested() -> bool:
    """当前作用域里是否已被要求停止（没有作用域 → ``False``）。"""
    scope = current_scope()
    return bool(scope is not None and scope.cancel is not None and scope.cancel.is_set())


def remaining_seconds() -> float | None:
    """当前作用域还剩多少秒；没有作用域或没有预算 → ``None``。"""
    scope = current_scope()
    if scope is None or scope.deadline is None:
        return None
    return scope.deadline.remaining()


def current_retry_policy():
    """当前作用域声明的重试策略（没有 → ``None``，即不重试）。"""
    scope = current_scope()
    return None if scope is None else scope.retry


def checkpoint(what: str = '') -> None:
    """循环/分页/网络读里的检查点：取消 → 抛 :class:`ToolCancelled`，超时 → 抛 :class:`ToolTimeout`。

    没有执行作用域时是**空操作**：直接调用 handler 的旧路径（测试、脚本）行为不变。
    """
    scope = current_scope()
    if scope is None:
        return
    if scope.cancel is not None and scope.cancel.is_set():
        raise ToolCancelled(CANCEL_TEXT if not what else f'{CANCEL_TEXT}（{what}）')
    if scope.deadline is not None and scope.deadline.expired():
        raise ToolTimeout(TIMEOUT_TEXT if not what else f'{TIMEOUT_TEXT}（{what}）')


def sleep(seconds) -> bool:
    """可被取消的等待；返回是否**睡满**（取消或预算不够 → 立刻 ``False``）。

    重试退避用它，因此"取消/超时不许被退避绕过"只有一处实现。
    """
    try:
        seconds = max(0.0, float(seconds or 0.0))
    except (TypeError, ValueError):
        seconds = 0.0
    scope = current_scope()
    if scope is None:
        if seconds:
            time.sleep(seconds)
        return True
    if scope.cancel is not None and scope.cancel.is_set():
        return False
    left = scope.deadline.remaining() if scope.deadline is not None else None
    if left is not None and left <= seconds:
        return False
    if scope.cancel is not None:
        return not scope.cancel.wait(seconds)
    if seconds:
        time.sleep(seconds)
    return True


# ---------------------------------------------------------------- 有界重试

@dataclass(frozen=True)
class RetryPolicy:
    """有界重试策略：最多几次、退避多长、抖动多大、**愿意等多久**。

    两个上限管的是两件事，别混：

    - ``max_delay`` 只管**本地算出来的指数退避**（0.5 → 1 → 2 …封顶）；
    - ``max_wait`` 管"**服务端**要求我等多长时间"（``Retry-After``）。服务端的等待
      不会被 ``max_delay`` 截短——那是它自己的节奏；超过 ``max_wait`` 就直接放弃
      自动重试并如实说明（``retry_after_too_long``），不偷偷等一小会儿再打一次。

    只描述"怎么退避"，**允许重试哪些失败**由网络层判定（见
    ``network_policy.RETRYABLE_HTTP`` 与传输失败）：写文件、执行命令、4xx、用户取消
    永远不会走到这里。``max_attempts`` 是**总尝试次数**（含第一次）。
    """

    max_attempts: int = 3
    base_delay: float = 0.5
    max_delay: float = 4.0
    jitter: float = 0.25
    max_wait: float = 10.0

    def __post_init__(self):
        if isinstance(self.max_attempts, bool) or int(self.max_attempts) < 1:
            raise ValueError('max_attempts 必须是 ≥1 的整数')
        if self.max_attempts > 5:
            raise ValueError('max_attempts 有上限（5 次），不许把重试配成打接口')
        if float(self.base_delay) < 0.0:
            raise ValueError('base_delay 不能为负')
        if float(self.max_delay) < float(self.base_delay):
            raise ValueError('max_delay 不能小于 base_delay')
        if not (0.0 <= float(self.jitter) <= 1.0):
            raise ValueError('jitter 必须在 0..1 之间')
        if float(self.max_wait) < 0.0:
            raise ValueError('max_wait 不能为负')

    def delay_for(self, attempt: int, *, retry_after=None, rand=None) -> float:
        """第 ``attempt`` 次失败之后该等多久（秒）。

        - ``retry_after`` 给定时**原样返回服务端要的时长**（不加抖动、不按
          ``max_delay`` 截短）：够不够等由 :mod:`network_policy` 用它跟 ``max_wait``
          与剩余预算比；不够就放弃自动重试，而不是"等一小会儿再打一次"；
        - 否则按 ``base_delay × 2^(attempt-1)`` 指数退避、先封顶再加**有界**抖动
          （``rand(low, high)``，默认 ``random.uniform``）。
        """
        if retry_after is not None:
            return max(0.0, float(retry_after))
        try:
            step = max(1, int(attempt))
        except (TypeError, ValueError):
            step = 1
        raw = float(self.base_delay) * (2.0 ** (step - 1))
        capped = min(raw, float(self.max_delay))
        jitter = float(self.jitter)
        if jitter <= 0.0 or capped <= 0.0:
            return max(0.0, capped)
        pick = rand or random.uniform
        return max(0.0, float(pick(capped * (1.0 - jitter), capped * (1.0 + jitter))))


#: 重试原因 → 中文短标签（进结果与审计，只进码不进正文/URL）。
RETRY_REASON_TEXT = {
    'transport': '传输失败',
    'http_429': 'HTTP 429',
    'http_503': 'HTTP 503',
}


@dataclass(frozen=True)
class RetryReport:
    """一次（可能是重试过的）网络读取的重试台账。

    **四种收口都有同一份**：成功（``stopped=False``）、最终失败、被取消、预算耗尽
    （后三者 ``stopped=True``，并且随异常一起交回调用方）。字段是**有界**的：
    只有次数、原因码与等待时长，没有 URL、没有正文、没有响应头。
    """

    attempts: int = 1
    reasons: tuple = ()
    delays: tuple = ()
    stopped: bool = False
    stop_reason: str = ''

    @property
    def retried(self) -> bool:
        return int(self.attempts) > 1

    def as_meta(self) -> dict:
        """给工具结果/审计的元信息：**只有次数与原因码**，没有 URL、没有正文。"""
        meta = {
            'attempts': int(self.attempts),
            'reasons': [str(item) for item in self.reasons],
            'stopped': bool(self.stopped),
        }
        if self.stop_reason:
            meta['stop_reason'] = str(self.stop_reason)
        return meta

    def note(self) -> str:
        """结果尾部的一句中文（没有重试 → 空串，旧文案逐字不变）。"""
        if not self.retried:
            return ''
        labels = [RETRY_REASON_TEXT.get(str(reason), str(reason)) for reason in self.reasons]
        unique = []
        for label in labels:
            if label not in unique:
                unique.append(label)
        detail = '、'.join(unique) if unique else '未知原因'
        return f'（试了 {int(self.attempts)} 次才成功：{detail}）'
