# -*- coding: utf-8 -*-
"""`ask_user` 内核：agent 卡住时向用户提一个问题，并**有界地**等一个回答。

对比结论见 `.scratch/assistant-45-completion/HARNESS-GAP-2026-10-31.md`（21 维里
``ask_user`` 明确为「无」）：第一梯队 harness 都有「agent 卡住时问一句」的能力，而
在此之前我们只能靠模型自己在正文里问、然后整轮结束——用户读到一段问句、想答又
只能等下一轮。本模块只做**内核 + 工具**，不碰界面；界面把回答交进来即可。

## 它不是第二个确认框

确认框问的是「**许不许我动这个东西**」（权限），`ask_user` 问的是「**这件事你指的是
哪一个**」（信息）。所以：

- 不读授权档位、不替代 `destructive_refusal`、不新增审批字段，**不绕过任何既有权限
  模型**：问到答案之后，模型要动手仍然要么本来就有权限，要么照样过既有的确认门；
- 没有「默认答案」：**没人答就等于没拿到信息**，绝不替用户猜一个（fail-closed）。

## 四种收尾（每一种都有用例，见 `tests/test_agent_ask_user.py`）

1. **有人接**（装配方注入了呈现器）：阻塞等回答；回答到达、用户点停止、回合预算用尽
   三种事件谁先到就谁先收口；
2. **没人接**（测试 / 角色扮演 / 任何还没接界面的装配点）：**立刻**拒绝，给一句人话 +
   稳定原因码 :data:`CODE_NO_SURFACE`，既不挂死也不静默返回空；
3. **自己等超时**：:data:`CODE_TIMEOUT`，正文说「没等到回答」，不是无限等；
4. **回合被取消**：抛 :class:`pet.chat.tool_execution.ToolCancelled`——注册表把它翻成
   ``tool_cancelled``，与其它协作式工具**同一套**取消语义（终态归到「这一轮停了」，
   界面不该显示成「没成功」）。

无论哪一条路，离开时都**不留下悬挂的等待对象**：票据会从挂起表里摘掉并关门，迟到的
回答/关门一律返回 ``False`` 且不改变结论（用户点了两下、卡片关掉之后又点了一下）。

## 有界

问题长度、选项数量、单个选项长度、回答长度、**同时挂起的提问数量**、等待时长全部
有硬上限（下面那组常量），超了要么拒绝（并把实际值与上限写清，模型一轮就能改对），
要么截断并留下可见标记。上限不是配置项：本模块不认识任何偏好键。

## 等待不是忙等

主等待挂在 ``threading.Event`` 上（回答到达即醒，0 轮询）；另外为了在「叫停的人没有
通知我们」时也能收尾，做了一次**有界退避重检**（:data:`PROBE_FIRST_S` →
:data:`PROBE_MAX_S`）：1 秒的等待实测 8–9 次 ``Event.wait``，进程 CPU ≈ 0（见
``docs/PR-REPORT-ASK-USER-2026-10-31.md`` 的「性能分析」）。下一批接线之后，停止按钮
可以调 :func:`cancel_pending` 拿到 **0 延迟**的取消通道；退避重检只是兜底。

## 呈现器契约（下一批接线要遵守的三条）

- 在**工具线程**上被调用（不是 GUI 线程），所以只能「投递 + 立刻返回」，不许在里面
  等用户（那会把工具线程和 GUI 线程一起卡住）；
- 回答由**任何线程、任何时刻**交回来：``ticket.answer(文本)``；
- 卡片被销毁 / 回合切走 / 用户关掉面板 → ``ticket.close(原因)``。
  不关也不会挂死（自己等超时或回合被取消时会收口），但会让用户看到一个已经无效的卡片。
"""

from __future__ import annotations

import logging
import os
import threading
from dataclasses import dataclass

from . import tool_execution as tx

log = logging.getLogger(__name__)

# ---------------------------------------------------------------- 硬上限

