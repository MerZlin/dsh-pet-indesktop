# -*- coding: utf-8 -*-
"""确认框的抽象接口 + 测试用 fake（SPEC §1.7 / §2.3.2 T5–T8；GUI 适配器在阶段三b）。

协调器**只认这个接口**：它把「要展示什么」交给 broker，broker 负责在 GUI 线程弹出
模态确认框、把用户决定送回来。产品里不这样做的后果是状态机与 Qt 事件循环互相绑死，
每个时序用例都得拉起真窗口。

三条必须由 broker 契约保证的事，写在接口上而不是某个实现里：

1. **`on_shown()` 是「确认框实际展示」的唯一信号**（T5）。协调器在收到它时**立刻**
   扣确认预算、写账本、写 `exec_request{decision:"shown"}`——不是「等用户答完再补」：
   补记的那个版本在「答完之后」才知道扣了多少，而 T5 的语义是展示即计数。fsync 因此
   发生在 `on_shown()` 里，所以 `on_shown()` **必须在协调器线程上执行**（§2.5.7 禁止
   GUI 线程写审计）；GUI 适配器用 queued signal 把「已展示」送回协调器线程再调它。
   broker **不许**在没真的展示时调用它。
2. **`close()` 必须能打断一个正在等待的 `ask()`**，并且**在 `ask()` 之前到达的
   `close()` 也要生效**（T9b / 取消入口可能早于窗口创建）。晚到的关闭不许丢掉：
   fake 用 `_closed` 记住它，下一次 `ask()` 立刻返回。
3. **`ask()` 必须自己守着 deadline**（60s，T8），并且 deadline 从**实际展示**起算
   （:class:`ConfirmDeadline`）：超时返回 `expired`；此后再来的点击属于「迟到点击」，
   **必须丢弃**——fake 把它们记在 `late_decisions` 里供断言。
4. **回执必须绑定它展示的那份快照**：`answer()` / GUI 的点击回执要带回 `ask()` 收到
   的 `request_digest` 与 `request_id`。协调器在 `_apply_decision` 里校验这两项，
   不符即拒绝（并写 `exec_anomaly(decision_mismatch)`）——错 id/错摘要的回执若被当成
   有效批准，一次性授权就绑到了另一份快照上。

`decision` 的取值是封闭集合：`allow` / `deny` / `expired` / `no_surface` /
`superseded` / `cancelled`。协调器不解析自由文本，只按这六种走迁移表。

**授权档位（2026-10-25）与接口的关系**：`confirm` / `always` 是**确认面**的选择，落成
`pet/chat/exec_trust.TrustConfirmBroker`——一个包住本接口实现的包装器。它绕过的只是
「用户点一次按钮」这张卡片（`ask()` 直接返回 `allow` + 同一份 `request_digest`，并照调
`on_shown()`），**不绕过本文件里任何一条契约**：回执仍要绑定展示的那份快照、`close()`
仍要能打断等待、期限与会话/回合失效全在协调器那边。换言之它是"谁来回答 `ask()`"的
替换，不是"跳过校验"的开关。
"""

from __future__ import annotations

import threading
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Callable, Iterable

__all__ = [
    "DECISION_ALLOW",
    "DECISION_CANCELLED",
    "DECISION_DENY",
    "DECISION_EXPIRED",
    "DECISION_NO_SURFACE",
    "DECISION_SUPERSEDED",
    "DECISIONS",
    "ConfirmBroker",
    "ConfirmDeadline",
    "ConfirmDecision",
    "ConfirmPresentation",
    "ManualConfirmBroker",
    "risk_lines_for",
    "tier_word",
]

DECISION_ALLOW = "allow"
DECISION_DENY = "deny"
DECISION_EXPIRED = "expired"
DECISION_NO_SURFACE = "no_surface"
DECISION_SUPERSEDED = "superseded"
DECISION_CANCELLED = "cancelled"
DECISIONS = frozenset(
    {DECISION_ALLOW, DECISION_DENY, DECISION_EXPIRED, DECISION_NO_SURFACE, DECISION_SUPERSEDED, DECISION_CANCELLED}
)


