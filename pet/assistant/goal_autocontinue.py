"""Advance the current goal from settled Harness turns, never from a timer.

两种起点都按同一份持久化事实判定，不看时间戳：

* **续作回合**：这一轮是面板交出去的 `goalContinuation`（`turn_accepted` 记下目标）；
* **模型的普通回合**：模型用 `goal.create` 建目标、或 `goal.update` 改目标时，这一轮
  的 submission 里没有 `goalContinuation`，所以不能用同一个记号。目标记录里的
  `basisEventId`（开场用户消息所在回合）与 `lastTurnId`（最后一次折叠进目标的回合）
  由 `goal_continue.goals_bound_to_turn` 读回来；`goal.update` 两样都不写，改从这次
  工具结果自己的 blob 里读 `goalId`（`goal_ids_in_tool_results`）。

普通隐藏和最小化不改变目标续作资格。用户回合优先，确认关闭只保留在途回合。
等待中的目标按目标去重，队列有空位时按顺序把溢出目标补回。续作前逐个核对最新
引擎状态。发现绑定的普通回合和目标自己的工作基准不是同一个坐标。
**已停的目标不在等待区**：用户叫停/暂停、回合被取消/失败、判据读不回来而停掉的那一条，
当场从三级队列里摘掉；发现、补位、重读三条路都按这条事实走（残留会被反复挑中去
`goal.read`，既不推进也不出队，就成了一个不会自停的刷新环）。

**等待区不挤掉已经排着的那条**（2026-12-10）：主队列 32 条带着这次决定自己的基准回合，
满了进候补 32 条；候补也满时进第三级「这次没排上」并点名（状态行）——它**不是丢弃**：
槽位释放、重开助手、下一轮结束都按 store 当前事实重读一次再决定，所以一条目标不会因为
来得晚就永远失去自动机会。三级升上来时都先 `goal.read`，由这次读回来的卡决定续不续
（暂停/取消/已完成都不买下一轮），不重放旧提交。真正会把**最早**那条
静默挤掉的是「这一轮绑定了哪些目标」的读：它原先固定 32 条、第 33 条一到就删掉第 1 条；
现在它也有候补一级，满了拒新的那一轮并留可见原因，轮到时照旧去 store 重读。

**等待中的决定只有一个事实来源**：目标记录本身。决定被搁下时不抄一份当时读到的
revision 去和后来那张卡比——那是第二个真源，用户这一轮用 `goal.update` 把目标改回来
（正是「恢复旧目标」那条路）就会被它判成"记录被改过"而永久停掉。真正送给引擎的
`expectedRevision` 只有一处：这次核对读回来的那一张卡；引擎自己按它校验。

**本地暂拒不是停因，也不是忙重试的理由**（2026-12-14，Astra P1-05）：提交在本地被
暂时拒掉（面板还忙 / 装配没回来 / 附件取材到点 / 提交未确认）时，决定留在三级有界
等待区，但挂上"等下一次真实事件"的闸；只有新终态、Show、`reconsider` 或新用户回合
到来后才按当前 `goal.read` 重试。同一拍里 `_advance` 的 `finally` 不会立刻把它挑回去，
带基准的决定也不会对任意失败当场二次 submit——只有目标当前修订的已结算回合确实换了
另一轮（`Refusal.basis_changed`）才去掉 `after_turn` 再试一次。

回执没有 `turnId`（`duplicateOf` 等合法形状）时不能凭 id 比较断言「不是我的回合」：
lane 的「最新一帧」对得上就认下来；对不上才解锁并说明，绝不用它提交，也不把 `_active`
永久闩住。
"""

import itertools
import logging
from collections import deque
from functools import partial

from PySide6.QtCore import QEvent, QObject, Qt, Signal

from . import offthread
from .background_view import run_action
from .goal_conversation_card import goal_connection
from .goal_continue import (
    automatic_submission_number, awaiting_ack, goal_ids_in_tool_results, goals_bound_to_turn, submit,
)
from .goal_page import GoalCard
from .goal_switch import enabled
from .harness_projection import (
    TERMINAL_BUDGET, TERMINAL_CANCELLED, TERMINAL_COMPLETED, TERMINAL_DELIVERED_UNVERIFIED,
    TERMINAL_FAILED,
)
from .memory_turn_refs import store_root_of
from .turn_queue import ComposerOwner

#: 已经处理过的终态回合（防止重放的终态再开一轮）；有界，只用来去重。
_SEEN_TURNS = 32
#: 后台读的两种结局：目标状态（续作判断）与「这一轮绑定了哪些目标」。
KIND_READ = "read"
KIND_BOUND = "bound"


def _post_outcome(post, kind: str, token: int, result, error) -> bool:
    """工作线程：把一次后台读的结局投回 GUI 线程（模块级函数 + 纯数据）。

    `token` 是 GUI 侧那张表里的记号：`pending`（含接线层 → 面板）一步也不进线程帧。
    """
    return offthread.deliver(post, (kind, token, result, error), what="目标自动续作的后台读")