#: 问题正文字符上限。超了**拒绝**（不是截断）：截断会让用户看到半句话，而模型有答案
#: 可改——它一轮就能把问题压到一句。
MAX_QUESTION_CHARS = 300
#: 选项个数上限。超了拒绝：一次问 7 个以上的选择题，用户选不动，模型也该先收敛。
MAX_OPTIONS = 6
#: 单个选项的字符上限。超了**截断**（带省略号）：它是按钮文字，截断不影响语义。
MAX_OPTION_CHARS = 80
#: 回答正文字符上限。用户粘一大段进来时截断（带可见标记），不把 planner 挤爆。
MAX_ANSWER_CHARS = 2000
#: 同时挂起的提问数上限（进程级）。超了**立刻拒绝**，不排队、不阻塞。
MAX_PENDING = 3

#: 等一个回答的默认预算（秒）与上下限。``timeout_s`` 是模型能填的参数，所以只夹取。
DEFAULT_TIMEOUT_S = 120.0
MIN_TIMEOUT_S = 1.0
MAX_TIMEOUT_S = 300.0

#: 取消探针：首个间隔与封顶（秒）。**退避重检**，不是固定间隔轮询。
PROBE_FIRST_S = 0.02
PROBE_MAX_S = 0.25

# ---------------------------------------------------------------- 原因码

#: 没人接（没有注入呈现器 / 呈现器不可调用）。
CODE_NO_SURFACE = 'ask_no_surface'
#: 自己等超时了（没等到回答）。
CODE_TIMEOUT = 'ask_timeout'
#: 呈现器自己炸了（界面侧异常）。
CODE_PRESENT_FAILED = 'ask_present_failed'
#: 界面被关掉 / 回合切走，回答不会再来了。
CODE_SURFACE_CLOSED = 'ask_surface_closed'
#: 同时挂起的提问数超过上限。
CODE_TOO_MANY_PENDING = 'ask_too_many_pending'
#: 问题超长。
CODE_QUESTION_TOO_LONG = 'ask_question_too_long'
#: 问题为空。
CODE_EMPTY_QUESTION = 'ask_empty_question'
#: 选项超个数 / 形态不对。
CODE_TOO_MANY_OPTIONS = 'ask_too_many_options'
CODE_BAD_OPTIONS = 'ask_bad_options'
#: 用户交了空白（没给出内容）。
CODE_EMPTY_ANSWER = 'ask_empty_answer'

# ---------------------------------------------------------------- 等待判定

#: :func:`_wait` 的判定结果。
VERDICT_ANSWERED = 'answered'
VERDICT_CLOSED = 'closed'
VERDICT_CANCELLED = 'cancelled'
VERDICT_TURN_TIMEOUT = 'turn_timeout'
VERDICT_ASK_TIMEOUT = 'ask_timeout'

# ---------------------------------------------------------------- 挂起表

_PENDING: dict[int, 'AskTicket'] = {}
_PENDING_LOCK = threading.Lock()
#: 退避重检的次数（诊断计数，只供性能结论取用；不进任何界面/审计/日志）。
_PROBE_COUNT = 0


def pending_count() -> int:
    """当前挂起的提问数（进程级）。用例与性能结论用它证明「不留悬挂对象」。"""
    with _PENDING_LOCK:
        return len(_PENDING)


def pending_tickets() -> tuple:
    """当前挂起的票据（只读快照）。下一批的停止按钮 / 面板销毁用它批量关门。"""
    with _PENDING_LOCK:
        return tuple(_PENDING.values())


def probe_count() -> int:
    """累计的退避重检次数（诊断用；单调递增，永不参与判断）。"""
    return _PROBE_COUNT


