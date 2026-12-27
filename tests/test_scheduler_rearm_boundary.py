# -*- coding: utf-8 -*-
"""`rearm()` 的唤醒时刻不早于计划时刻：亚毫秒缝不许把一次到点永久判死。

来历（2026-12-13，`FIX-SCHEDULER-GC-TEST-20261213.md` §6 的顺带发现）：`rearm()` 用
`int((candidate - now).total_seconds() * 1000)` 截断毫秒，定时器因此可能比计划时刻早
0~1ms 响；`engine.replan` 只认 `planned <= now`，那一拍不派发；紧接的 `rearm()` 用**新的**
`now` 重排，此时该 `at` 点已经过去，`next_planned_after` 不再返回它 → `timer.stop()`，
这次到点连一条终态都没有就被永久丢掉。

本文件钉两条口径（都与 `engine.replan` 同一判据）：

1. 唤醒时刻**不早于**候选时刻（延迟向上取整到毫秒，不是"把任务整体推后一秒"）；
2. 若某个到期点已越过却还没被处置，`rearm()` 必须在 `MIN_ARM_MS` 量级内再排一拍
   （用 `timeline.due_points` 这条引擎自己的判据确认"还没处置"，不是另写一份比较）。

时序全部事件驱动 / 注入时钟：`_TickClock` 复现"复算读到的 `now` 还在计划时刻之前、
重排读到的 `now` 已经越过"这条缝；事件循环只用来等"磁盘上出现终态"，宽预算，
不靠 sleep 猜毫秒窗口。
"""

from __future__ import annotations

import math
import os
import time
from datetime import datetime, timedelta, timezone

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtWidgets import QApplication
from PySide6.QtTest import QTest

from pet.scheduler import audit, model, timeline
from tests.scheduler_harness import Harness, MutableClock, notify_action

UTC = timezone.utc
BASE = datetime(2026, 10, 23, 12, 0, 0, tzinfo=UTC)

#: 事件循环等"终态落盘"的宽预算（CI 慢 runner 是本地数倍慢；判据是磁盘上的终态，
#: 不是"等了多久"）。
_SETTLE_BUDGET_S = 8.0


class _TickClock:
    """注入时钟：第一次读给 `replan` 用的 `first`，之后一律给 `then`。

    这正是缺陷的现场——`_on_tick()` 里 `replan_now()` 读一次钟、`rearm()` 再读一次钟，
    两次之间隔着一次完整复算的时长。把两次读数压成"计划时刻之前 0.4ms / 之后 0.2ms"，
    就把那条亚毫秒缝确定性地复现出来，不需要赌真实耗时。
    """

    def __init__(self, first: datetime, then: datetime) -> None:
        self.first = first
        self.then = then
        self.reads = 0

    def __call__(self) -> datetime:
        moment = self.first if self.reads == 0 else self.then
        self.reads += 1
        return moment


@pytest.fixture(autouse=True)
def _harness_cleanup():
    """每个用例收尾都停表 + join worker（同 `tests/scheduler_harness.py` 的理由）。"""
    yield
    from tests.scheduler_harness import stop_all

    stop_all()


@pytest.fixture(scope="module")
def qt_app():
    app = QApplication.instance() or QApplication([])
    yield app


def _terminals(harness: Harness, task_id: str) -> list[dict]:
    """这次到点的终态（`occurrence_end` 是终态的唯一落点）。"""
    return [
        row for row in harness.store.read_audit_tail(80)
        if row.get("event") == audit.EVENT_OCCURRENCE_END
        and row.get("task_id") == task_id
    ]


def _dispatched(harness: Harness, task_id: str) -> int:
    return len([
        row for row in harness.store.read_audit_tail(80)
        if row.get("event") == audit.EVENT_OCCURRENCE_DISPATCHED
        and row.get("task_id") == task_id
    ])


# ---------------------------------------------------------------- 1. 早响的一拍

