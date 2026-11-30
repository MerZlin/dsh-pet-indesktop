# -*- coding: utf-8 -*-
"""助手侧 → 桌宠侧的状态镜像内核（纯数据 + 纯函数，**零 Qt**）。

## 为什么有这个文件

`pet/agent_link/` 原来只做**一半**的事：观察**别人**的 agent（DSH / Claude Code /
Cursor / OpenCode），把它们的状态翻译成桌宠动作。**自己的助手在跑任务时桌宠一声
不响**（HARNESS-GAP 2026-10-31 P0-1）——用户让助手改 5 个文件然后切去写文档，
既不知道跑完没有，也不知道它是不是卡在等他点确认。

本文件是缺口的下半截：把助手回合的关键节点（干活 / 等你回答 / 等你批准计划 /
完成 / 失败 / 停止）发布成一个**有界、可去重、带速率限制**的状态事件，并给出
「状态 → 动作名」的纯映射表。呈现走桌宠侧**已经存在**的接缝
（`request_link_anim` / `request_link_idle`：`pet/overlay_shell.py::OverlayShell.request_link_anim`/`::request_link_idle`、
`pet/window.py::PetWindow.request_link_anim`），所以 `overlay_shell.py`（骨架行预算 0 行余量）一行都不用加。

## 三层分工

1. **映射表**（:data:`ACTION_TABLE`）：状态 → 动作名 + 语义关键词 + 速率窗口 +
   一句人话。数据驱动、可测、换角色包不用改代码（精确名缺失时按关键词回退）。
2. **决策**（:func:`rejection_reason` + :class:`AssistantMirrorPublisher`）：有界
   状态集合、连续重复去重、每种状态一个速率窗口、未知状态拒收。纯函数 + 一把小锁。
3. **通路**（:class:`DirectPort`；Qt 那半边在 `assistant_mirror_link.py`）：把
   ``(kind, name)`` 送到桌宠。桌宠不在 / 接缝没装配 / 素材里没这个动作 / 桌宠侧
   抛异常，**一律静默降级**——只记一个原因码，不弹窗、不抛、不重试风暴。

## 与跨来源事件四档仲裁的关系（两个正交的轴）

下面的 ``PRIORITY_AMBIENT / PRIORITY_RESULT / PRIORITY_SALIENT`` 与
``pet/agent_link/event_priority.py`` 的 ``TIER_*`` 回答两个不同的问题，不互相
派生、也没有映射表：

- **本文件的三档**管「**一个动作怎么上桌面**」：桌宠侧待播坑位只有一个，显著态
  不许被随后的动作顶掉（判据在 ``request_link_anim(name, priority=)`` 那一侧）；
- **event_priority 的四档**（①紧急停止 / ②安全点批量 / ③独立轻量 / ④纯呈现）
  管「**一个事件怎么进队列**」：能不能合并、能不能丢、要不要等安全点、谁排前面，
  判据只看事件自己的 ``method`` / ``subject``。

落点因此是串行而不是重叠的：镜像事件（``mirror.*`` / ``pet.anim`` / ``anim``
命名空间）在 event_priority 里**一律落 ④「纯呈现」**，它是什么动画优先级由
:func:`priority_for_name` 在**出队之后、投递那一刻**反查本表决定。反过来，本表里
是 ``SALIENT`` 的「等你回答」，在 event_priority 是 ②（保序、不可丢）——两个判断
各说各的一半，谁都不覆盖谁。三档的取值（0/1/2）本批一字未改，event_priority 也
不 import 它们。

## 不做的事（刻意）

- 不加偏好键、不加设置项（本批零新增配置面）；
- 不碰 `_on_agent_state`：外部 agent 那条链路的去抖/节流/完成确认一行未改，
  两条通路只在 `request_link_anim` 这一个**既有**落点汇合；
- 不做"状态机"：助手侧什么算一个回合由助手自己说了算（`turn.py` / `panel.py`），
  本模块只认六个已声明的状态，表外一律拒收——这样"镜像"不会变成第二个真源。
"""

from __future__ import annotations

import inspect
import logging
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Iterable, Protocol, runtime_checkable

log = logging.getLogger("dsh-pet-standalone")

