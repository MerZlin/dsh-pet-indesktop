# -*- coding: utf-8 -*-
"""确认框的抽象接口 + 测试用 fake（SPEC §1.7 / §2.3.2 T5–T8；GUI 适配器在阶段三b）。

协调器**只认这个接口**：它把「要展示什么」交给 broker，broker 负责在 GUI 线程弹出
模态确认框、把用户决定送回来。产品里不这样做的后果是状态机与 Qt 事件循环互相绑死，
每个时序用例都得拉起真窗口。

三条必须由 broker 契约保证的事，写在接口上而不是某个实现里：

1. **`on_shown()` 是「确认框实际展示」的唯一信号**（T5）。协调器在收到它时才扣确认
   预算、才写账本——所以 broker **不许**在没真的展示时调用它。fake 在 `ask()` 一开始
   就调用，因为它的「展示」是立即可见的。
2. **`close()` 必须能打断一个正在等待的 `ask()`**，并且**在 `ask()` 之前到达的
   `close()` 也要生效**（T9b / 取消入口可能早于窗口创建）。晚到的关闭不许丢掉：
   fake 用 `_closed` 记住它，下一次 `ask()` 立刻返回。
3. **`ask()` 必须自己守着 deadline**（60s，T8）。超时返回 `expired`；此后再来的点击
   属于「迟到点击」，**必须丢弃**——fake 把它们记在 `late_decisions` 里供断言。

`decision` 的取值是封闭集合：`allow` / `deny` / `expired` / `no_surface` /
`superseded` / `cancelled`。协调器不解析自由文本，只按这六种走迁移表。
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
    "ConfirmDecision",
    "ConfirmPresentation",
    "ManualConfirmBroker",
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
    """确认框要展示的内容（§1.7：标题/风险说明/按钮由程序生成，模型只进数据区）。"""

    request_id: str
    recipe_id: str
    effective_tier: int
    argv_display: tuple[str, ...]
    cwd_role: str
    timeout_s: int
    title: str
    risk_lines: tuple[str, ...] = ()
    tier_lines: tuple[str, ...] = ()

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


@dataclass(frozen=True, slots=True)
class ConfirmDecision:
    """用户决定。`request_digest` 只在 `allow` 时有意义（一次性授权绑定哪份快照）。"""

    request_id: str
    decision: str
    request_digest: str | None = None

    def __post_init__(self) -> None:
        if self.decision not in DECISIONS:
            raise ValueError(f"decision 不在 {sorted(DECISIONS)} 内：{self.decision!r}")


class ConfirmBroker(ABC):
    """确认框适配层。GUI 实现见阶段三b；测试用 :class:`ManualConfirmBroker`。"""

    @abstractmethod
    def ask(
        self,
        presentation: ConfirmPresentation,
        *,
        request_digest: str,
        deadline_mono: float,
        on_shown: Callable[[], None],
    ) -> ConfirmDecision:
        """展示确认框并等待决定（最多到 `deadline_mono`）。

        `on_shown()` 必须在**实际展示的那一刻**调用一次，且只调用一次。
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
        """给一个「正在等待」的确认框投答案；返回是否被接受（迟到/已关闭 → False）。"""
        with self._lock:
            event = self._pending.get(request_id)
            if event is None:
                return False
            if request_id in self._answers:
                return False
            self._answers[request_id] = ConfirmDecision(request_id, decision, request_digest)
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
        deadline_mono: float,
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
            self._shown.append(request_id)
        on_shown()
        remaining = max(0.0, deadline_mono - time.monotonic())
        answered = event.wait(remaining)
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
            self.late_decisions.clear()
            self._pending.clear()


def _decision_for_close(reason: str) -> str:
    if reason in (DECISION_SUPERSEDED, DECISION_CANCELLED, DECISION_EXPIRED, DECISION_NO_SURFACE):
        return reason
    if reason == DECISION_DENY:
        return DECISION_DENY
    return DECISION_CANCELLED


def risk_lines_for(tier: int, *, git_recipes: Iterable[str] = ()) -> tuple[str, ...]:
    """§1.7 的程序生成风险文案（L3 的红色警示；git 配方另有一条）。"""
    lines = ["本次执行以当前用户权限运行，可能读写任意文件、访问网络、启动其他程序。"]
    if tier >= 3:
        lines.insert(0, "高风险：这次执行会运行代码（L3）。")
    lines.append("确认只覆盖这一次执行，不冻结被运行代码之后的行为与依赖。")
    return tuple(lines)