def test_early_wake_rearms_and_still_delivers_the_same_occurrence(qt_app, tmp_path):
    """复算时还没到点、重排时已经越过：必须在短后有界时间内再唤醒并真的派发。

    这条用例在修之前红在 `service.timer.isActive()`：`rearm()` 无候选 → `timer.stop()`，
    这次 `at` 到点再也没有人叫醒（没有任何终态）。
    """
    harness = Harness(tmp_path, clock=MutableClock(BASE))
    service = harness.service
    planned = BASE + timedelta(seconds=60)
    task = harness.add_task(
        kind="at",
        schedule={"at_utc": timeline.format_iso_utc(planned)},
        action=notify_action("边界回归"),
        now=BASE,
    )
    service.start()
    assert service.timer.isActive(), "任务已存在却没排到下一次到点"

    # 这一拍：复算读到 planned-0.4ms（还不到点），重排读到 planned+0.2ms（已经越过）。
    service._clock = _TickClock(  # noqa: SLF001 - `clock` 是构造函数注入面（同 GC 用例）
        planned - timedelta(microseconds=400),
        planned + timedelta(microseconds=200),
    )
    service._on_tick()

    assert _terminals(harness, task["task_id"]) == [], "第一拍不该有终态：它还没到点"
    assert _dispatched(harness, task["task_id"]) == 0, "第一拍不该派发：它还没到点"

    assert service.timer.isActive(), (
        "早响的那一拍之后 timer 被停掉：这次到点再也等不到唤醒（永久丢失）"
    )
    delay = service.armed_delay_ms()
    assert model.MIN_ARM_MS <= delay <= model.MIN_ARM_MS, (
        f"早响之后必须在最短一拍内再醒（{model.MIN_ARM_MS}ms），实测 {delay}ms"
    )

    # 再醒的那一拍走同一条产品路径（定时器超时 → `_on_tick`），判据是磁盘上的终态。
    deadline = time.monotonic() + _SETTLE_BUDGET_S
    while not _terminals(harness, task["task_id"]) and time.monotonic() < deadline:
        QTest.qWait(20)

    terminals = _terminals(harness, task["task_id"])
    assert len(terminals) == 1, f"这次到点没有恰好收尾一次：{terminals}"
    assert terminals[0].get("status") == "delivered", terminals[0]
    assert len(harness.delivery.bubbles) == 1, f"提醒没有真的呈现：{harness.delivery.bubbles}"
    assert service.task_by_id(task["task_id"])["state"] == model.STATE_FINISHED


# ---------------------------------------------------------------- 2. 唤醒不早于计划

def test_future_point_is_never_armed_before_the_planned_instant(qt_app, tmp_path):
    """未来到点的延迟是**向上取整**：亚毫秒的余量只能让唤醒变晚，不能变早。

    修之前 `int(...*1000)` 会把 1000.4ms 的余量排成 1000ms——定时器比计划时刻早 0.4ms 响，
    正是上面那条缝的入口。
    """
    harness = Harness(tmp_path, clock=MutableClock(BASE))
    service = harness.service
    planned = BASE + timedelta(minutes=5)
    harness.add_task(
        kind="at",
        schedule={"at_utc": timeline.format_iso_utc(planned)},
        action=notify_action(),
        now=BASE,
    )

    for remaining_us, label in ((1_000_400, "1s+0.4ms"), (2_500_700, "2.5s+0.7ms"),
                                (60_000_000, "恰好 60s")):
        service._clock = MutableClock(planned - timedelta(microseconds=remaining_us))  # noqa: SLF001
        service.rearm()
        delay = service.armed_delay_ms()
        remaining_ms = remaining_us / 1000.0
        assert delay >= math.ceil(remaining_ms), (
            f"{label}：唤醒比计划时刻早了（armed={delay}ms，余量={remaining_ms}ms）"
        )
        assert delay - remaining_ms < 1.0, (
            f"{label}：多睡了（armed={delay}ms，余量={remaining_ms}ms）——这不是取整"
        )

    # 远期候选仍按上限分段睡（取整不改这条既有语义）：剩下的每一段都不早于当时算出的余量。
    service._clock = MutableClock(planned - timedelta(minutes=5))  # noqa: SLF001
    service.rearm()
    assert service.armed_delay_ms() == model.MAX_REARM_MS


# ---------------------------------------------------------------- 3. 语义不变

def test_handled_occurrence_does_not_keep_an_immediate_wake(qt_app, tmp_path):
    """已盖戳的到期点不许再被"回扫"命中：重排仍按周期排到下一个点，不是 100ms 忙等。"""
    harness = Harness(tmp_path, clock=MutableClock(BASE))
    service = harness.service
    task = harness.add_task(
        kind="every",
        schedule={"period_s": 300},
        action=notify_action("周期"),
        now=BASE,
    )
    planned = timeline.parse_iso_utc(task["schedule"]["anchor_utc"]) + timedelta(seconds=300)
    harness.clock.moment = planned + timedelta(seconds=5)
    service.replan_now()
    service.rearm()

    assert _dispatched(harness, task["task_id"]) == 1
    assert service.armed_delay_ms() > model.MIN_ARM_MS, "下一拍应是下一个周期，不是最短一拍"
    # 293s 之外，按上限分段睡（不是排到 293s 整，也不是 100ms 忙等）。
    assert service.armed_delay_ms() == model.MAX_REARM_MS

    # 同一个 now 再走一拍：盖戳挡住了它，既不重发，也不产生新的立即唤醒。
    service._on_tick()
    assert _dispatched(harness, task["task_id"]) == 1, "已处置的 occurrence 不许再派发"
    assert service.armed_delay_ms() > model.MIN_ARM_MS