def cancel_pending(cancel_event, reason: str = '') -> int:
    """把**属于这个取消事件**的挂起提问全部关门，返回关了几个。

    这是下一批接线的 **0 延迟**取消通道：停止按钮在置位 ``cancel_event`` 之后再调一次
    它，等待中的工具立刻收口（不依赖下面的退避重检）。``cancel_event`` 必须是那个
    ``threading.Event`` 本身（按**身份**比对，不按内容/相等性）——只有同一个对象才能
    证明「这条提问属于我要停的那个回合」。``None`` → 什么都不关（不许猜）。
    """
    if cancel_event is None:
        return 0
    closed = 0
    for ticket in pending_tickets():
        if ticket.cancel_event is not cancel_event:
            continue
        if ticket.cancel(str(reason or '') or 'cancelled'):
            closed += 1
    return closed


def _note_probe() -> None:
    global _PROBE_COUNT
    _PROBE_COUNT = int(_PROBE_COUNT) + 1


# ---------------------------------------------------------------- 数据形状

@dataclass(frozen=True)
class AskQuestion:
    """一次提问的**可见内容**（交到呈现器手上；界面只读它，不读票据内部状态）。"""

    request_id: str
    question: str
    options: tuple = ()
    timeout_s: float = DEFAULT_TIMEOUT_S
    turn: str = ''

    def render(self) -> str:
        """纯文本渲染（没有界面时的兜底，也是用例里的可读断言面）。"""
        lines = [self.question]
        for index, option in enumerate(self.options, start=1):
            lines.append(f'  {index}. {option}')
        return '\n'.join(lines)


@dataclass(frozen=True)
class AskResult:
    """内核的收口结果。``text`` 是**未加**不可信标记的原文（注册表会统一套信封）。

    ``detail`` 只放可以上界面的事实（「收到回答（12 字）」这类），不放问题/回答正文
    ——播报行会随回答落盘，正文属于隐私（与 ``agent_progress`` 的既有口径一致）。
    """

    ok: bool
    text: str
    code: str = ''
    detail: str = ''


class AskTicket:
    """一次挂起中的提问的**唯一把手**：内核拿它等，呈现器拿它回答 / 关门。

    三条硬规矩：

    1. **只认第一个结论**：``answer()`` / ``close()`` 只有第一次返回 ``True``，之后
       一律 ``False`` 且不改变结论（用户连点两下、卡片关掉之后又点了一下都走这条）；
    2. **回答可以来自任何线程**（GUI 线程最自然）：内部只有一把小锁保护字段，
       唤醒用的是 ``Event.set()``；
    3. **不许拿它当同步原语在 GUI 线程上等**：``wait_slice`` 是内核对内的等待入口，
       界面一调就会卡住自己的事件循环。
    """

    __slots__ = ('question', 'request_id', 'turn', 'cancel_event',
                 '_event', '_value', '_reason', '_lock', '_closed', '_cancelled')

    def __init__(self, question: AskQuestion, *, cancel_event=None):
        self.question = question
        self.request_id = question.request_id
        self.turn = question.turn
        #: 归属的取消事件（**身份**比对用；下一批的 0 延迟取消通道靠它）。
        self.cancel_event = cancel_event
        self._event = threading.Event()
        self._value = ''
        self._reason = ''
        self._lock = threading.Lock()
        self._closed = False
        self._cancelled = False

    # ---- 呈现器用 ----
    def answer(self, value) -> bool:
        """交回用户的回答（原样字符串）。已经收尾过的提问 → ``False``。"""
        text = str(value if value is not None else '')
        with self._lock:
            if self._closed:
                return False
            self._value = text
            self._closed = True
        self._event.set()
        return True

    def close(self, reason: str = '') -> bool:
        """关门（面板销毁 / 回合切走 / 用户点了停止）。已经收尾过的 → ``False``。"""
        with self._lock:
            if self._closed:
                return False
            self._reason = str(reason or '') or 'closed'
            self._closed = True
        self._event.set()
        return True

    def cancel(self, reason: str = '') -> bool:
        """**取消式**关门：语义是「这一轮停了」，不是「界面没了」。

        与 :meth:`close` 的区别只在收口结论：``cancel`` 让工具返回
        ``tool_cancelled``（与其它协作式工具同一套取消语义），``close`` 返回
        ``ask_surface_closed``（界面没了，但回合还在）。下一批的停止按钮用这个；
        只调 :meth:`close` 也能收口（不会挂死），只是模型会读到「卡片被撤下」。
        """
        with self._lock:
            if self._closed:
                return False
            self._reason = str(reason or '') or 'cancelled'
            self._cancelled = True
            self._closed = True
        self._event.set()
        return True

    # ---- 观察面（只读；界面画「等待中」时用） ----
    @property
    def closed(self) -> bool:
        with self._lock:
            return self._closed

    @property
    def cancelled(self) -> bool:
        with self._lock:
            return self._cancelled

    @property
    def answered(self) -> bool:
        with self._lock:
            return self._closed and not self._cancelled and not self._reason

    @property
    def value(self) -> str:
        with self._lock:
            return self._value

    @property
    def reason(self) -> str:
        with self._lock:
            return self._reason

    # ---- 内核用 ----
    def wait_slice(self, seconds) -> bool:
        """等一小段（被回答/关门唤醒就立刻返回 ``True``）。**只给内核调。**"""
        try:
            seconds = max(0.0, float(seconds))
        except (TypeError, ValueError):
            seconds = 0.0
        return bool(self._event.wait(seconds))