# ---------------------------------------------------------------- 状态（有界）
STATE_WORKING = "working"
STATE_AWAITING_ANSWER = "awaiting_answer"
STATE_AWAITING_PLAN = "awaiting_plan"
STATE_DONE = "done"
STATE_FAILED = "failed"
STATE_STOPPED = "stopped"

#: 镜像认的状态全集。**表外状态一律拒收**（原因码 ``unknown_state``）：助手侧若
#: 想加一个新状态，必须同时在这里和 :data:`ACTION_TABLE` 里加一条——那样"桌宠该
#: 怎么表现"就是一个必须回答的问题，而不是悄悄没人管。
MIRROR_STATES: tuple[str, ...] = (
    STATE_WORKING,
    STATE_AWAITING_ANSWER,
    STATE_AWAITING_PLAN,
    STATE_DONE,
    STATE_FAILED,
    STATE_STOPPED,
)

# ---------------------------------------------------------------- 动作种类
KIND_ANIM = "anim"   # 播一段动作（``request_link_anim``）
KIND_IDLE = "idle"   # 回待机（``request_link_idle``）

# ---------------------------------------------------------------- 原因码（有界）
REASON_DEDUPED = "deduped"
REASON_RATE_LIMITED = "rate_limited"
REASON_NO_PORT = "no_port"
REASON_NO_ACTION = "no_action"
REASON_UNKNOWN_STATE = "unknown_state"
REASON_HIDDEN = "hidden"
REASON_DELIVERY_FAILED = "delivery_failed"

#: 所有**未投递**的原因码。``stats()["reasons"]`` 的键就是这一集合——固定 7 个
#: 键、只增计数不增键（镜像跑一整天也不会因为状态种类而涨内存）。
PUBLISH_REASONS: frozenset[str] = frozenset({
    REASON_DEDUPED,
    REASON_RATE_LIMITED,
    REASON_NO_PORT,
    REASON_NO_ACTION,
    REASON_UNKNOWN_STATE,
    REASON_HIDDEN,
    REASON_DELIVERY_FAILED,
})

# ---------------------------------------------------------------- 速率窗口
#: 环境态（干活）的窗口：它是一段**持续**的状态，隔一会儿再报一次是"仍在忙"，
#: 与"要你看一眼"的提醒不是一个量级。
AMBIENT_WINDOW_S = 6.0
#: 显著态（等你回答 / 等你批准 / 完成 / 失败 / 停止）的窗口：桌宠一段动作本身
#: 就是 3–8 秒，3 秒内同一状态重发只会把正在播的动作顶掉。
SALIENT_WINDOW_S = 3.0


# ---------------------------------------------------------------- 优先级（三档）
#: 桌宠侧接缝 ``request_link_anim(name, priority=)`` 的取值域。判据（桌宠侧实现，
#: 两侧同款）：一次性动作在播 **且** 待播坑位里的优先级严格高于新请求 ⇒ 新请求
#: 被丢弃（待播是单槽，"最新覆盖旧的"会让第三个状态顶掉中间那个）。
#:
#: 分档的语义是「用户此刻该不该抬头」：
#: - ``AMBIENT``：环境态（干活），随时可以被别人顶掉；
#: - ``RESULT``：收尾（完成），播完自己回待机，别抢"等你处理"的坑；
#: - ``SALIENT``：要你在场（等你回答 / 等你批准 / 失败），宁可丢后续也不许被顶掉。
PRIORITY_AMBIENT = 0
PRIORITY_RESULT = 1
PRIORITY_SALIENT = 2


@dataclass(frozen=True)
class MirrorAction:
    """一个状态在桌宠身上长什么样（纯数据）。

    ``name`` 是首选动作名；换角色包时精确名可能不存在，按 ``keywords`` 在真实
    素材名里做语义回退（与外部 agent 那条路的 ``_LINK_*_KEYWORDS`` 同款判据）。
    """

    state: str
    kind: str
    name: str
    keywords: tuple[str, ...]
    window_s: float
    summary: str
    #: 三档之一（``PRIORITY_*``）：桌宠侧待播坑位只一个，这一列决定"谁不许顶掉谁"。
    priority: int


