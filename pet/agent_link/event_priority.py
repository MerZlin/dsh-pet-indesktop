# -*- coding: utf-8 -*-
"""跨来源事件的四档优先级仲裁（纯数据 + 纯函数 + 一个有界队列，**零 Qt**）。

## 为什么有这个文件

产品里的事件来自四个互不相识的上游：聊天事件（`chat/*`）、harness 事件
（`harness_client` 的 JSON-RPC 通知）、任务事件（job/turn/step）、桌宠镜像
（`assistant_mirror` 发布的状态）。它们今天**各排各的队**，没有人回答过一个
共同问题：「这条事件能不能丢、能不能合并、要不要等一个安全点、谁排前面」。

`assistant_mirror.PRIORITY_AMBIENT/RESULT/SALIENT` 回答的**不是**这个问题——它
管的是「一个动作怎么上桌面」（桌宠侧待播坑位只有一个，显著态不许被后面的动作
顶掉）。见下面「与三档动画优先级的关系」。

本文件补的是**入队那一侧**：四档判据 + 一张「谁可以顶掉谁」的表 + 一个能把这
四档真正跑起来的队列。判据只看事件自己的 ``method`` / ``subject`` 两个字段，
**不读调用方自报的优先级**（调用方想抬高自己，只能改名，改不了档）。

## 四档

| 档 | 名字 | 谁在这里 | 合并 | 丢弃 | 顺序 | 投递时机 |
|---|------|---------|-----|-----|------|---------|
| ① | ``urgent`` 紧急停止 | 取消 / 终止回执 | 不许 | 不许 | 保持 | 立刻 |
| ② | ``safe_point`` 安全点批量 | 工具结果、状态迁移、审批与提问、回合终态 | 不许 | 不许 | **必须保序** | 安全点 |
| ③ | ``light`` 独立轻量 | 进度 / 计数 / 用量 / 心跳读数 | 按 subject 合并 | 窗口内丢最旧 | 不保证 | 窗口到点或安全点 |
| ④ | ``presentation`` 纯呈现 | 动画 / 环境态 / 镜像状态 / 流式文本片段 | 按 subject + 窗口合并 | 可丢 | 不保证 | 窗口到点或安全点 |

档位的语义是**送达义务**，不是"重不重要"：

- ① **必须立即送达，不可被合并或丢弃**。取消/终止回执丢一条，用户就会以为
  已经停了、而它还在跑——这类事件没有任何"省一条"的余地。
- ② **保序、可在安全点批量、不可乱序**。工具结果是后续推理的输入，把两个结果
  换位比晚一点更糟；批量只是"攒到安全点一起交"，改不了先后。
- ③ **可合并、可在窗口内丢弃最旧**。进度读数只有最新那个有意义，抖动的中间值
  是噪声。
- ④ **按窗口合并**。动画/环境态是"此刻应该长什么样"，不是流水账。

## 谁可以顶掉谁

「顶掉」在这个模块里只有两种落法，不会混在一起：

1. **排到前面**（lane 顺序）：① 永远最先出队，② 只在安全点整批出队。
2. **真正逐出**，且**只逐出可丢弃档**（③/④）：新事件与待发条目 subject 相同、
   且新档在 :data:`TIER_RULES` 里声明能顶它时，待发那条被逐出（记一次 dropped）。

因此 :func:`may_preempt` 返回 True 并不意味着"对方消失"：

- ① 顶得动 ②③④。② 不因此丢失（只被跳队，仍在队列里等安全点，保序照旧）；
  ③④ 同 subject 的待发条目**当场被逐出**（已被更权威的事件取代）。
- ② 顶得动 ③④（同样只逐出同 subject 的那条读数）。
- ③ 顶得动 ④（同 subject）。
- ④ 谁也顶不动：它只和自己按窗口合并。
- **谁都顶不动 ①**：取消回执没有"排到后面"的选项，也不会被合并。

合并 ≠ 顶掉：③④ 同档同 subject 是**合并**（条数加一、值取最新、窗口从**第一次**
入队那一刻起算，不因合并而延长），队列条数不增。

## 判据只看 method / subject

:func:`classify` 接收两个字符串；:func:`classify_event` 从事件里只摘这两个字段
（JSON-RPC 信封允许把 subject 写在 ``params`` 里；统一事件协议 ``agent-event/v1``
把方法名写在 ``event`` 上，那一维按 method 对待）。两维的优先顺序是**结构性的**：

1. 两维都对得上的规则（表头组合）先判定 —— 它专门钉住"方法名读起来和 subject
   读起来不一样"的那几处，例如 ``turn.state`` + ``progress`` 是读数（③）而不是
   状态迁移（②），``turn.state`` + ``stopped`` 是取消回执（①）而不是状态迁移，
   ``mirror.state`` + ``stopped`` 是回待机（④）而不是停止回执；
2. 然后才是单维规则，**方法名先于 subject**（命名空间更具体）。

判不出来就是判不出来：两维都是空的记 ``missing_fields``，其余记
``unknown_event``，``tier`` 为 ``None``——**绝不默认成最高档**。队列对它的处理
是**明确拒收**（:data:`OUTCOME_REFUSED`，可被调用方读到并计数），不是悄悄塞进
某一档。加一个新事件名的正确做法是往 :data:`RULES` 加一条规则，与本仓
``ACTION_TABLE`` / ``unknown_state`` 同一条纪律。

## 与三档动画优先级的关系（两个正交的轴）

``assistant_mirror.PRIORITY_*`` 与这里的 ``TIER_*`` 回答两个不同的问题，**不互相
派生，也没有映射表**：

- ``PRIORITY_AMBIENT(0) / PRIORITY_RESULT(1) / PRIORITY_SALIENT(2)`` 管的是
  「**一个动作怎么上桌面**」：桌宠侧待播坑位只有一个，显著态不许被随后的动作顶掉；
- ``TIER_URGENT / TIER_SAFE_POINT / TIER_LIGHT / TIER_PRESENTATION`` 管的是
  「**一个事件怎么进队列**」：能不能合并、能不能丢、要不要等安全点、谁排前面。

所以镜像事件（method 属 ``mirror`` / ``pet.anim`` / ``anim`` 命名空间）在**本模块
一律落 ④**——它是什么动画优先级，由 ``assistant_mirror.priority_for_name`` 在
**出队之后、投递那一刻**反查决定，入队阶段不参与仲裁。反过来，一条在
``assistant_mirror`` 里是 ``SALIENT`` 的「等你回答」，在本模块是 ②（保序、不可丢），
两个判断各说各的一半，谁都不覆盖谁。

本模块**不 import** 那三个常量，也不改它们的取值（0/1/2 一字未动，见
``tests/test_event_priority.py`` 的取值钉子）：把两个轴的数值绑死，下一个人想调
任何一个轴都会踩到另一个。

## 不做的事（刻意）

- 不做"第二份事件总线"：本模块只给判据与队列，不新开线程、不碰 Qt、不发信号；
- 不做投递：出队只是交出一串 :class:`PendingEvent`，谁来送是调用方的事；
- 不读调用方自报的优先级：事件里带着 ``priority`` / ``tier`` / ``urgency`` 一律
  无视（有专门用例钉这一条）；
- 不限每分钟速率：速率是 ``assistant_mirror`` 与各上游自己的事，本模块只管
  "同 subject 能不能合并/丢弃/跳队"。
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Mapping

log = logging.getLogger("dsh-pet-standalone")

# ---------------------------------------------------------------- 四档
TIER_URGENT = "urgent"
TIER_SAFE_POINT = "safe_point"
TIER_LIGHT = "light"
TIER_PRESENTATION = "presentation"

#: 从高到低。**这是四档的唯一次序**：出队顺序、统计键序、档位校验都用它。
TIERS: tuple[str, ...] = (TIER_URGENT, TIER_SAFE_POINT, TIER_LIGHT, TIER_PRESENTATION)

# ---------------------------------------------------------------- 投递时机
DELIVERY_IMMEDIATE = "immediate"
DELIVERY_SAFE_POINT = "safe_point"
DELIVERY_WINDOW = "window"

#: ③ 的合并窗口：250 ms 内的进度读数人眼分辨不出，合并掉的是抖动不是信息。
LIGHT_WINDOW_S = 0.25
#: ④ 的合并窗口：与 ``assistant_mirror`` 的 AMBIENT(6 s)/SALIENT(3 s) 同量级
#: （一段动作本身 3–8 秒），但**刻意不 import 它们**——那个数属于投递那一轴。
PRESENTATION_WINDOW_S = 3.0

#: ①② 不设合并窗口，但要有内存闸门：4096 条还没被取走的取消回执意味着消费者
#: 已经死了，此时**明确拒收并记一条 WARNING**好过静默吃内存。正常路径下
#: （有人 drain）①② 一条都不丢。
MAX_URGENT_LANE = 4096
MAX_ORDERED_LANE = 4096
#: ③④ 按 subject 分槽，槽数要有界（不同 session 的进度读数会一直冒出来）。
MAX_LIGHT_KEYS = 64
MAX_PRESENTATION_KEYS = 16


@dataclass(frozen=True)
class TierRule:
    """一档的语义 + 允许的处置（纯数据，报告的表格由它生成）。"""

    tier: str
    label: str
    #: 一句话人话：这一档在承诺什么。
    summary: str
    mergeable: bool
    droppable: bool
    keeps_order: bool
    delivery: str
    #: 这一档能顶掉的档（只对**同 subject** 的待发条目生效，见模块文档）。
    preempts: frozenset[str]
    window_s: float = 0.0


TIER_RULES: dict[str, TierRule] = {
    TIER_URGENT: TierRule(
        tier=TIER_URGENT,
        label="①紧急停止",
        summary="取消/终止回执：必须立即送达，不合并、不丢弃、不被任何档顶掉",
        mergeable=False,
        droppable=False,
        keeps_order=True,
        delivery=DELIVERY_IMMEDIATE,
        preempts=frozenset({TIER_SAFE_POINT, TIER_LIGHT, TIER_PRESENTATION}),
    ),
    TIER_SAFE_POINT: TierRule(
        tier=TIER_SAFE_POINT,
        label="②安全点批量",
        summary="工具结果与状态迁移：保序、可在安全点整批交付，不可乱序、不可丢",
        mergeable=False,
        droppable=False,
        keeps_order=True,
        delivery=DELIVERY_SAFE_POINT,
        preempts=frozenset({TIER_LIGHT, TIER_PRESENTATION}),
    ),
    TIER_LIGHT: TierRule(
        tier=TIER_LIGHT,
        label="③独立轻量",
        summary="进度/计数读数：同 subject 合并、窗口内丢最旧，不保证顺序",
        mergeable=True,
        droppable=True,
        keeps_order=False,
        delivery=DELIVERY_WINDOW,
        preempts=frozenset({TIER_PRESENTATION}),
        window_s=LIGHT_WINDOW_S,
    ),
    TIER_PRESENTATION: TierRule(
        tier=TIER_PRESENTATION,
        label="④纯呈现",
        summary="动画/环境态/流式文本：按窗口合并，谁都能顶它，它谁也顶不动",
        mergeable=True,
        droppable=True,
        keeps_order=False,
        delivery=DELIVERY_WINDOW,
        preempts=frozenset(),
        window_s=PRESENTATION_WINDOW_S,
    ),
}

# ---------------------------------------------------------------- 原因码（有界）
REASON_MISSING_FIELDS = "missing_fields"
REASON_UNKNOWN_EVENT = "unknown_event"
REASON_LANE_FULL = "lane_full"

#: 所有**没进队列**的原因码：``stats()["reasons"]`` 的键就是这一集合（固定 3 个
#: 键、只增计数不增键）。
SUBMIT_REASONS: frozenset[str] = frozenset({
    REASON_MISSING_FIELDS,
    REASON_UNKNOWN_EVENT,
    REASON_LANE_FULL,
})

OUTCOME_QUEUED = "queued"
OUTCOME_MERGED = "merged"
OUTCOME_REFUSED = "refused"

# ---------------------------------------------------------------- 判据用词表
#: 通用信封方法名：它们自身不含档位信息，必须靠 subject 判（``agent-event/v1``
#: 的 ``event``、JSON-RPC 的 ``event`` 通知、各上游的 ``notify``）。
_ENVELOPE_METHODS: tuple[str, ...] = (
    "event", "events", "notify", "notification",
    "rpc.event", "harness.event", "chat.event", "task.event", "job.event", "agent.event",
)

#: ①：取消 / 终止 / 中断 —— 方法名自己就说了这是回执。
_URGENT_METHODS: tuple[str, ...] = (
    "cancel", "cancelled", "canceled", "cancel.resolution", "cancellation",
    "abort", "aborted", "abort.request",
    "terminate", "terminated", "termination",
    "interrupt", "interrupted", "interruption",
    "stop", "stopped", "halt", "halted", "kill", "killed", "shutdown",
)

#: ①：同样的词出现在 subject 上（信封方法的情形）。
_TERMINAL_SUBJECTS: tuple[str, ...] = (
    "cancel", "cancelled", "canceled", "cancel.resolution", "cancellation",
    "abort", "aborted", "terminate", "terminated", "termination",
    "interrupt", "interrupted", "stop", "stopped", "halt", "halted",
    "kill", "killed", "shutdown", "emergency.stop",
    "turn.cancelled", "turn.cancel", "turn.terminated", "turn.interrupted", "turn.stopped",
)

#: ②：工具结果、状态迁移、审批与提问、回合终态。注意**没有**裸 ``state``——
#: 裸 ``state`` 会把 ``mirror.state``（④ 环境态）读到 ② 上去。
_SAFE_POINT_METHODS: tuple[str, ...] = (
    "tool", "tool.result", "tool.call", "turn.state", "turn.terminal",
    "turn.started", "turn.completed", "turn.step", "step", "step.result",
    "state.transition", "transition", "status", "phase",
    "approval", "approval.request", "question", "question.request",
    "plan", "plan.update", "job.state", "task.state", "session.state",
)

_SAFE_POINT_SUBJECTS: tuple[str, ...] = (
    "tool", "tool.result", "tool.call", "state.transition", "transition",
    "turn.terminal", "turn.state", "turn.completed", "turn.started",
    "plan", "plan.update", "approval", "approval.request",
    "question", "question.request", "step", "step.result",
    "job.state", "task.state", "session.state", "status", "phase",
)

#: ③：读数。注意**没有**裸 ``token``——``token`` 是流式文本片段（④），
#: 用量读数叫 ``tokens`` / ``token.count``。
_LIGHT_METHODS: tuple[str, ...] = (
    "progress", "progress.update", "progress.tick", "percent", "ratio",
    "count", "counter", "tick", "heartbeat", "usage", "tokens",
    "token.count", "cost", "cost.update", "eta", "elapsed",
)

_LIGHT_SUBJECTS: tuple[str, ...] = (
    "progress", "progress.update", "percent", "ratio", "count", "counter",
    "tick", "heartbeat", "usage", "tokens", "token.count",
    "cost", "cost.update", "eta", "elapsed",
)

#: ④：动画 / 环境态 / 镜像状态 / 流式文本。
_PRESENTATION_METHODS: tuple[str, ...] = (
    "mirror", "mirror.state", "pet.mirror", "pet.anim", "anim", "animation",
    "idle", "mood", "emotion", "ambient", "atmosphere",
    "stream.delta", "chat.delta", "delta", "typing",
)

_PRESENTATION_SUBJECTS: tuple[str, ...] = (
    "anim", "animation", "mirror.state", "idle", "mood", "emotion",
    "ambient", "stream.delta", "chat.delta", "text.delta", "typing",
)

#: 表头组合用到的宽命名空间：``turn`` 这个方法名太宽（回合里既有读数也有状态迁移
#: 也有取消回执），单维判不出来，交给 :data:`RULES` 头部的组合规则。
_TURN_METHODS: tuple[str, ...] = ("turn",)
_MIRROR_METHODS: tuple[str, ...] = ("mirror", "mirror.state", "pet.mirror", "pet.anim", "anim")


@dataclass(frozen=True)
class Rule:
    """一条判据：``methods`` × ``subjects`` → 档位。

    两维都是"命中其一即可"的词表；``methods`` 为空 = 不看方法名，``subjects``
    为空 = 不看 subject（该档的命名空间命中就够）。空词表不参与"两维组合"那一轮。
    """

    methods: tuple[str, ...]
    subjects: tuple[str, ...]
    tier: str
    why: str


#: **判据的唯一真源**。分三段，段落顺序在 :func:`_compiled` 里被结构性保证
#: （两维组合永远先于单维、方法名永远先于 subject），不是靠这张表的行序。
RULES: tuple[Rule, ...] = (
    # ── 甲、两维组合：方法名与 subject 各自读出来的档不一致的那几处 ──
    Rule(
        methods=_TURN_METHODS,
        subjects=_TERMINAL_SUBJECTS,
        tier=TIER_URGENT,
        why="回合被取消/终止的回执：方法名只说这是回合，subject 才说明它是回执",
    ),
    Rule(
        methods=_TURN_METHODS,
        subjects=_LIGHT_SUBJECTS,
        tier=TIER_LIGHT,
        why="回合里的进度/用量读数仍是读数：方法名宽带不了它进②",
    ),
    Rule(
        methods=_MIRROR_METHODS,
        subjects=_TERMINAL_SUBJECTS,
        tier=TIER_PRESENTATION,
        why="镜像的“停止”是回待机（④），不是取消回执；真回执在 harness/任务那一侧",
    ),
    # ── 乙、方法名自身就是判据（命名空间） ──
    Rule(methods=_URGENT_METHODS, subjects=(), tier=TIER_URGENT,
         why="方法名就是取消/终止/中断：回执无需再看 subject"),
    Rule(methods=_SAFE_POINT_METHODS, subjects=(), tier=TIER_SAFE_POINT,
         why="工具结果 / 状态迁移 / 审批 / 回合终态：保序、安全点交付"),
    Rule(methods=_LIGHT_METHODS, subjects=(), tier=TIER_LIGHT,
         why="进度/计数/用量读数：可合并、可丢最旧"),
    Rule(methods=_PRESENTATION_METHODS, subjects=(), tier=TIER_PRESENTATION,
         why="动画/环境态/流式文本：按窗口合并的纯呈现"),
    # ── 丙、方法名是通用信封时，由 subject 说 ──
    Rule(methods=(), subjects=_TERMINAL_SUBJECTS, tier=TIER_URGENT,
         why="信封方法的 subject 是取消/终止回执"),
    Rule(methods=(), subjects=_SAFE_POINT_SUBJECTS, tier=TIER_SAFE_POINT,
         why="信封方法的 subject 是工具结果/状态迁移"),
    Rule(methods=(), subjects=_LIGHT_SUBJECTS, tier=TIER_LIGHT,
         why="信封方法的 subject 是进度/计数读数"),
    Rule(methods=(), subjects=_PRESENTATION_SUBJECTS, tier=TIER_PRESENTATION,
         why="信封方法的 subject 是动画/环境态"),
)

#: 方法名与 subject 里的分隔符统一成 ``.``（``turn_cancelled`` / ``turn-cancelled``
#: / ``turn.cancelled`` 是同一件事）。只做分隔符归一，**不做前缀匹配**：
#: ``cancel`` 命中 ``turn.cancel``，但永远不命中 ``cancelled`` / ``cancellation``。
_SEPARATORS = str.maketrans({"-": ".", "_": ".", "/": ".", ":": ".", " ": ".", "\t": "."})


def _segments(value: Any) -> tuple[str, ...]:
    """字段值 → 小写段序列（空值 → 空元组，调用方按"这一维没说话"处理）。"""
    text = str(value or "").strip().lower()
    if not text:
        return ()
    return tuple(part for part in text.translate(_SEPARATORS).split(".") if part)


def _tokens(names: tuple[str, ...]) -> tuple[tuple[str, ...], ...]:
    return tuple(seg for seg in (_segments(name) for name in names) if seg)


def _matches(value: tuple[str, ...], tokens: tuple[tuple[str, ...], ...]) -> bool:
    """``value`` 里有没有**连续一段**恰好等于某个词（按段比，不按字符前缀）。"""
    if not value:
        return False
    for token in tokens:
        size = len(token)
        for start in range(len(value) - size + 1):
            if value[start:start + size] == token:
                return True
    return False


@dataclass(frozen=True)
class _Compiled:
    methods: tuple[tuple[str, ...], ...]
    subjects: tuple[tuple[str, ...], ...]
    tier: str
    why: str


_COMPILED_CACHE: tuple[tuple[_Compiled, ...], tuple[_Compiled, ...]] | None = None


def _compiled() -> tuple[tuple[_Compiled, ...], tuple[_Compiled, ...]]:
    """规则表编译成两轮：``(两维组合, 单维)``。

    分两轮不是优化，是**语义**：组合规则永远先判，所以「方法名 + subject 合起来
    才是判据」的那几处不会被单维规则先抢走，重排 :data:`RULES` 的行序也改不了
    这个优先关系。
    """
    global _COMPILED_CACHE
    if _COMPILED_CACHE is None:
        both: list[_Compiled] = []
        single: list[_Compiled] = []
        for rule in RULES:
            item = _Compiled(
                methods=_tokens(rule.methods),
                subjects=_tokens(rule.subjects),
                tier=rule.tier,
                why=rule.why,
            )
            (both if item.methods and item.subjects else single).append(item)
        _COMPILED_CACHE = (tuple(both), tuple(single))
    return _COMPILED_CACHE


# ---------------------------------------------------------------- 判定结果
@dataclass(frozen=True)
class Verdict:
    """一次判定：档位（判不出来就是 ``None``）+ 原因码 + 命中的那条规则。"""

    tier: str | None
    reason: str
    method: str
    subject: str
    why: str = ""

    @property
    def ok(self) -> bool:
        return self.tier is not None


def classify(method: Any, subject: Any = "") -> Verdict:
    """按 ``method`` / ``subject`` 判档；判不出来返回 ``tier=None``。

    **不抛异常**：任何输入（None / 数字 / 超长怪串）都收成一个 Verdict。
    """
    method_text = str(method or "").strip()
    subject_text = str(subject or "").strip()
    method_segs = _segments(method_text)
    subject_segs = _segments(subject_text)
    both, single = _compiled()
    for rule in both:
        if _matches(method_segs, rule.methods) and _matches(subject_segs, rule.subjects):
            return Verdict(rule.tier, "", method_text, subject_text, rule.why)
    for rule in single:
        if rule.methods and not _matches(method_segs, rule.methods):
            continue
        if rule.subjects and not _matches(subject_segs, rule.subjects):
            continue
        if not rule.methods and not rule.subjects:  # pragma: no cover - 表里不许有空规则
            continue
        return Verdict(rule.tier, "", method_text, subject_text, rule.why)
    reason = REASON_UNKNOWN_EVENT if (method_segs or subject_segs) else REASON_MISSING_FIELDS
    return Verdict(None, reason, method_text, subject_text)


def event_identity(event: Any) -> tuple[str, str]:
    """从事件里**只**摘 ``(method, subject)``。

    - 映射：``method``（缺省回落到 ``event``——``agent-event/v1`` 的方法名那一列
      叫 ``event``）、``subject``（缺省去 ``params`` 里找，JSON-RPC 信封的正文
      在那儿）；
    - 对象：同名属性；
    - 事件里自报的 ``priority`` / ``tier`` / ``urgency`` **一个都不读**（见
      :func:`classify` 的模块文档）。
    """
    if isinstance(event, Mapping):
        method = event.get("method") or event.get("event") or ""
        subject = event.get("subject") or ""
        if not subject:
            params = event.get("params")
            if isinstance(params, Mapping):
                subject = params.get("subject") or ""
    else:
        method = getattr(event, "method", None) or getattr(event, "event", None) or ""
        subject = getattr(event, "subject", None) or ""
    return str(method or "").strip(), str(subject or "").strip()


def classify_event(event: Any) -> Verdict:
    """事件 → 判定。判据只来自 :func:`event_identity` 摘出的两个字段。"""
    method, subject = event_identity(event)
    return classify(method, subject)


# ---------------------------------------------------------------- 谁可以顶掉谁
def may_preempt(incoming: str, pending: str) -> bool:
    """``incoming`` 档能不能顶掉 ``pending`` 档（**只在 subject 相同时有意义**）。

    返回 True 分两种落法，别混（模块文档「谁可以顶掉谁」）：

    - ``pending`` 可丢（③/④）⇒ 待发条目被**逐出**；
    - ``pending`` 不可丢（①②）⇒ 只让 ``incoming`` **排到前面**，对方仍在队列里
      等它那一档的投递时机——②的保序与不可丢没有被这张表撤销。

    同档返回 False：同档不是"顶掉"，③④ 走合并，①② 各自排队。未知档位抛
    ``KeyError``（那是程序设计错误，不静默）。
    """
    if incoming not in TIER_RULES or pending not in TIER_RULES:
        raise KeyError(f"event-priority: 未知档位 {incoming!r} / {pending!r}")
    if incoming == pending:
        return False
    return pending in TIER_RULES[incoming].preempts


def mergeable(tier: str) -> bool:
    return TIER_RULES[tier].mergeable


def droppable(tier: str) -> bool:
    return TIER_RULES[tier].droppable


def keeps_order(tier: str) -> bool:
    return TIER_RULES[tier].keeps_order


# ---------------------------------------------------------------- 队列
@dataclass
class PendingEvent:
    """队列里的一条：同 subject 的 ③④ 会合并进同一条（``count`` 就是合并了几条）。"""

    tier: str
    method: str
    subject: str
    key: str
    payload: Any
    at: float
    count: int = 1

    def as_dict(self) -> dict[str, Any]:
        return {
            "tier": self.tier,
            "method": self.method,
            "subject": self.subject,
            "key": self.key,
            "at": self.at,
            "count": self.count,
        }


@dataclass(frozen=True)
class SubmitResult:
    """一次入队的结果（调用方读它，不用回头查队列）。"""

    accepted: bool
    tier: str | None
    outcome: str
    reason: str = ""
    key: str = ""
    #: 这次入队把同 subject 的哪一档待发条目逐出了（"" = 没逐出）。
    evicted_tier: str = ""


class EventPriorityQueue:
    """四档仲裁队列（线程安全、有界、可解释）。

    四条 lane 互不覆盖：①②FIFO 列表（不可丢），③④ 按 subject 分槽的字典（可合并、
    可丢）。:meth:`drain` 的出队顺序固定是 ①②③④——这就是"①排到前面"的落法。
    """

    def __init__(self, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._lock = threading.Lock()
        self._clock = clock
        self._lanes: dict[str, list[PendingEvent]] = {TIER_URGENT: [], TIER_SAFE_POINT: []}
        self._slots: dict[str, dict[str, PendingEvent]] = {TIER_LIGHT: {}, TIER_PRESENTATION: {}}
        self._submitted = 0
        self._accepted = 0
        self._refused = 0
        self._merged = 0
        self._dropped_by_tier = {tier: 0 for tier in TIERS}
        self._delivered_by_tier = {tier: 0 for tier in TIERS}
        self._reasons = {code: 0 for code in SUBMIT_REASONS}

    # ------------------------------------------------------------ 入队
    def submit(self, event: Any, *, now: float | None = None) -> SubmitResult:
        """判定并入队；判不出来就**明确拒收**，绝不默认成最高档。"""
        verdict = classify_event(event)
        stamp = self._clock() if now is None else now
        with self._lock:
            self._submitted += 1
            if verdict.tier is None:
                return self._refuse(verdict.reason)
            return self._enqueue(verdict, event, stamp)

    def submit_fields(self, method: str, subject: str = "", *, payload: Any = None,
                      now: float | None = None) -> SubmitResult:
        """同上，但直接给两个字段（等价于 ``submit({"method":..., "subject":...})``）。"""
        stamp = self._clock() if now is None else now
        verdict = classify(method, subject)
        with self._lock:
            self._submitted += 1
            if verdict.tier is None:
                return self._refuse(verdict.reason)
            return self._enqueue(verdict, payload, stamp)

    def _refuse(self, reason: str) -> SubmitResult:
        self._refused += 1
        self._reasons[reason if reason in SUBMIT_REASONS else REASON_UNKNOWN_EVENT] += 1
        return SubmitResult(False, None, OUTCOME_REFUSED, reason)

    def _enqueue(self, verdict: Verdict, payload: Any, now: float) -> SubmitResult:
        tier = verdict.tier or ""
        key = verdict.subject or verdict.method
        evicted = self._evict_droppable(key, tier)
        if tier in (TIER_URGENT, TIER_SAFE_POINT):
            lane = self._lanes[tier]
            limit = MAX_URGENT_LANE if tier == TIER_URGENT else MAX_ORDERED_LANE
            if len(lane) >= limit:
                # 只可能在"没人 drain"时发生：拒收被看见 > 静默吃内存（见常量注释）。
                log.warning("event-priority: %s 队列已满（%d），拒收 method=%s subject=%s",
                            tier, len(lane), verdict.method, verdict.subject)
                return self._refuse(REASON_LANE_FULL)
            lane.append(PendingEvent(tier, verdict.method, verdict.subject, key, payload, now))
            self._accepted += 1
            return SubmitResult(True, tier, OUTCOME_QUEUED, "", key, evicted)

        # ③④：同 subject 的读数/呈现按窗口合并，窗口外的旧值就是"最旧那条"，丢掉。
        slots = self._slots[tier]
        window = TIER_RULES[tier].window_s
        entry = PendingEvent(tier, verdict.method, verdict.subject, key, payload, now)
        old = slots.get(key)
        if old is not None:
            elapsed = now - old.at
            if 0.0 <= elapsed <= window:
                old.method = verdict.method
                old.payload = payload
                old.count += 1
                self._accepted += 1
                self._merged += 1
                return SubmitResult(True, tier, OUTCOME_MERGED, "", key, evicted)
            del slots[key]
            self._dropped_by_tier[tier] += 1
        limit = MAX_LIGHT_KEYS if tier == TIER_LIGHT else MAX_PRESENTATION_KEYS
        if key not in slots and len(slots) >= limit:
            oldest = next(iter(slots))  # 字典插入序 = 最早入队的那条
            del slots[oldest]
            self._dropped_by_tier[tier] += 1
        slots[key] = entry
        self._accepted += 1
        return SubmitResult(True, tier, OUTCOME_QUEUED, "", key, evicted)

    def _evict_droppable(self, key: str, tier: str) -> str:
        """新事件顶掉**同 subject**的可丢弃待发条目；返回被逐出的档（"" = 没逐出）。

        只逐出 ``droppable`` 的档（③④）：①② 不因跳队而消失，那两条承诺不撤。
        """
        if not key:
            return ""
        for other in (TIER_LIGHT, TIER_PRESENTATION):
            if not TIER_RULES[other].droppable or not may_preempt(tier, other):
                continue
            slots = self._slots[other]
            if key in slots:
                del slots[key]
                self._dropped_by_tier[other] += 1
                return other
        return ""

    # ------------------------------------------------------------ 出队
    def drain(self, *, now: float | None = None, at_safe_point: bool = False) -> list[PendingEvent]:
        """按档序交出待发事件：①永远先出，②只在安全点出，③④窗口到点（或安全点）出。

        出队顺序是 ①②③④，每档内部按入队次序（③④ 是一条一个 subject 槽）。
        """
        stamp = self._clock() if now is None else now
        out: list[PendingEvent] = []
        with self._lock:
            for tier in (TIER_URGENT, TIER_SAFE_POINT):
                lane = self._lanes[tier]
                if tier == TIER_SAFE_POINT and not at_safe_point:
                    continue
                out.extend(lane)
                lane.clear()
            for tier in (TIER_LIGHT, TIER_PRESENTATION):
                slots = self._slots[tier]
                window = TIER_RULES[tier].window_s
                for key in list(slots):
                    entry = slots[key]
                    # 时钟回拨（elapsed < 0）按"窗口已过"处理：不许把一条读数锁死。
                    if at_safe_point or (stamp - entry.at) >= window:
                        out.append(entry)
                        del slots[key]
            for entry in out:
                self._delivered_by_tier[entry.tier] += 1
        return out

    # ------------------------------------------------------------ 读数
    def pending(self) -> dict[str, int]:
        """各档待发条数（③④ 数的是 subject 槽数，不是合并前的条数）。"""
        with self._lock:
            return {
                TIER_URGENT: len(self._lanes[TIER_URGENT]),
                TIER_SAFE_POINT: len(self._lanes[TIER_SAFE_POINT]),
                TIER_LIGHT: len(self._slots[TIER_LIGHT]),
                TIER_PRESENTATION: len(self._slots[TIER_PRESENTATION]),
            }

    def stats(self) -> dict[str, Any]:
        """计数快照（键集合固定，跑一整天也不会因为 subject 种类而涨键）。"""
        with self._lock:
            return {
                "submitted": self._submitted,
                "accepted": self._accepted,
                "refused": self._refused,
                "merged": self._merged,
                "dropped": sum(self._dropped_by_tier.values()),
                "dropped_by_tier": dict(self._dropped_by_tier),
                "delivered_by_tier": dict(self._delivered_by_tier),
                "pending": {
                    TIER_URGENT: len(self._lanes[TIER_URGENT]),
                    TIER_SAFE_POINT: len(self._lanes[TIER_SAFE_POINT]),
                    TIER_LIGHT: len(self._slots[TIER_LIGHT]),
                    TIER_PRESENTATION: len(self._slots[TIER_PRESENTATION]),
                },
                "reasons": dict(self._reasons),
            }

    def reset(self) -> None:
        """清空四档与计数（拆装事件源后可重新开始）。"""
        with self._lock:
            self._lanes = {TIER_URGENT: [], TIER_SAFE_POINT: []}
            self._slots = {TIER_LIGHT: {}, TIER_PRESENTATION: {}}
            self._submitted = 0
            self._accepted = 0
            self._refused = 0
            self._merged = 0
            self._dropped_by_tier = {tier: 0 for tier in TIERS}
            self._delivered_by_tier = {tier: 0 for tier in TIERS}
            self._reasons = {code: 0 for code in SUBMIT_REASONS}