# ---------------------------------------------------------------- 入参整理

def clamp_timeout(value) -> float:
    """``timeout_s`` 夹到 ``[MIN_TIMEOUT_S, MAX_TIMEOUT_S]``；坏值 → 默认值。

    布尔与数字字符串都不收（``True`` 会被 ``float()`` 读成 1 秒，那是笔误不是意图）。
    """
    if isinstance(value, bool) or value is None:
        return DEFAULT_TIMEOUT_S
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        return DEFAULT_TIMEOUT_S
    if seconds != seconds or seconds in (float('inf'), float('-inf')):  # NaN / inf
        return DEFAULT_TIMEOUT_S
    return max(MIN_TIMEOUT_S, min(MAX_TIMEOUT_S, seconds))


def _clean_question(value) -> str:
    return str(value if value is not None else '').strip()


def _clean_options(value) -> tuple:
    """把 ``options`` 整理成元组；形态不对 → 抛 :class:`_Refused`。"""
    if value is None:
        return ()
    if isinstance(value, str):
        items = [value]
    elif isinstance(value, (list, tuple)):
        items = list(value)
    else:
        raise _Refused(CODE_BAD_OPTIONS,
                       '选项得是一个字符串数组（比如 ["蓝", "红"]），现在给的是 '
                       f'{type(value).__name__}，所以这次没有问。')
    cleaned = []
    for item in items:
        text = str(item if item is not None else '').strip()
        if not text:
            continue
        if len(text) > MAX_OPTION_CHARS:
            text = text[:MAX_OPTION_CHARS - 1] + '…'
        cleaned.append(text)
    return tuple(cleaned)


class _Refused(Exception):
    """内核自己判定的拒绝（参数越界 / 没人接 / 超上限）。注册表侧翻成 ``ToolOutcome``。"""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = str(code or '')
        self.message = str(message or '')


# ---------------------------------------------------------------- 等待

def _wait(ticket: AskTicket, *, cancel_event, deadline, ask_deadline) -> tuple:
    """等一个回答。返回 ``(判定, 载荷)``，**绝不无限等**。

    三个唤醒源共用同一个 ``Event``（回答 / 关门），取消与回合预算靠**有界退避重检**
    察觉：首个间隔 :data:`PROBE_FIRST_S`，之后翻倍、封顶 :data:`PROBE_MAX_S`。
    这样「叫停的人没通知我们」也能收尾，而每次等待都是 ``Event.wait``（0 CPU 空转）。
    """
    probe = PROBE_FIRST_S
    while True:
        if ticket.closed:
            if ticket.answered:
                return VERDICT_ANSWERED, ticket.value
            # 取消式关门 / 取消事件已经置位：都是"这一轮停了"，结论必须一致
            if ticket.cancelled or (cancel_event is not None and cancel_event.is_set()):
                return VERDICT_CANCELLED, ''
            return VERDICT_CLOSED, ticket.reason
        if cancel_event is not None and cancel_event.is_set():
            return VERDICT_CANCELLED, ''
        left_ask = ask_deadline.remaining() if ask_deadline is not None else None
        left_scope = deadline.remaining() if deadline is not None else None
        if left_ask is not None and left_ask <= 0.0:
            return VERDICT_ASK_TIMEOUT, ''
        if left_scope is not None and left_scope <= 0.0:
            return VERDICT_TURN_TIMEOUT, ''
        slice_s = probe
        for limit in (left_ask, left_scope):
            if limit is not None:
                slice_s = min(slice_s, limit)
        _note_probe()
        ticket.wait_slice(max(0.0, slice_s))
        probe = min(PROBE_MAX_S, probe * 2.0)