@dataclass(frozen=True, slots=True)
class ConfirmPresentation:
    """确认框要展示的内容（§1.7：标题/风险说明/按钮由程序生成，模型只进数据区）。

    `source_lines` 是**可信端给的来源行**（v3 §2.11-B1：定时任务的标题与原定时刻）：
    它不参与 `request_digest`（授权仍然只绑定被执行的那份快照），展示时与其他文本
    同级消毒，因此只能是一段说明文字，不是授权通道。
    """

    request_id: str
    recipe_id: str
    effective_tier: int
    argv_display: tuple[str, ...]
    cwd_role: str
    timeout_s: int
    title: str
    risk_lines: tuple[str, ...] = ()
    tier_lines: tuple[str, ...] = ()
    source_lines: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        for name in ("request_id", "recipe_id", "cwd_role", "title"):
            value = getattr(self, name)
            if type(value) is not str:
                raise TypeError(f"{name} 必须是 str")
        if type(self.effective_tier) is not int:
            raise TypeError("effective_tier 必须是 int")
        if type(self.timeout_s) is not int:
            raise TypeError("timeout_s 必须是 int")
        object.__setattr__(self, "argv_display", tuple(str(token) for token in self.argv_display))
        object.__setattr__(self, "risk_lines", tuple(str(line) for line in self.risk_lines))
        object.__setattr__(self, "tier_lines", tuple(str(line) for line in self.tier_lines))
        object.__setattr__(self, "source_lines", tuple(str(line) for line in self.source_lines))


@dataclass(frozen=True, slots=True)
class ConfirmDecision:
    """用户决定。`request_digest` 只在 `allow` 时有意义（一次性授权绑定哪份快照）。"""

    request_id: str
    decision: str
    request_digest: str | None = None

    def __post_init__(self) -> None:
        if self.decision not in DECISIONS:
            raise ValueError(f"decision 不在 {sorted(DECISIONS)} 内：{self.decision!r}")


@dataclass
class ConfirmDeadline:
    """确认窗口（T5/T8）：**超时从实际展示起算**，不是从「准备展示」起算。

    上一版把 `deadline = now + CONFIRM_TIMEOUT_S` 算在 `ask()` 之前：确认框排队、
    等窗口动画、切前台花掉的时间里 60s 预算已经在走，用户看到框时剩下的时间已经不足
    （极端情况为 0，即「一出现就过期」）。这里把「展示时刻」变成唯一的时间起点：
    broker 在真正展示的那一刻调 :meth:`start`，协调器读同一份对象里的 deadline 做
    迟到点击判定（§2.3.2 T8「迟到点击丢弃」）。
    """

    timeout_s: float
    shown_mono: float | None = None
    deadline_mono: float | None = None

    def start(self, now: float | None = None) -> float:
        """展示那一刻钉住 deadline（返回它，broker 直接拿来等）。"""
        self.shown_mono = float(time.monotonic() if now is None else now)
        self.deadline_mono = self.shown_mono + float(self.timeout_s)
        return self.deadline_mono

    def remaining(self, now: float | None = None) -> float:
        moment = float(time.monotonic() if now is None else now)
        if self.deadline_mono is None:
            return max(0.0, float(self.timeout_s))
        return max(0.0, self.deadline_mono - moment)

    def expired(self, now: float | None = None) -> bool:
        return self.deadline_mono is not None and self.remaining(now) <= 0.0


class ConfirmBroker(ABC):
    """确认框适配层。GUI 实现见阶段三b；测试用 :class:`ManualConfirmBroker`。"""

    @abstractmethod
    def ask(
        self,
        presentation: ConfirmPresentation,
        *,
        request_digest: str,
        window: ConfirmDeadline,
        on_shown: Callable[[], None],
    ) -> ConfirmDecision:
        """展示确认框并等待决定（最多到 `window` 的 deadline）。

        `on_shown()` 必须在**实际展示的那一刻**调用一次，且只调用一次。它里面会
        发生一次审计 fsync（T5 的 `exec_request{decision:"shown"}`）——因此
        **`on_shown()` 必须在协调器线程上执行**（§2.5.7：审计写不在 GUI 线程）。
        GUI 适配器的正确形状是：GUI 线程把「已展示」用 queued signal 送回去，
        由**等在那里的协调器线程**调用 `on_shown()`（而不是在 GUI 线程里直接调）。
        """

    @abstractmethod
    def close(self, request_id: str, reason: str) -> None:
        """关闭该请求的确认框（回合失效 / 取消 / 收尾）。必须能打断正在等待的 `ask()`。"""