#: 状态 → 动作。**这是唯一真源**：报告里那张「状态 → 桌宠表现」的表由它生成，
#: 测试逐状态断言"有确定动作"，任何人想加状态都必须先回答"桌宠怎么表现"。
ACTION_TABLE: dict[str, MirrorAction] = {
    STATE_WORKING: MirrorAction(
        state=STATE_WORKING,
        kind=KIND_ANIM,
        name="工作状态-忙碌点按",
        keywords=("忙碌", "点按", "敲击", "打字", "写代码", "干活"),
        window_s=AMBIENT_WINDOW_S,
        summary="低头忙活（点按 / 敲键盘），一直在干活的样子",
        priority=PRIORITY_AMBIENT,
    ),
    STATE_AWAITING_ANSWER: MirrorAction(
        state=STATE_AWAITING_ANSWER,
        kind=KIND_ANIM,
        name="工作状态-思考冒泡",
        keywords=("思考", "冒泡"),
        window_s=SALIENT_WINDOW_S,
        summary="头顶冒个思考泡：它问了你一句，正在等你回答",
        priority=PRIORITY_SALIENT,
    ),
    STATE_AWAITING_PLAN: MirrorAction(
        state=STATE_AWAITING_PLAN,
        kind=KIND_ANIM,
        name="工作状态-原地踱步张望",
        keywords=("踱步", "张望"),
        window_s=SALIENT_WINDOW_S,
        summary="原地踱步张望：方案已经摆出来了，等你点「开始执行」",
        priority=PRIORITY_SALIENT,
    ),
    STATE_DONE: MirrorAction(
        state=STATE_DONE,
        kind=KIND_ANIM,
        name="工作状态-雀跃庆祝",
        keywords=("雀跃", "庆祝", "鼓掌", "开心"),
        window_s=SALIENT_WINDOW_S,
        summary="雀跃庆祝一下，播完自己回待机",
        priority=PRIORITY_RESULT,
    ),
    STATE_FAILED: MirrorAction(
        state=STATE_FAILED,
        kind=KIND_ANIM,
        name="工作状态-垂头叹气冒汗",
        keywords=("垂头", "叹气", "冒汗", "失败"),
        window_s=SALIENT_WINDOW_S,
        summary="垂头叹气冒汗：这一轮失败了，等你处理",
        priority=PRIORITY_SALIENT,
    ),
    STATE_STOPPED: MirrorAction(
        state=STATE_STOPPED,
        kind=KIND_IDLE,
        name="",
        keywords=(),
        window_s=SALIENT_WINDOW_S,
        summary="撤掉正在播的联动动作、回待机：不庆祝也不垂头（不是它的错）",
        priority=PRIORITY_AMBIENT,
    ),
}


def action_for(state: Any) -> MirrorAction | None:
    """状态 → 映射表条目；表外状态返回 None（调用方按 ``unknown_state`` 处理）。"""
    return ACTION_TABLE.get(str(state or "").strip())


def resolve_action(state_or_action: "str | MirrorAction", available: Iterable[str] | None) -> str | None:
    """在**当前角色包的真实动作名**里解析出这一状态该播哪个。

    - 精确名命中 → 直接用它；
    - 否则按 :attr:`MirrorAction.keywords` 的顺序做子串回退（换角色包时动作名
      不统一，与外部 agent 的 ``_LINK_BREAK_KEYWORDS`` 同一判据）；
    - 一个都对不上 → ``None``（调用方静默跳过，绝不自造不存在的动作名）；
    - ``kind == idle`` 的状态 → ``""``（回待机不需要素材名）。
    """
    action = state_or_action if isinstance(state_or_action, MirrorAction) else action_for(state_or_action)
    if action is None:
        return None
    if action.kind == KIND_IDLE:
        return ""
    names = [str(n) for n in (available or ()) if str(n or "")]
    if not names:
        return None
    if action.name in names:
        return action.name
    for keyword in action.keywords:
        for name in names:
            if keyword in name:
                return name
    return None