# ---------------------------------------------------------------- 主入口

def _render_answered(question: str, options: tuple, answer: str) -> str:
    lines = [f'我问了：「{question}」']
    if options:
        lines.append('我给的选项：' + ' / '.join(options))
    lines.append(f'用户回答：{answer}')
    return '\n'.join(lines)


def ask(presenter, question, options=(), *, cancel_event=None, deadline=None,
        timeout_s=None, turn: str = '') -> AskResult:
    """问一句并等回答（内核入口）。参数与收尾语义见模块文档。

    ``cancel_event`` / ``deadline`` 省略时从**当前执行作用域**取（`run_stream` 建的
    那个，与 :func:`pet.chat.tool_execution.checkpoint` 同源）；显式传入的值优先。
    所以直接调 handler 的旧路径（测试、脚本）没有作用域，也不会莫名被"取消"。
    """
    scope = tx.current_scope()
    if cancel_event is None and scope is not None:
        cancel_event = scope.cancel
    if deadline is None and scope is not None:
        deadline = scope.deadline

    try:
        return _ask_guarded(presenter, question, options,
                            cancel_event=cancel_event, deadline=deadline,
                            timeout_s=timeout_s, turn=turn)
    except _Refused as refusal:
        return AskResult(False, refusal.message, refusal.code)