#: 两级等待区共用 {goalId: (目标自己的基准回合, 序号, ComposerOwner)}：主队列带着这次决定自己的基准
#: 回合，候补只等位置。两级都有界，满了也不会挤掉已经排着的那条。
_DEFERRED_GOALS = 32
_OVERFLOW_GOALS = 32
_QUEUE_FULL = "自动续作队列已满，已进候补；排到后会按引擎当前状态重新核对。"
#: 候补也满了：不排队，但仍记着它——腾出位置、重开助手或下一轮结束后按当前状态重新核对。
_REFUSED_GOALS = 32
_NOT_QUEUED = "自动续作暂时没排上（主队列和候补都满了）；腾出位置、重开助手或下一轮结束后会按当前状态重新核对。"
PROBLEM_QUEUE_CAPACITY = "goal_autocontinue_queue_capacity"
_QUEUE_CAPACITY_NOTICE = "自动续作候补已满，这条先记着、腾出位置会按当前状态重新核对；需要时也可点「继续」。"
#: 「这一轮绑定了哪些目标」的读也有候补一级：满了拒新的那一轮，不驱逐最早的那一条。
PROBLEM_DISCOVERY_CAPACITY = "goal_autocontinue_discovery_capacity"
_DISCOVERY_CAPACITY_NOTICE = "有回合因等待核对的目标绑定已排满而没排上；下一轮结束后会再核对最新一轮。"
_DISCOVERY_FULL = "等待核对的目标绑定已排满，这一轮没有排队。"
#: 那条目标的**回合**被取消/失败时说的话（它确实被中断了）。
_INTERRUPTED = "目标已中断，不再自动续作。"
#: 用户自己按了「叫停自动续作」或 `/stop`：没有哪一轮被中断，不许照抄上面那句。
_USER_STOPPED = "你叫停了，自动续作已停；需要时点「继续」。"
#: 卡片标题用的状态句（等待中不是"未在运行"，见 `parked_state`）。
_IN_TURN = "在当前回合执行"
_CHECKING = "正在核对目标进展"
_CLOSED = "重新打开助手后核对目标"
_OFFLINE = "连接中断，核对回合后再继续"
_SLOT_TAKEN = "等待自动续作"
#: 用户在忙时留在 `_deferred` 的那一拍该怎么说（等待原因，不是停因）。
_WAITING_USER = "等你的这一轮结束后再继续"
#: 真的不续时那几句：每一句都要能被用户看见，不许只进日志。
_TURN_CANCELLED = "上一轮被你停掉了，自动续作已停；需要时点「继续」。"
_TURN_FAILED = "上一轮没有成功，自动续作已停；需要时点「继续」。"
_TURN_UNSETTLED = "上一轮还有没收尾的动作，自动续作已停；需要时点「继续」。"
_UNMATCHED = "这一轮没有拿到回合身份，自动续作已停；需要时点「继续」。"
#: 本地暂时拒绝后留在有界等待区，只等下一次真实事件再重读（Astra P1-05）。
_AWAITING_EVENT = "本次暂未发出，等待下一次操作后重新核对"
_NO_REVISION = "引擎记录没有未覆盖判据，也缺少可核对的目标修订号，自动续作未启动。"
_NO_CRITERIA = "引擎没有给出可核对的判据，自动续作未启动；请核对目标记录。"
_STATUS_STOP = {
    "paused": "目标已由你暂停。",
    "waiting_review": "目标在等你验收；签认之后才会完成，自动续作不启动。",
    "waiting_user": "目标在等你回答；先回答，自动续作不启动。",
    "blocked": "目标被阻塞，自动续作不启动。",
    "cancelled": "目标已取消，不再自动续作。",
    "completed": "目标已完成，不用再续作。",
}
#: 绑定读不出来：挂在问题行上（键只归本模块用，与 `goal_action_history.PROBLEM_KEY` 同一种做法）。
PROBLEM_BINDING = "goal_autocontinue_binding"
_BINDING_FAILED = "这一轮的目标绑定读不出来，自动续作已停；下一次回合结束后会再试一次。"
log = logging.getLogger(__name__)


def _turn_id(view):
    return str(getattr(view, "terminal_turn_id", "") or getattr(view, "turn_id", "") or "")


def _scope(view):
    return ComposerOwner(getattr(view, 'session_id', ''), getattr(view, 'branch_id', ''))


def _budget_stop_text(limits):
    """停在预算上时的那一句；「续作上限」只在续作这一档真被点名时用。"""
    if any(item.key == "continuations" for item in limits):
        return "达到续作上限"
    return "目标预算已用完，不再自动续作。"


def _no_turn_reason(goal):
    """空字符串表示可提交。首次折叠前和机器判据全过但评审要求继续时，uncovered 都可能为空。"""
    if goal.status == "paused" and goal.decision == "pause":
        # 评审不可用、停滞和用户暂停共享这一决定，具体原因由目标卡展示。
        return "目标已暂停，自动续作已停。"
    if goal.status != "active":
        return _STATUS_STOP.get(
            goal.status, f"目标当前状态是「{goal.status or '未知'}」，自动续作不启动。")
    if goal.decision not in ("continue", "replan"):
        return "引擎未要求继续，自动续作已暂停。"
    # 受理时扣预算，折叠时才记入 consumedTurns，二者不等时不得并发提交。
    spent = goal.spent.get("continuations")
    if type(spent) is int and spent != goal.consumed_turns:
        return "目标还有未结算的回合，自动续作未启动。"
    if not goal.uncovered:
        if not goal.criteria():
            return _NO_CRITERIA
        if goal.consumed_turns and goal.revision <= 0:
            return _NO_REVISION
    return ""