# ---------------------------------------------------------------- 优先级反查
def priority_for_name(name: Any) -> int:
    """已解析动作名 → 它属于哪一档（从 :data:`ACTION_TABLE` 反查）。

    为什么需要反查：Qt 那半边的排队信号载荷只有 ``(kind, name)``
    （``assistant_mirror_link`` 的 ``Signal(str, str)``），投递那一刻手里已经没有
    ``MirrorAction`` 了。判据与 :func:`resolve_action` 同源（精确名命中在前、
    关键词命中在后），**多档命中取最高档**——宁可多放行一次显著态，也不许把
    "等你回答"降级成"干活"；一个都对不上按 ``AMBIENT``（最容易被顶掉的那档），
    绝不伪造显著态。
    """
    text = str(name or "")
    if not text:
        return PRIORITY_AMBIENT
    best = PRIORITY_AMBIENT
    for action in ACTION_TABLE.values():
        if action.kind != KIND_ANIM or action.priority <= best:
            continue
        if action.name == text or any(keyword in text for keyword in action.keywords):
            best = action.priority
    return best


def rejection_reason(state: Any, now: float, last_state: str,
                     last_at_by_state: dict[str, float]) -> str | None:
    """速率/去重判据（纯函数）。

    返回 ``None`` = 该发；否则返回拒收原因码：

    - ``unknown_state``：表外状态；
    - ``deduped``：与**上一次真的发出去**的状态相同且还在窗口内（同一状态连发
      10 次只会出 1 次）；
    - ``rate_limited``：不是上一次那个、但它自己还在窗口内（A→B→A 抖）。

    ``now - last_at`` 为负数（注入时钟回拨 / 系统休眠后的怪值）视为**过期**，
    否则一个回拨就能把某个状态永久锁死。
    """
    action = action_for(state)
    if action is None:
        return REASON_UNKNOWN_STATE
    last_at = last_at_by_state.get(action.state)
    if last_at is not None:
        elapsed = now - last_at
        if 0.0 <= elapsed < action.window_s:
            return REASON_DEDUPED if action.state == last_state else REASON_RATE_LIMITED
    return None


# ---------------------------------------------------------------- 桌宠侧探针
def sink_has_link_seam(sink: Any) -> bool:
    """桌宠侧是否装配了联动接缝（``request_link_anim``）。

    只做属性读，**不调 Qt**：发布可能发生在助手的工作线程上，这里必须是线程安全
    的纯 Python 判断，可见性那一步留到投递时刻（GUI 线程）再问。
    """
    return callable(getattr(sink, "request_link_anim", None))


def sink_is_visible(sink: Any) -> bool:
    """桌宠此刻是否可见（隐藏期不播动作：零功耗语义，与外部 agent 那条路一致）。"""
    probe = getattr(sink, "isVisible", None)
    if not callable(probe):
        return True  # 没有可见性面的宿主（测试替身 / 无窗）按"可见"处理
    try:
        return bool(probe())
    except Exception:  # pragma: no cover - 窗已销毁
        log.debug("assistant-mirror: 读桌宠可见性失败", exc_info=True)
        return False


def sink_acts(sink: Any) -> list[str]:
    """当前角色包的动作名清单（``cats['acts']``）；没有就空表。"""
    cats = getattr(sink, "cats", None)
    if not isinstance(cats, dict):
        return []
    acts = cats.get("acts")
    return [str(a) for a in acts if str(a or "")] if acts else []


def delivery_target(sink: Any, action: MirrorAction) -> tuple[str, str] | None:
    """``action`` 落到 ``sink`` 上是哪一对 ``(kind, name)``；素材缺 → ``None``。"""
    if action.kind == KIND_IDLE:
        return (KIND_IDLE, "")
    name = resolve_action(action, sink_acts(sink))
    if name is None:
        return None
    return (KIND_ANIM, name)