def _ask_guarded(presenter, question, options, *, cancel_event, deadline,
                 timeout_s, turn) -> AskResult:
    # 未开始就已取消/超预算：一个字节都不动，也不弹问题（与注册表的
    # `_stop_before_start` 同一口径，这里再做一次是因为内核也可能被直接调用）。
    if cancel_event is not None and cancel_event.is_set():
        raise tx.ToolCancelled(tx.CANCEL_TEXT)
    if deadline is not None and deadline.expired():
        raise tx.ToolTimeout(tx.TIMEOUT_TEXT)

    text = _clean_question(question)
    if not text:
        raise _Refused(CODE_EMPTY_QUESTION,
                       '没有给出要问的问题，所以这次没有问。把要问的那一句话放在 '
                       'question 里再叫我一次。')
    if len(text) > MAX_QUESTION_CHARS:
        raise _Refused(
            CODE_QUESTION_TOO_LONG,
            f'问题太长了（{len(text)} 字，上限 {MAX_QUESTION_CHARS} 字），所以这次没有问。'
            '把问题压到一句能读的话再问一次；细节可以放到 options 里当选项。')
    picked = _clean_options(options)
    if len(picked) > MAX_OPTIONS:
        raise _Refused(
            CODE_TOO_MANY_OPTIONS,
            f'选项太多了（{len(picked)} 个，上限 {MAX_OPTIONS} 个），所以这次没有问。'
            '先自己收敛到最关键的几个选项，再问一次。')

    if not callable(presenter):
        # 没人接：绝不挂死、绝不返回空。文案必须**可行动**——模型读完就知道下一步。
        raise _Refused(
            CODE_NO_SURFACE,
            '现在没有地方能弹这个问题（这条路径上没人能回答：无人值守、定时任务、'
            '或者在还没接界面的环境里跑），所以这次**没有等你回答**，也没有留下任何'
            '在等的东西。别重复再问：按最合理的理解继续做，把需要我确认的点写进'
            '最终回复里，用户下一轮会告诉你。')

    budget = clamp_timeout(timeout_s)
    ask_deadline = tx.Deadline(budget)
    request_id = os.urandom(8).hex()
    prepared = AskQuestion(request_id=request_id, question=text, options=picked,
                           timeout_s=budget, turn=str(turn or ''))
    ticket = AskTicket(prepared, cancel_event=cancel_event)
    with _PENDING_LOCK:
        if len(_PENDING) >= MAX_PENDING:
            raise _Refused(
                CODE_TOO_MANY_PENDING,
                f'现在已经有 {len(_PENDING)} 个问题在等你回答（上限 {MAX_PENDING} 个），'
                '这一个**没有弹出来**。先回答上一个，或者别一次问这么多——'
                '把要确认的几件事合并成一个问题会更省事。')
        _PENDING[id(ticket)] = ticket
    try:
        try:
            presenter(prepared, ticket)
        except Exception:  # noqa: BLE001 - 呈现器是界面侧，炸了也不许把回合留在等待里
            log.warning('ask_user 的呈现器失败（本次提问按失败收口）', exc_info=True)
            raise _Refused(
                CODE_PRESENT_FAILED,
                '问题没能显示出来（界面那边出错了），所以这次没拿到你的回答。'
                '别重复再问：按最合理的理解继续做，并把需要确认的点写进最终回复。')
        verdict, payload = _wait(ticket, cancel_event=cancel_event,
                                 deadline=deadline, ask_deadline=ask_deadline)
    finally:
        with _PENDING_LOCK:
            _PENDING.pop(id(ticket), None)
        # 收尾后关门：迟到的回答/关门一律 `False`，不改变已经形成的结论。
        # （已经回答/关过的票据这里返回 False，`_reason` 与 `_cancelled` 都不动，
        # 所以结论不会被这一句改写。）
        ticket.close('settled')

    if verdict == VERDICT_ANSWERED:
        answer = str(payload or '').strip()
        if not answer:
            return AskResult(
                False,
                '你回了空内容——我没拿到信息，也不替你猜。要么把答案说清楚再让我问一次，'
                '要么按最合理的理解先做，并把不确定的地方写进回复。',
                CODE_EMPTY_ANSWER)
        clipped = answer[:MAX_ANSWER_CHARS]
        note = ''
        if len(answer) > MAX_ANSWER_CHARS:
            note = (f'\n（你的回答有 {len(answer)} 字，超过 {MAX_ANSWER_CHARS} 字上限，'
                    '这里是前一段：已截断）')
        return AskResult(True, _render_answered(text, picked, clipped) + note,
                         detail=f'收到回答（{len(clipped)} 字）')
    if verdict == VERDICT_CLOSED:
        reason = str(payload or '') or 'closed'
        return AskResult(
            False,
            f'问题被撤下了（原因：{reason}），所以没拿到回答。可能是窗口被关掉或这一轮'
            '被切走了。别重复再问：按最合理的理解继续做，并把需要确认的点写进回复。',
            CODE_SURFACE_CLOSED)
    if verdict == VERDICT_CANCELLED:
        # 与其它协作式工具同一套取消语义：注册表翻成 `tool_cancelled`，
        # 终态归到「这一轮停了」，不留悬挂的等待。
        raise tx.ToolCancelled(
            '这一轮已经停止：问题还没被回答，我就停下了；没有留下还在等的东西。')
    if verdict == VERDICT_TURN_TIMEOUT:
        raise tx.ToolTimeout(tx.TIMEOUT_TEXT)
    return AskResult(
        False,
        f'等了 {budget:.0f} 秒也没等到回答，所以这次没拿到信息（不是无期限地等下去）。'
        '别重复再问：按最合理的理解继续做，并把需要确认的点写进回复，'
        '用户下一轮会告诉你。',
        CODE_TIMEOUT)
