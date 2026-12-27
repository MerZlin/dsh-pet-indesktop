# -*- coding: utf-8 -*-
"""播放节拍（QTimer interval）落地的**唯一**实现。

WebMClip 与 FrameSeqClip 此前各有一份**逐字相同**的三方法（``_apply_interval`` /
``_flush_pending_interval`` / ``_set_interval_now``）：两份实现只要有一边改动就
出现"两个播放器节拍语义不同"的静默分叉，而这条路径是性能敏感的（帧管线节拍）。

硬约束（为什么运行中不许重设 interval）：对运行中的 QTimer 重设间隔会**重开**
倒计时，当拍已走掉的时间被抹掉，下一帧最多被推迟一个整间隔。飞行期
``set_flight_anim_speed`` 每 ~4 个 tick（≈64ms）就写一次速率，每次写入都跨过
一个间隔档，于是帧交付被反复推迟（实机"上下飞帧数上不去"；I1 真 QTimer 探针：
每 64ms 写一次同值 → 2s 只交付 31 帧 vs 不写 47 帧）。所以：

- 目标间隔与当前一致 → 什么都不做（连 QTimer 都不碰）；
- 真变了且帧表在跑 → 记成 ``pending``，由下一次 timeout 落地（那一刻倒计时本来
  就要重开，零额外代价）；
- 帧表未运行 → 立即落地（``_switch()`` 在 ``movie.start()`` 之前设速率的老语义）。

分工：**决策是纯逻辑**（``plan_*``，无 Qt，可真值表单测），**落地是混入**
（``IntervalPacing``，只碰 ``self._timer`` 与 ``self._interval_state``）。播放器
各自只负责自己的节拍来源（``WebMClip._timer_interval()`` /
``FrameSeqClip._interval_ms()``）。

本模块零 Qt 依赖（``tests/test_architecture.py::test_pure_logic_modules_do_not_import_qt``
守这一条）：混入只按鸭子类型使用 ``_timer``，不 import 任何 Qt 类型。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass
class IntervalState:
    """待落地的节拍间隔（``None`` = 没有排队的值）。"""

    pending: int | None = None


def plan_apply(
    state: IntervalState,
    interval: int,
    *,
    current: int,
    running: bool,
) -> int | None:
    """变速请求的落地计划：返回**应当立即** setInterval 的值（``None`` = 不动）。

    - 目标 == 当前：撤掉排队值，什么都不做；
    - 帧表在跑：排队，由下一次 timeout 落地；
    - 帧表未运行：立即落地并清排队值。
    """
    target = max(1, int(interval))
    if target == current:
        state.pending = None
        return None
    if running:
        state.pending = target
        return None
    state.pending = None
    return target


def plan_flush(state: IntervalState, *, current: int) -> int | None:
    """timeout 入口的落地计划：返回要 setInterval 的值（``None`` = 无需动表）。

    排队的值与当前间隔相同（期间被别的路径改过）时同样不碰 QTimer。
    """
    pending = state.pending
    if pending is None:
        return None
    state.pending = None
    return None if pending == current else pending


def plan_set_now(state: IntervalState, interval: int) -> int:
    """立即落地的计划：清排队值并返回规范化后的间隔（≥ 1ms）。"""
    state.pending = None
    return max(1, int(interval))


class IntervalPacing:
    """QTimer 节拍落地混入：``self._timer`` / ``self._interval_state`` 由播放器提供。

    MRO 形如 ``(播放器, IntervalPacing, QObject)``：本类**不定义** ``__init__``
    （播放器的 ``super().__init__(parent)`` 必须直达 QObject），状态由播放器在
    自己的 ``__init__`` 里给一个 ``IntervalState()``。
    """

    _timer: Any
    _interval_state: IntervalState

    def _apply_interval(self, interval: int) -> None:
        """落地消费节拍间隔（运行中绝不重设 QTimer，见模块说明）。"""
        immediate = plan_apply(
            self._interval_state, interval,
            current=self._timer.interval(), running=self._timer.isActive())
        if immediate is not None:
            self._timer.setInterval(immediate)

    def _flush_pending_interval(self) -> None:
        """把排队的间隔落地（帧表 timeout 入口调用：倒计时刚重开，零代价）。"""
        immediate = plan_flush(self._interval_state, current=self._timer.interval())
        if immediate is not None:
            self._timer.setInterval(immediate)

    def _set_interval_now(self, interval: int) -> None:
        """立即落地间隔（帧表未运行 / 即将 start 的路径：没有倒计时要保）。"""
        self._timer.setInterval(plan_set_now(self._interval_state, interval))