def deliver_to_sink(sink: Any, kind: str, name: str) -> tuple[bool, str]:
    """把一对 ``(kind, name)`` 真正送到桌宠；返回 ``(是否送到, 原因码)``。

    只在**拥有该桌宠的线程**上调用（Qt 宿主即 GUI 线程）。任何异常都收成
    ``delivery_failed`` —— 桌宠侧坏掉不能反过来炸掉助手回合。

    动作带**优先级**（:func:`priority_for_name` 从同一张表反查，见该函数的理由）：
    桌宠侧的待播坑位只有一个，显著态（等你回答 / 批准 / 失败）不许被随后的
    "干完了"顶掉。接缝收不收这个参数按**类**探一次，不逐次试错。
    """
    if not sink_has_link_seam(sink):
        return (False, REASON_NO_PORT)
    if not sink_is_visible(sink):
        return (False, REASON_HIDDEN)
    try:
        if kind == KIND_IDLE:
            idle = getattr(sink, "request_link_idle", None)
            if not callable(idle):
                return (False, REASON_NO_PORT)
            idle()
        else:
            _call_link_anim(sink, str(name), priority_for_name(name))
    except Exception:
        log.debug("assistant-mirror: 桌宠侧投递失败 kind=%s name=%s", kind, name, exc_info=True)
        return (False, REASON_DELIVERY_FAILED)
    return (True, "")


#: 接缝是否收 ``priority``：按**类**探一次（``inspect.signature``），稳态只查一次表。
#: 生产接缝有两种形态——桌宠窗口（``window.py`` / ``overlay_shell.py``）收
#: ``priority``，单进程多窗的扇出代理（``multi_window_shared.MultiWindowProxy``）
#: 只收动作名。**不**用「每次先带着 priority 调一次、抛 TypeError 再退回」：那会给
#: 每一次投递平白加一次异常构造（实测 0.8 µs，是本功能自身开销 0.6 µs 的 1.3 倍，
#: 见本批报告），并把正常与降级混在同一条路径上。按类缓存 ⇒ 表的大小 = 见过的
#: 桌宠类数（生产 3 个），有界。
_SEAM_TAKES_PRIORITY: dict[type, bool] = {}


def _seam_accepts_priority(sink: Any) -> bool:
    """接缝形参里有 ``priority``（或收 ``**kwargs``）⇒ True。"""
    fn = getattr(sink, "request_link_anim", None)
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):  # 内建/怪替身：按"只收动作名"处理，最保守
        return False
    if "priority" in params:
        return True
    return any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())


def _call_link_anim(sink: Any, name: str, priority: int) -> None:
    """把动作名递给接缝；接缝收 ``priority`` 就一并递（真传，不做异常兜底）。"""
    takes = _SEAM_TAKES_PRIORITY.get(type(sink))
    if takes is None:
        takes = _seam_accepts_priority(sink)
        _SEAM_TAKES_PRIORITY[type(sink)] = takes
    if takes:
        sink.request_link_anim(name, priority)
    else:
        sink.request_link_anim(name)


# ---------------------------------------------------------------- 端口
@runtime_checkable
class MirrorPort(Protocol):
    """镜像端口：内核只认识这三件事。"""

    def available(self) -> bool: ...

    def target(self, action: MirrorAction) -> tuple[str, str] | None: ...

    def deliver(self, kind: str, name: str) -> None: ...


class NullPort:
    """桌宠不在 / 通路未装配时的端口：``available()`` 恒 False，什么都不做。"""

    def available(self) -> bool:
        return False

    def target(self, action: MirrorAction) -> tuple[str, str] | None:  # pragma: no cover - 不可达
        return None

    def deliver(self, kind: str, name: str) -> None:  # pragma: no cover - 不可达
        return None

    def bind_publisher(self, publisher: "AssistantMirrorPublisher") -> None:
        return None


class DirectPort:
    """同步端口（零 Qt）：给没有事件循环的宿主与测试用。

    投递就发生在调用线程上——所以它**不是**"非阻塞"的那一档；生产装配走
    `assistant_mirror_link.AssistantMirrorLink`（排队到 GUI 线程）。
    """

    def __init__(self, sink: Any = None) -> None:
        self._sink = sink
        self._publisher: AssistantMirrorPublisher | None = None

    def bind_publisher(self, publisher: "AssistantMirrorPublisher") -> None:
        self._publisher = publisher

    def set_sink(self, sink: Any) -> None:
        self._sink = sink

    def available(self) -> bool:
        return sink_has_link_seam(self._sink)

    def target(self, action: MirrorAction) -> tuple[str, str] | None:
        return delivery_target(self._sink, action)

    def deliver(self, kind: str, name: str) -> None:
        ok, reason = deliver_to_sink(self._sink, kind, name)
        if self._publisher is not None:
            self._publisher.note_delivery(ok, reason)