class GoalAutocontinue(QObject):
    #: 一次真实事件（重新可见 / 从最小化恢复）的序号：排队跑时靠它分辨"这次事件是在
    #: 那次读失败之前还是之后到的"（见 `_resume`）。
    _resumed = Signal(int)

    def __init__(self, panel):
        super().__init__(panel)
        self.panel = panel
        #: 后台读的**结局落点**：worker 只拿 `port()` 那枚记号句柄，不拿本对象
        #: （本对象握着面板控件，`pet/qt_delivery.py` 记的就是那条路）。
        self._hop = offthread.ResultPort(self)
        self._hop.posted.connect(self._on_posted)
        #: 在飞的那几次读（记号 → 那一次的 `pending`）：**GUI 侧唯一持有者**。
        #: worker 手里只有记号，所以它既拿不到 `pending`，更拿不到 `pending` 里的接线层。
        self._requests: dict = {}
        self._request_ids = itertools.count(1)
        #: 本面板交出去、还在跑的续作回合（goalId, turn）。
        self._active = None
        #: 当前正在核对/提交的一次续作决定（goalId, lane, view, client, number, basis）；
        #: 提交的装配准备阶段也登记在这里，`user_stop` 才能找到并停掉准备中的目标。
        self._pending = None
        # 三级 FIFO 共用 {goalId: (目标自己的基准回合, 序号, ComposerOwner)}，更新已有项时保留其位置。
        # 最后一级 `_refused` 是「这次没排上」，不是丢弃：位置一腾出来就按当前事实重读。
        self._deferred = {}
        self._overflow = {}
        self._refused = {}
        #: 本地暂拒过的目标：仍留在上面三级有界等待区里，但在下一次真实事件
        #: （新终态 / Show / reconsider / 新用户回合）到来前不许被 `_drain_deferred`
        #: 挑回去，避免同一拍里 `_advance` 的 finally 再次 `goal.read` 成忙重试环。
        self._awaiting_event = set()
        self._last_terminal_turn = ""
        self._closed_until_show = False
        #: 正在从 store 里读「这一轮绑定了哪些目标」（turnId, lane, view, client）。
        self._discovering = None
        self._discovery_queue = {}
        #: 绑定读排满后的候补：仍是先进先出，轮到时照旧去 store 重读。
        self._discovery_overflow = {}
        self._discovery_failures = {}
        #: 真实事件的序号（只增）：失败记下"它落地时最后那次事件的序号"，`_resume` 只
        #: 复活**失败之后**到达的事件带来的那一次重试。
        self._event_seq = 0
        self._retry_discovery = set()
        self._stopped = False
        self._disconnected = False
        self._stop_reasons = {}
        self._seen = deque(maxlen=_SEEN_TURNS)
        # 窗口事件里只排一次"本帧末尾再决定"，不在 Show 事件中途同步提交回合；
        # 用信号而不是计时器：这条线不允许有任何轮询/定时行为。
        self._resumed.connect(self._resume, Qt.ConnectionType.QueuedConnection)
        panel.installEventFilter(self)

    # ------------------------------------------------------------ 后台读的结局
    def _post(self):
        """worker 线程手里的投递句柄（只认记号，**不持有**本对象与面板）。"""
        return self._hop.port()

    def _track(self, pending) -> int:
        """GUI 线程：给这一次读一个记号，`pending` 留在本侧（worker 只拿这个整数）。"""
        token = next(self._request_ids)
        self._requests[token] = pending
        return token

    def _on_posted(self, payload) -> None:
        """GUI 线程：一次后台读的结局到了；记号找不回就是这一次已经没有人在听。"""
        try:
            kind, token, result, error = payload
        except (TypeError, ValueError):
            return
        pending = self._requests.pop(token, None)
        if pending is None:
            log.info("目标自动续作的后台读结局丢弃：这一次请求已经不在了")
            return
        if kind == KIND_READ:
            self._advance(pending, result, error)
        else:
            self._discovered(pending, result, error)

    # ------------------------------------------------------------ 状态
    def status(self, goal_id):
        reason = self._stop_reasons.get(goal_id)
        if reason:
            return "", reason, False
        if self._active is not None and self._active[0] == goal_id:
            if self.panel._harness_lane.turn is not self._active[1]:
                return None
            return _IN_TURN, "", True
        holding = self.parked_state(goal_id)
        if holding:
            return holding, "", True
        return None

    def parked_state(self, goal_id):
        """这条目标手上没有活的回合时，现在到底在等什么（卡片标题用它）。

        只在"没被停掉、也没在这一轮里跑"时给一句：`_pending` = 正在核对刚读到的目标，
        `_deferred` = 等这一轮收口、重开或重连。`_overflow` = 先等队列腾出位置；
        `_refused` = 连候补都满了、这次没排上（仍记着，腾出位置会重读）。
        """
        if self._stop_reasons.get(goal_id):
            return ""
        if self._active is not None and self._active[0] == goal_id:
            return ""
        if self._pending is not None and self._pending[0] == goal_id:
            return _CHECKING
        return self._parked(goal_id)

    def _parked(self, goal_id):
        """决定还留着、手上没有活：现在卡在哪一句上。"""
        if goal_id in self._refused:
            # 「这次没排上」也是一句原因：它仍会被重读，只是先等一个位置。
            return _NOT_QUEUED if not self._disconnected else _OFFLINE
        if goal_id in self._overflow:
            # 候补的位置本身就是原因：开关关着、面板关着都不改变"它在候补里等着"。
            return _QUEUE_FULL
        if goal_id not in self._deferred:
            return ""
        scope = self._deferred[goal_id][2]
        if scope != self.panel._harness_lane.composer_owner():
            return "切回原会话和分支后再核对目标"
        if awaiting_ack(self.panel, scope):
            return "提交回执未确认，请重新打开会话核对。"
        if self._disconnected:
            return _OFFLINE
        if not enabled(self.panel.config):
            return ""
        if self._closed_until_show:
            return _CLOSED
        if self._active is None and self._user_in_the_way():
            return _WAITING_USER
        if goal_id in self._awaiting_event:
            return _AWAITING_EVENT
        return _SLOT_TAKEN

    # ------------------------------------------------------------ 事件
    def eventFilter(self, watched, event):  # noqa: N802 - Qt API
        if watched is self.panel:
            if event.type() == QEvent.Type.Close and getattr(watched, "_close_confirmed", False):
                self._closed_until_show = True
            elif event.type() == QEvent.Type.Show:
                self._closed_until_show = False
                self._resumed.emit(self._next_event_seq())
            elif event.type() == QEvent.Type.WindowStateChange and not watched.isMinimized():
                self._resumed.emit(self._next_event_seq())
        return False

    def _next_event_seq(self) -> int:
        """GUI 线程：一次真实事件的序号（增长方向就是时间方向）。

        序号在**事件发生的这一拍**取，不在 `_resume` 跑起来的那一拍取：Show 是排队投递的，
        两者中间可能夹着一次读的失败（见 `_resume`）。
        """
        self._event_seq += 1
        return self._event_seq

    # ------------------------------------------------------------ 回合
    def turn_accepted(self, turn):
        submission = getattr(turn, "submission", None)
        goal = submission.payload.get("goalContinuation") if submission is not None else None
        goal_id = (goal or {}).get("goalId")
        pending = self._pending
        self._active = (goal_id, turn) if goal_id else None
        self._pending = None
        if pending is not None and pending[0] != goal_id:
            wanted, _lane, _view, _client, number, basis = pending
            self._defer(wanted, basis, number, origin=_view)
        if goal_id:
            self._remove_waiting(goal_id)
            self._stop_reasons.pop(goal_id, None)
        else:
            self._awaiting_event.clear()
        self._stopped = False

    def terminal(self, lane, view):
        turn_id = _turn_id(view)
        if turn_id and turn_id != self._last_terminal_turn:
            # 新终态是一次明确事件：解锁等事件的暂拒目标，由这一拍按当前事实重读。
            self._last_terminal_turn = turn_id
            self._awaiting_event.clear()
        self.panel.goal_conversation_card.refresh()
        try:
            self._terminal(lane, view)
        finally:
            self._disconnected = False
            if view is not None:
                self._retry_discovery.update(self._discovery_failures)
                self._after_decision(lane, view)

    def _terminal(self, lane, view):
        turn_id = _turn_id(view)
        if not turn_id:
            return
        active = self._active
        if active is None:
            self._drain_deferred(lane, view, stop_reason=self._terminal_stop_reason(view))
            self._first(lane, view)
            return
        goal_id, turn = active
        if turn.harness_turn_id != turn_id:
            if turn.harness_turn_id:
                # 有 id 却对不上：这是别的/更早的回合，`_active` 留着继续等自己那条。
                return
            if lane.last_view is not view:
                # 回执没有 turnId，而这一帧又不是 lane 刚收口的那一帧：核不准就不猜，
                # 但也不能因此把 `_active` 永久闩住——解锁 + 一句可见原因，不提交。
                self._unmatched(goal_id)
                return
            # 回执没有 turnId，但这一帧正是 lane 刚收口的那一条：认下来。
        self._active = None
        self._seen.append(turn_id)
        if self._stopped or view.terminal_state == TERMINAL_CANCELLED:
            self._stop(goal_id, _INTERRUPTED)
            return
        if view.terminal_state == TERMINAL_FAILED:
            if not str(getattr(view, "body", "") or "").strip():
                self._stop(goal_id, _TURN_FAILED)
                return
            if not self._same_client(turn.client) and not self._disconnected:
                return
            self._follow(
                goal_id,
                lane,
                view,
                turn.client,
                automatic_submission_number(turn.submission.submission_id),
                basis_turn=_turn_id(view),
            )
            return
        if not self._settled(view, allow_budget=True):
            if view.terminal_state == TERMINAL_BUDGET:
                self._stop(goal_id, _TURN_UNSETTLED)
            return
        if not self._same_client(turn.client) and not self._disconnected:
            return
        self._defer(goal_id, _turn_id(view),
                    automatic_submission_number(turn.submission.submission_id), origin=view)

    def _first(self, lane, view):
        """模型的普通回合收口：这一轮若建/改了目标，按落盘绑定补第一轮续作。"""
        if not self._settled(view) or lane.last_view is not view:
            return
        turn_id = _turn_id(view)
        if not turn_id or turn_id in self._seen or not enabled(self.panel.config):
            return
        if self._admission_enabled() and self._discovering is None and self._pending is None:
            if self._discover(lane, view):
                return
        self._queue_discovery(turn_id, lane, view)

    def _queue_discovery(self, turn_id, lane, view):
        """把「这一轮绑定了哪些目标」的读排进来；排满了拒新的，绝不挤掉最早的。

        候补那一级同样是 `(lane, view)`：轮到它时 `_discover` 照旧去 store 重读
        （`goals_bound_to_turn`），所以"排上了"不等于"已经核对过"，不需要重放任何
        旧结果。原先第 33 条会把第 1 条删掉并只留一句按回合的诊断——最早那条目标
        就那样静默失去了续作。
        """
        if turn_id in self._discovery_queue:
            self._discovery_queue[turn_id] = (lane, view)
            return
        if turn_id in self._discovery_overflow:
            self._discovery_overflow[turn_id] = (lane, view)
            return
        if len(self._discovery_queue) < _SEEN_TURNS:
            self._discovery_queue[turn_id] = (lane, view)
            return
        if len(self._discovery_overflow) < _OVERFLOW_GOALS:
            self._discovery_overflow[turn_id] = (lane, view)
            return
        log.warning("等待核对的目标绑定已排满，本回合未排队：%s", turn_id)
        self._discovery_failed(turn_id)

    def _promote_discovery(self):
        """主队列腾出位置：先到先补（候补里的条目仍按 store 重读，不是重放）。"""
        while self._discovery_overflow and len(self._discovery_queue) < _SEEN_TURNS:
            turn_id = next(iter(self._discovery_overflow))
            self._discovery_queue[turn_id] = self._discovery_overflow.pop(turn_id)

    def _discovery_failed(self, turn_id):
        report = getattr(self.panel, "_set_problem", None)
        if report is not None:
            report(PROBLEM_DISCOVERY_CAPACITY, _DISCOVERY_CAPACITY_NOTICE,
                   detail=f"{turn_id}：{_DISCOVERY_FULL}")

    # ------------------------------------------------------------ 目标绑定
    def _discover(self, lane, view):
        connection = goal_connection(self.panel)
        if connection is None:
            return False
        client = connection.client()
        if client is None:
            return False
        turn_id = _turn_id(view)
        # 与 `goal_continue.submit` 同一条取根口径：连接自己报的 store 根优先，
        # 报不出来（这条连接没带实例事实）才用执行侧装配时的根。
        root = store_root_of(connection) or str(
            getattr(lane.assistant(), "root", "") or "")
        facts = getattr(getattr(client, "hello", None), "instance_facts", None)
        workspace_id = getattr(facts, "workspace_id", "")
        updates = tuple(
            str((row.output_ref or {}).get("digest") or "")
            for row in (getattr(view, "tools_all", ()) or ())
            if row.tool_name == "goal.update" and getattr(row, "outcome", "succeeded") == "succeeded")
        if not root and not updates:
            return False
        pending = (turn_id, lane, view, client)
        self._discovering = pending
        self._seen.append(turn_id)

        def bind():
            bound = {goal_id: turn_id for goal_id in goals_bound_to_turn(
                root, turn_id, workspace_id=workspace_id)} if root else {}
            if any(not digest for digest in updates):
                raise ValueError("目标更新没有结果引用")
            for goal_id in goal_ids_in_tool_results(client, updates) if updates else ():
                bound[goal_id] = None
            return bound

        run_action(bind, partial(_post_outcome, self._post(), KIND_BOUND, self._track(pending)))
        return True

    def _discovered(self, pending, result, error):
        if self._discovering is not pending:
            return
        self._discovering = None
        turn_id, lane, view, client = pending
        if error:
            # 读不出来不是"这一轮没有目标"：一句可见的诊断 + 把这个回合放回去，
            # 失败**之后**到达的那次真实事件（下一轮终态 / 重新可见）会安全重试一次。
            log.warning("这一轮的目标绑定读不出来（不自动续作）：%s", error)
            self._queue_discovery(turn_id, lane, view)
            self._discovery_failures[turn_id] = (error, self._event_seq)
            self._binding_failed(turn_id, error)
            self._after_decision(lane, lane.last_view)
            return
        self._discovery_failures.pop(turn_id, None)
        if self._discovery_failures:
            failed = next(reversed(self._discovery_failures))
            self._binding_failed(failed, self._discovery_failures[failed][0])
        else:
            self._binding_clear()
        current = lane.last_view
        if not self._same_client(client):
            if result:
                self._binding_failed(turn_id, "目标发现期间执行引擎连接已变更")
            return
        reason = ""
        if (current is not None and _scope(current) == _scope(view)
                and _turn_id(current) != turn_id and self._active is None and not self._user_in_the_way()):
            reason = self._terminal_stop_reason(current)
        if self._settled(view):
            for goal_id, basis in (result or {}).items():
                if goal_id in self._stop_reasons or self._waiting_elsewhere(goal_id, _scope(view)):
                    continue
                if reason:
                    self._stop(goal_id, reason)
                else:
                    self._defer(goal_id, basis, 0, origin=view)
        self._after_decision(lane, current)

    # ------------------------------------------------------------ 续作
    def _follow(self, goal_id, lane, view, client, number, *, basis_turn=None):
        if not self._admission_enabled():
            self._defer(goal_id, basis_turn, number, origin=view)
            return
        connection = goal_connection(self.panel)
        if connection is None or connection.client() is not client:
            self._wait_for_event(goal_id, basis_turn, number, view)
            return
        pending = (goal_id, lane, view, client, number, basis_turn)
        self._pending = pending
        run_action(lambda: client.call("goal.read", {"goalId": goal_id}),
                   partial(_post_outcome, self._post(), KIND_READ, self._track(pending)))

    def _advance(self, pending, reply, error):
        lane = pending[1]
        if self._pending is not pending:
            return
        # `_pending` 要一直留到这次推进收口：`_advance_one` 的提交会泵嵌套事件循环，
        # 期间用户按停止时 `user_stop` 必须还能在 `_pending` 里找到正在准备的目标。
        try:
            if pending[0] not in self._stop_reasons:
                self._advance_one(pending, reply, error)
        finally:
            if self._pending is pending:
                self._pending = None
            self._after_decision(lane, lane.last_view)

    def _advance_one(self, pending, reply, error):
        goal_id, lane, view, client, number, basis_turn = pending
        goal = None
        if not error and isinstance(reply, dict):
            try:
                goal = GoalCard.of(reply)
            except (AttributeError, OverflowError, TypeError, ValueError):
                goal = None
        if lane is not self.panel._harness_lane or _scope(view) != lane.composer_owner():
            self._defer(goal_id, basis_turn, number, origin=view)
            return
        if not self._ready(lane, view) and not self._failed_turn_ready(lane, view):
            # 用户在忙（插话/排队/提问）：留到那一轮收口，按引擎当前状态重读再续。
            self._hold(goal_id, lane, view, number, basis=basis_turn)
            return
        connection = goal_connection(self.panel)
        if connection is None or connection.client() is not client:
            self._wait_for_event(goal_id, basis_turn, number, view)
            return
        if error:
            self._stop(goal_id, f"未能读取目标状态，不再自动续作：{error}")
            return
        budget_stopped = getattr(view, "terminal_state", "") == TERMINAL_BUDGET
        if goal is None or goal.goal_id != goal_id:
            self._stop(goal_id, "无法核对目标预算，自动续作已停；请刷新后再试。" if budget_stopped else
                       "无法核对目标记录，自动续作已停；请刷新后再试。")
            return
        if (getattr(view, "terminal_state", "") == TERMINAL_FAILED
                and goal.decision != "continue"):
            self._stop(goal_id, _TURN_FAILED)
            return
        # 上限只认记录里的两个数（`GoalCard.exhausted_limits`）：`u64::MAX` 哨兵永远
        # 不算耗尽，所以没有显式上限的目标照旧自动续作，不会被拦在「巨大的数字」上。
        limits = goal.exhausted_limits()
        stop_reason = _no_turn_reason(goal)
        if limits and (goal.status == "paused" or not stop_reason or budget_stopped):
            self._stop(goal_id, _budget_stop_text(limits))
            return
        if stop_reason:
            self._stop(goal_id, stop_reason)
            return
        spent = goal.spent.get("continuations")
        number = number if type(number) is int and number > 0 else (
            spent if type(spent) is int else 0)
        # send_text 的准备阶段会泵嵌套事件循环，不能让同一决定再次被挑中；
        # 但准备期间目标仍登记在 `_pending` 上，`user_stop` 才能把停止决定落到它身上。
        self._remove_waiting(goal_id)
        if goal_id in self._stop_reasons:
            return
        if self._pending is None:
            self._pending = pending
        try:
            ok, reason = submit(self.panel, connection, goal, automatic_number=number + 1,
                                after_turn=basis_turn)
            if (not ok and basis_turn and getattr(reason, "basis_changed", False)
                    and goal_id not in self._stop_reasons):
                # 只有目标当前修订自己的已结算回合确实换了另一轮（基准确实变了）才去掉
                # `after_turn` 再试一次。任意本地失败（面板忙 / 装配没回来 / 暂拒 / 连接变化）
                # 不在这里立即二次提交；暂拒留给等待区，等下一次真实事件重读后再试。
                ok, reason = submit(self.panel, connection, goal, automatic_number=number + 1)
                if not ok:
                    basis_turn = None
        finally:
            if self._pending is pending:
                self._pending = None
        if goal_id in self._stop_reasons:
            # 准备期间已被叫停：`_stop` 的停止决定是唯一结论（准备取消返回 False
            # 没有 rejection/ACK，不能按 retry_after 再排回等待区）。
            return
        if not ok:
            if getattr(reason, "retry_after", False) or getattr(reason, "ack_pending", False):
                # 拒的原因是**暂时的**：原因照实留在卡上，但这条目标**不判死**——决定放回
                # 有界等待区并挂上等事件闸；下一次真实事件（新终态 / Show / reconsider / 新
                # 用户回合）到来前 `_after_decision` 不会把它挑回去重读，杜绝无事件自转。
                log.info("自动续作暂缓（%s）：%s", goal_id, reason)
                self._wait_for_event(goal_id, basis_turn, number, view)
            else:
                self._stop(goal_id, f"无法自动续作：{reason}")
            return
        self.panel.goal_conversation_card.refresh()

    def _wait_for_event(self, goal_id, basis, number, view):
        self._defer(goal_id, basis, number, origin=view)
        if goal_id in self._deferred or goal_id in self._overflow or goal_id in self._refused:
            self._awaiting_event.add(goal_id)
            self.panel.goal_conversation_card.refresh()
        elif goal_id not in self._stop_reasons:
            self._stop(goal_id, "自动续作队列已满，请稍后手动继续。")

    # ------------------------------------------------------------ 判据
    def _settled(self, view, *, allow_budget=False):
        """这一轮真的收口了，且没有等输入、没有未定的副作用。"""
        state = getattr(view, "terminal_state", "")
        if state not in (TERMINAL_COMPLETED, TERMINAL_DELIVERED_UNVERIFIED) and not (
                allow_budget and state == TERMINAL_BUDGET):
            return False
        quiescence = getattr(view, "quiescence", {}) or {}
        return (not getattr(view, "pending_approvals", ())
                and quiescence.get("executionQuiescent") is True
                and not quiescence.get("sideEffectUnknown"))

    def _terminal_stop_reason(self, view):
        state = getattr(view, "terminal_state", "")
        if state == TERMINAL_CANCELLED:
            return _TURN_CANCELLED
        if state == TERMINAL_FAILED:
            return _TURN_FAILED
        if state == TERMINAL_BUDGET:
            # 预算耗尽不是「还有没收尾的动作」：这一轮已经停稳了，等着的目标要各自
            # `goal.read` 一次再决定续作或可见停止，不许在这里一起判死。
            return "" if self._settled(view, allow_budget=True) else _TURN_UNSETTLED
        return "" if self._settled(view) else _TURN_UNSETTLED

    def _admission_enabled(self):
        return enabled(self.panel.config) and not self._closed_until_show

    def _ready(self, lane, view):
        panel = self.panel
        return (self._admission_enabled() and lane.last_view is view
                and not lane._view_belongs_elsewhere(view)
                and lane.turn is None and not panel._busy and not panel.preparing_attachments()
                and not panel.queue_count() and not lane.pending_question())

    def _failed_turn_ready(self, lane, view):
        panel = self.panel
        return (self._admission_enabled() and lane.last_view is view
                and lane.turn is None and not panel._busy and not panel.preparing_attachments()
                and not panel.queue_count() and not lane.pending_question()
                and not (getattr(view, "quiescence", {}) or {}).get("sideEffectUnknown"))

    def _same_client(self, client):
        current = goal_connection(self.panel)
        return current is not None and current.client() is client

    # ------------------------------------------------------------ 窗口恢复
    def reconsider(self):
        """开关被重新打开 / 用户回到对话页：按引擎当前事实处理还等着的目标。

        每个待续目标都重新 `goal.read`，按这一刻的状态决定是否推进。
        """
        self._resume(self._next_event_seq())

    def _resume(self, seq):
        """重新可见 / 从最小化恢复：只按持久化事实重读，不猜、不重放旧提交。

        `seq` 是发起这次恢复的事件序号：只有**在那次读失败之后**到达的事件才把它放回
        重试队列。Show 是排队投递的，失败可能夹在"事件发生"和"这里跑起来"之间——拿跑起来
        这一拍当判据，就等于让一个早于失败的事件立刻重读一次，那正是忙重试。
        """
        if not self._admission_enabled():
            return
        # Show / reconsider 是明确事件：解锁本地暂拒后等事件的等待目标。
        self._awaiting_event.clear()
        self._retry_discovery.update(
            turn_id for turn_id, (_error, stamped) in self._discovery_failures.items()
            if stamped < seq)
        if self._active is not None and self._active_turn_lost():
            # 那一轮的终态没走到这里（断线 / 被收口 / 重连）：安全解锁，不留一个永久的闩。
            # 判据只有"lane 手上那个回合还是不是它"——断线本身不算（断线时 lane 可能
            # 还握着那条回合，那就不该解锁）；拿 `_disconnected` 一起当闸会把"引擎已经
            # 丢下这一轮"的情形永久闩住，自动续作从此对这条目标失效。
            log.info("自动续作的回合已经不在手上（终态未到达）：解锁")
            self._active = None
        if self._active is not None or self._pending is not None or self._discovering is not None:
            return
        lane = getattr(self.panel, "_harness_lane", None)
        view = getattr(lane, "last_view", None)
        if lane is not None and view is not None and getattr(view, "is_terminal", False):
            if not self._discovery_queue and not self._deferred:
                self._first(lane, view)
            self._after_decision(lane, view)

    def _active_turn_lost(self):
        lane = getattr(self.panel, "_harness_lane", None)
        return lane is not None and lane.turn is not self._active[1]

    # ------------------------------------------------------------ 用户优先
    def _user_in_the_way(self):
        """用户这一拍占着回合/队列/提问？占着就让他先说完，不是把决定扔掉。"""
        panel = self.panel
        lane = getattr(panel, "_harness_lane", None)
        return bool(lane is not None and (
            lane.turn is not None or panel._busy or panel.queue_count()
            or lane.pending_question() or panel.preparing_attachments()))

    def _hold(self, goal_id, lane, view, number, *, basis=None):
        """用户在忙或续作未启用时，按目标保留这一次决定。

        两种"留"都带目标自己的基准回合，收口后按引擎当前状态重读；既不重放旧提交，
        也不拿一份抄下来的 revision 去撞服务端（那份只有这次读回来的卡说了算）。
        **用户那一轮已经过去**（上一帧被它挤掉、它自己又已经收口）时不再等一个可能
        永远不来的终态：按当前那一帧重读一次就续。
        """
        if not self._admission_enabled() or self._user_in_the_way():
            self._defer(goal_id, basis, number, origin=view)
            return
        current = getattr(lane, "last_view", None)
        if current is not None and getattr(current, "is_terminal", False) and self._ready(lane, current):
            connection = goal_connection(self.panel)
            if connection is not None:
                self._follow(goal_id, lane, current, connection.client(), number,
                             basis_turn=basis)
                return
        self._defer(goal_id, basis, number, origin=view)

    def _waiting_elsewhere(self, goal_id, scope):
        return any(goal_id in waiting and waiting[goal_id][2] != scope
                   for waiting in (self._deferred, self._overflow, self._refused))

    def _defer(self, goal_id, basis, number, *, origin=None):
        """把这一次续作决定排进等待区；候补也满了就点名拒掉这一条，不挤掉已排着的那条。

        主队列带着 `(基准回合, 序号, ComposerOwner)`：它等着的那一轮刚刚收口，这份决定可以直接核对。
        候补只等位置，轮到时先 `goal.read`、再按那份记号核对（见 `_promote`）。
        """
        if not goal_id or goal_id in self._stop_reasons:
            return
        scope = _scope(origin) if origin is not None else self.panel._harness_lane.composer_owner()
        if not scope.session_id or not scope.branch_id:
            self._stop(goal_id, _UNMATCHED)
            return
        marker = (basis, number, scope)
        if self._waiting_elsewhere(goal_id, scope):
            return
        if goal_id in self._deferred:
            self._deferred[goal_id] = marker
        elif goal_id in self._overflow:
            self._overflow[goal_id] = marker
        elif goal_id in self._refused:
            return                     # 已经在「这次没排上」那一级：位置不变，等腾位置
        elif len(self._deferred) < _DEFERRED_GOALS:
            self._deferred[goal_id] = marker
        elif len(self._overflow) < _OVERFLOW_GOALS:
            self._overflow[goal_id] = marker
        elif len(self._refused) < _REFUSED_GOALS:
            # 候补满了，但这一条**还记着**：腾出位置/重开/下一轮结束时按当前事实重读。
            self._refused[goal_id] = marker
            self._capacity_notice(goal_id)
        else:
            # 连「记着」这一级也满了：不驱逐任何已有目标，也不假装排上了——点名那一条。
            log.warning("自动续作候补已满，本次未排队：%s", goal_id)
            self._capacity_notice(goal_id)
            return
        self.panel.goal_conversation_card.refresh()

    def _capacity_notice(self, goal_id):
        report = getattr(self.panel, "_set_problem", None)
        if report is not None:
            report(PROBLEM_QUEUE_CAPACITY, _QUEUE_CAPACITY_NOTICE,
                   detail=f"最近未能排队的目标：{goal_id}")

    def _promote(self):
        """腾出来的位置按先来后到补进主队列，记号原样带过去。

        补上来不等于"当时那份决定还算数"：`_follow` 落地后第一件事就是 `goal.read`，
        由这次读回来的卡决定续不续（暂停/取消/已完成都不买下一轮）；`submit` 还会
        拿目标当前修订自己的已结算回合核一次基准，核不上就按当前事实重试一次
        （见 `_advance_one`）。返回有没有真的挪动过（卡片要重画等待原因）。

        用户叫停/暂停/判死了的目标**不在补位范围**，而且要在级联**之前**清掉：级联会把
        `_refused` 搬进候补、候补搬进主队列，等搬完再过滤已经来不及——那条目标早就换到
        上一级去了，注释里说"不复活"，队列里却排着它。
        """
        moved = self._drop_stopped()
        progress = True
        while progress:
            progress = False
            while self._overflow and len(self._deferred) < _DEFERRED_GOALS:
                next_id = next(iter(self._overflow))
                self._deferred[next_id] = self._overflow.pop(next_id)
                moved = progress = True
            while self._refused and len(self._overflow) < _OVERFLOW_GOALS:
                next_id = next(iter(self._refused))
                self._overflow[next_id] = self._refused.pop(next_id)
                moved = progress = True
        return moved

    def _drop_stopped(self):
        """把已停目标从三级等待区里摘掉，返回有没有摘到。

        一条"已停且在队里"的残留比它看起来更糟：`_drain_deferred` 挑中它去 `goal.read`，
        `_advance` 又因为"已停"跳过推进，`finally` 再回到 `_after_decision` 挑同一个——
        既不前进也不出队，`goal.read` 就这么成环。所以除了 `_stop` 当场摘人，读之前
        还要按停因再清一遍。
        """
        dropped = False
        for waiting in (self._deferred, self._overflow, self._refused):
            for goal_id in [item for item in waiting if item in self._stop_reasons]:
                waiting.pop(goal_id, None)
                dropped = True
        live = set(self._deferred) | set(self._overflow) | set(self._refused)
        self._awaiting_event.intersection_update(live)
        return dropped

    def _remove_waiting(self, goal_id):
        self._awaiting_event.discard(goal_id)
        self._refused.pop(goal_id, None)
        self._overflow.pop(goal_id, None)
        marker = self._deferred.pop(goal_id, None)
        if marker is not None:
            self._promote()
        return marker

    def _stop_waiting(self, reason, *, scope=None):
        for waiting in (self._deferred, self._overflow, self._refused):
            for goal_id, marker in waiting.items():
                if scope is None or marker[2] == scope:
                    self._stop_reasons[goal_id] = reason
        if self._promote():
            self.panel.goal_conversation_card.refresh()

    def _after_decision(self, lane, view):
        if (self._active is not None or self._pending is not None or self._discovering is not None
                or not self._admission_enabled() or getattr(lane, "fault", None) is not None):
            return
        if not self._user_in_the_way():
            self._promote_discovery()
            for turn_id, (origin_lane, origin) in self._discovery_queue.items():
                if turn_id in self._discovery_failures and turn_id not in self._retry_discovery:
                    continue
                if origin_lane._view_belongs_elsewhere(origin):
                    continue
                if self._discover(origin_lane, origin):
                    del self._discovery_queue[turn_id]
                    self._retry_discovery.discard(turn_id)
                    return
        self._drain_deferred(lane, view)

    def _drain_deferred(self, lane, view, *, stop_reason=""):
        """逐个把等着的目标按引擎当前事实重读一次；`_pending` 就是并发闸。

        一次只放一个：`_follow` 落下 `_pending` 之后这里立刻返回，下一个要等这一条
        读完之后（`_advance` 的 finally 再回来）才轮到。

        `stop_reason` 只在"它们等的那个回合没有正常收口"时由调用方给：那几条一起停，
        逐条留原因。别的调用方（一次决定收口后接着排下一个）永远不给，免得一个目标的
        失败把别的目标一起停掉。

        已停目标的残留不在这里另判一次：`_promote()`（就在上面）第一步就是
        `_drop_stopped()`，所以取队首时队列里没有它们。本地暂拒过的目标虽然仍在
        等待区，但在下一次真实事件解锁前跳过，按原顺序找下一条可推进的目标。
        """
        if self._active is not None or self._pending is not None or self._discovering is not None:
            return
        if stop_reason:
            self._stop_waiting(stop_reason, scope=_scope(view))
            return
        if self._promote():
            self.panel.goal_conversation_card.refresh()
        if not self._deferred:
            return
        if not self._admission_enabled() or view is None or not getattr(view, "is_terminal", False):
            return
        if not self._ready(lane, view):
            # 用户还在忙（有插话/排队/提问）就全留着；视图不归这一拍了也留着，等下一拍。
            return
        scope = lane.composer_owner()
        if scope != _scope(view) or lane is not self.panel._harness_lane or awaiting_ack(self.panel, scope):
            return
        goal_id = next((item for item, marker in self._deferred.items()
                        if marker[2] == scope and item not in self._awaiting_event), None)
        if goal_id is None:
            return
        basis_turn, number, _owner = self._deferred[goal_id]
        connection = goal_connection(self.panel)
        if connection is not None:
            self._follow(goal_id, lane, view, connection.client(), number,
                         basis_turn=basis_turn)

    def _unmatched(self, goal_id):
        self._active = None
        self._stop(goal_id, _UNMATCHED)

    # ------------------------------------------------------------ 绑定诊断
    def _binding_failed(self, turn_id, error):
        panel = self.panel
        report = getattr(panel, "_set_problem", None)
        if report is None:
            return
        report(PROBLEM_BINDING, _BINDING_FAILED, detail=f"{turn_id}：{error}")

    def _binding_clear(self):
        clear = getattr(self.panel, "_clear_problem", None)
        if clear is not None:
            clear(PROBLEM_BINDING)

    # ------------------------------------------------------------ 用户动作
    def _stop(self, goal_id, reason):
        if goal_id:
            self._stop_reasons[goal_id] = reason
            # 停了就不再排队（与 `stop_goal` 同一条规矩）：这一条被 `_drain_deferred`
            # 挑中之后既不推进也不出队，`goal.read` 会一直转下去。
            self._remove_waiting(goal_id)
        self.panel.goal_conversation_card.refresh()

    def stop_goal(self, goal_id):
        if self._active is not None and self._active[0] == goal_id:
            turn = self._active[1]
            lane = self.panel._harness_lane
            if lane.turn is turn and lane.cancel(expected_turn=turn):
                self._stopped = True
            else:
                self._stop(goal_id, "未能确认该目标回合已停止；不会取消其他回合。")
        else:
            self._stop(goal_id, _USER_STOPPED)

    def pause_goal(self, goal_id):
        self.stop_goal(goal_id)

    def user_message(self):
        """用户要说话了：**不**丢掉这一拍的决定，只把它交给 `turn_accepted`/`_hold`。

        改前这里清空 `_pending` / `_waiting` / `_discovering`，于是"用户插一句话"就把
        自动续作链永久停掉、还不留一句原因。现在决定由回合受理与 `_advance` 收敛成
        `_deferred`：用户这一轮先跑，收口后按同一目标重读一次再续。
        新用户回合也是一个明确事件：解除暂拒后的等事件闸；这一刻不立刻 `goal.read`
        或提交，用户这一轮先走。
        """
        self._awaiting_event.clear()
        return

    def user_stop(self):
        # 等待区、核对中/准备中的 `_pending` 与在途 `_active` 都归这一下明确停止；
        # 停止原因落进 `_stop_reasons`，之后的 Show / reconsider / 用户回合都不会复排它。
        self._stopped = self._active is not None
        self._awaiting_event.clear()
        self._discovering = None
        self._discovery_queue.clear()
        self._discovery_overflow.clear()
        self._discovery_failures.clear()
        self._retry_discovery.clear()
        self._binding_clear()
        if self._pending is not None:
            goal_id = self._pending[0]
            self._pending = None
            self._stop(goal_id, _USER_STOPPED)
        self._stop_waiting(_USER_STOPPED)

    def fault(self):
        self._disconnected = True
        if self._pending is not None:
            goal_id, _lane, view, _client, number, basis = self._pending
            self._pending = None
            if goal_id not in self._stop_reasons:
                self._defer(goal_id, basis, number, origin=view)
        if self._discovering is not None:
            turn_id, lane, view, _client = self._discovering
            self._discovering = None
            self._queue_discovery(turn_id, lane, view)
        self.panel.goal_conversation_card.refresh()