class ManualConfirmBroker(ConfirmBroker):
    """测试用 fake：`ask()` 阻塞到测试显式给答案 / 关闭 / 到期。

    没有 sleep、没有轮询：`ask()` 等的是 `threading.Event`，测试用
    `answer_nowait()` / `close()` 放行。因此时序用例是**事件同步**的，不赌调度。
    """

    def __init__(self, *, show_delay: float = 0.0) -> None:
        self._lock = threading.Lock()
        self._presentations: list[ConfirmPresentation] = []
        self._pending: dict[str, threading.Event] = {}
        self._answers: dict[str, ConfirmDecision] = {}
        self._closed: dict[str, str] = {}
        self._shown: list[str] = []
        #: 每个确认框展示时绑定的授权摘要：用户点击回执必须带回**同一份**摘要
        #: （协调器在 `_apply_decision` 里校验）。真实的 GUI 适配器同理——框上显示的
        #: 就是那一份快照，回执只能指向它。
        self._digests: dict[str, str] = {}
        self._asked = threading.Condition(self._lock)
        self.late_decisions: list[ConfirmDecision] = []
        #: 有没有可展示的表面（免打扰/无窗口/父窗销毁）。T6 是**环境属性**，不是用户点击，
        #: 所以它在 `ask()` 入口就决定，且**不调用 `on_shown()`**（没展示就不扣预算）。
        self.surface_available = True
        #: `close()` 早于 `ask()` 时也要生效——`_closed` 就是那条记忆。

    # ---- 观测 ------------------------------------------------------------

    @property
    def ask_count(self) -> int:
        with self._lock:
            return len(self._presentations)

    @property
    def shown(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(self._shown)

    def presentations(self) -> tuple[ConfirmPresentation, ...]:
        with self._lock:
            return tuple(self._presentations)

    def is_waiting(self, request_id: str) -> bool:
        with self._lock:
            return request_id in self._pending

    def wait_until_asked(self, timeout: float = 10.0, *, after: int = 0) -> None:
        """测试用：等到**第 `after + 1` 个**`ask()` 进来（事件同步，不轮询、不 sleep）。

        `after` 参数是必需的：只等「至少有一次」会让第二个并发的 `ask()` 抢到第一个
        确认框的答案（测试自己在假同步上翻车，而不是产品缺陷）。
        """
        with self._asked:
            if not self._asked.wait_for(lambda: len(self._presentations) > after, timeout):
                raise AssertionError(f"等待确认框展示超时（已展示 {len(self._presentations)} 个，期望 > {after}）")

    # ---- 测试驱动 --------------------------------------------------------

    def answer(self, request_id: str, decision: str, *, request_digest: str | None = None) -> bool:
        """给一个「正在等待」的确认框投答案；返回是否被接受（迟到/已关闭 → False）。

        `request_digest` 缺省为**该框展示时绑定的摘要**（正常路径）；显式传别的值
        就构造「回执指向另一份快照」的违约场景。
        """
        with self._lock:
            event = self._pending.get(request_id)
            if event is None:
                return False
            if request_id in self._answers:
                return False
            digest = request_digest if request_digest is not None else self._digests.get(request_id)
            self._answers[request_id] = ConfirmDecision(request_id, decision, digest)
        event.set()
        return True

    def answer_late(self, request_id: str, decision: str = DECISION_ALLOW) -> None:
        """模拟「迟到点击」：不投递给任何等待者，只记录下来供断言。"""
        with self._lock:
            self.late_decisions.append(ConfirmDecision(request_id, decision))

    # ---- ConfirmBroker ---------------------------------------------------

    def ask(
        self,
        presentation: ConfirmPresentation,
        *,
        request_digest: str,
        window: ConfirmDeadline,
        on_shown: Callable[[], None],
    ) -> ConfirmDecision:
        request_id = presentation.request_id
        if not self.surface_available:
            with self._lock:
                self._presentations.append(presentation)
                self._asked.notify_all()
            return ConfirmDecision(request_id, DECISION_NO_SURFACE)
        with self._lock:
            self._presentations.append(presentation)
            self._asked.notify_all()
            closed_reason = self._closed.get(request_id)
            if closed_reason is not None:
                # 关闭早于展示：直接按关闭原因返回，绝不弹窗（T9b / 取消入口）。
                return ConfirmDecision(request_id, _decision_for_close(closed_reason))
            event = threading.Event()
            self._pending[request_id] = event
            self._digests[request_id] = str(request_digest)
            self._shown.append(request_id)
        # 「展示」= 这一刻：T8 的 60s 从这里起算（不是从准备展示起算）。
        window.start()
        on_shown()
        answered = event.wait(window.remaining())
        with self._lock:
            if answered:
                decision = self._answers.pop(request_id, None)
                self._pending.pop(request_id, None)
                if decision is not None:
                    return decision
            else:
                self._pending.pop(request_id, None)
                # 超时之后到达的答案属于迟到点击：丢弃（T8），本轮按 `expired` 落终态。
                late = self._answers.pop(request_id, None)
                if late is not None:
                    self.late_decisions.append(late)
                return ConfirmDecision(request_id, DECISION_EXPIRED)
            # 被 close() 打断：`close` 已经把原因写进 `_closed`。
            return ConfirmDecision(request_id, _decision_for_close(self._closed.get(request_id, "cancelled")))

    def close(self, request_id: str, reason: str) -> None:
        with self._lock:
            self._closed[request_id] = reason
            event = self._pending.get(request_id)
        if event is not None:
            event.set()

    # ---- 清理 ------------------------------------------------------------

    def reset(self) -> None:
        with self._lock:
            self._presentations.clear()
            self._answers.clear()
            self._closed.clear()
            self._shown.clear()
            self._digests.clear()
            self.late_decisions.clear()
            self._pending.clear()


def _decision_for_close(reason: str) -> str:
    if reason in (DECISION_SUPERSEDED, DECISION_CANCELLED, DECISION_EXPIRED, DECISION_NO_SURFACE):
        return reason
    if reason == DECISION_DENY:
        return DECISION_DENY
    return DECISION_CANCELLED


def tier_word(tier: int) -> str:
    """档位的**人话**（`L2`/`L3` 是内部标识，只进审计与摘要，不上界面）。

    P2-c（2026-10-31 第三轮复审）：上一轮把确认卡标题旁的标签改成了这三档说法，而
    设置页那张只读的「可用配方与状态」还留着 `[L2]`/`[L3]`。两处口径合成这一处，
    改词只改这里。
    """
    value = int(tier)
    if value >= 3:
        return "高风险"
    if value >= 2:
        return "中风险"
    return "低风险"


def risk_lines_for(tier: int, *, git_recipes: Iterable[str] = ()) -> tuple[str, ...]:
    """§1.7 的程序生成风险文案（L3 的那条警示；git 配方另有一条）。

    **不出现档位名**（2026-10-31 UI 复审 P1）：`L3` / `L2` 是内部档位标识，用户读到的
    是「高风险 / 中风险」——那件事实由确认卡标题旁的**标签**转达（用 :func:`tier_word`），
    句子不再复述一遍，否则同一件事说三遍（标签一次、括号一次、句子一次）只会稀释真正
    的风险提示。
    """
    lines = ["本次执行以当前用户权限运行，可能读写任意文件、访问网络、启动其他程序。"]
    if tier >= 3:
        lines.insert(0, "这次执行会运行代码。")
    lines.append("确认只覆盖这一次执行，不冻结被运行代码之后的行为与依赖。")
    return tuple(lines)