# ---------------------------------------------------------------- 发布器
class AssistantMirrorPublisher:
    """有界 + 去重 + 限速 + 非阻塞的发布器（线程安全）。

    ``publish(state)`` 的成本是一次表查询 + 一次字典比较 + 一次端口调用；
    真正的呈现由端口负责，Qt 端口只做 ``Signal.emit``（排队到 GUI 线程），
    所以**桌宠侧慢不会拖住助手回合**。
    """

    def __init__(self, port: MirrorPort | None = None, *,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self._lock = threading.Lock()
        self._clock = clock
        self._port: MirrorPort = port if port is not None else NullPort()
        self._attempts = 0
        self._accepted = 0
        self._delivered = 0
        self._reasons: dict[str, int] = {code: 0 for code in PUBLISH_REASONS}
        self._last_state = ""
        self._last_at_by_state: dict[str, float] = {}
        bind = getattr(self._port, "bind_publisher", None)
        if callable(bind):
            bind(self)

    # ------------------------------------------------------------ 装配
    def set_port(self, port: MirrorPort | None) -> None:
        with self._lock:
            self._port = port if port is not None else NullPort()
        bind = getattr(self._port, "bind_publisher", None)
        if callable(bind):
            bind(self)

    @property
    def port(self) -> MirrorPort:
        return self._port

    # ------------------------------------------------------------ 发布
    def publish(self, state: Any, *, now: float | None = None) -> bool:
        """发布一个助手状态。返回是否**决定要发**（不是"呈现在屏上"，见 stats）。

        任何输入都不抛：表外状态、桌宠不在、素材缺失、桌宠侧异常，全部收成原因码。
        已装配端口时，本方法的开销是微秒级且不等待桌宠。
        """
        state = str(state or "").strip()
        now = self._clock() if now is None else now
        with self._lock:
            self._attempts += 1
            action = action_for(state)
            if action is None:
                reason = REASON_UNKNOWN_STATE
            elif not self._port.available():
                reason = REASON_NO_PORT
            else:
                reason = rejection_reason(state, now, self._last_state, self._last_at_by_state)
                if reason is None:
                    target = self._port.target(action)
                    if target is None:
                        reason = REASON_NO_ACTION
            if reason is not None:
                self._reasons[reason] += 1
                return False
            # 记账放在**决定时刻**：连发 10 次时后 9 次必须立刻看见"刚发过"，
            # 若等到投递完成再记（排队到 GUI 线程）就会 10 次全放行。
            self._last_state = state
            self._last_at_by_state[state] = now
            self._accepted += 1
        try:
            self._port.deliver(target[0], target[1])
        except Exception:  # 端口自己坏掉：同样不许穿到助手回合
            log.debug("assistant-mirror: 端口投递抛出", exc_info=True)
            with self._lock:
                self._reasons[REASON_DELIVERY_FAILED] += 1
        return True

    def note_delivery(self, ok: bool, reason: str = "") -> None:
        """端口回报投递结果（Qt 端口在 GUI 线程回）。只动计数器。"""
        with self._lock:
            if ok:
                self._delivered += 1
            else:
                self._reasons[reason if reason in PUBLISH_REASONS else REASON_DELIVERY_FAILED] += 1

    def reset(self) -> None:
        """清空速率窗口与计数（拆装桌宠 / 换角色包后可重新开始）。"""
        with self._lock:
            self._attempts = 0
            self._accepted = 0
            self._delivered = 0
            self._reasons = {code: 0 for code in PUBLISH_REASONS}
            self._last_state = ""
            self._last_at_by_state = {}

    def stats(self) -> dict[str, Any]:
        """计数快照（键集合固定，无界增长为零）。"""
        with self._lock:
            return {
                "attempts": self._attempts,
                "accepted": self._accepted,
                "delivered": self._delivered,
                "reasons": dict(self._reasons),
                "last_state": self._last_state,
                "tracked_states": len(self._last_at_by_state),
            }
