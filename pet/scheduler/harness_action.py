# -*- coding: utf-8 -*-
"""后台目标的推进，接到调度器的**唯一时钟**上（D7 触发面）。

## 为什么这里只有"窗口键 + 投递适配器"

整个产品数时间的只有一处：`SchedulerService` 的那一个 QTimer（`_on_tick`）。本批的硬约束
是**不许新起 Rust 轮询器**，所以 harness 侧没有第二条时间线——它只在到点时被**投递**一次。
一次投递带一个稳定 `windowKey`（由该 occurrence 的**计划时刻**算出，不是"现在几点"），
Rust 侧 `Harness::submit_goal_window` 用它做幂等：同一 window 只受理一次，重启不补跑。

## 为什么键里没有冒号

窗口键会进 `submissionId`（`submission:goal-window-<id>-<key>`），而命名空间 id 只允许
一个冒号。所以格式钉成 `%Y-%m-%dT%H-%M`：人看得懂、跨重启稳定、能当 id 用。
`tests/test_scheduler_goal_action.py` 钉着这条。

## 错过多个窗口时只投一次

照 `dim` 的 `latest_window` 语义：连开三个小时机再回来，不是补跑三次，而是只投**最近
一个**窗口。补跑爆发正是长任务最容易出事的形态（同一份工作被买三次）。

## 注册的那一半（W19 已落地）

四处分支都认第四种动作类 `goal`：`policy`（A3 行 / L1 / `catchup=none`）、
`model._validate_action`（只许 `{class, goal_id}`，id 形状按 `submissionId` 的字符集在
创建期收）、`engine._due_decision_hint`（`DECISION_DISPATCH_GOAL`）、
`service._dispatch_occurrence`（`_ensure_goal()` → 本模块的 `HarnessGoalAction`）。
审计的 `DISPATCH_KINDS` 同步加了 `goal`。判据 `tests/test_scheduler_goal_class.py`。

## 投递口与创建面（2026-11-17 W39 收尾）

**生产投递口已接上**：`pet-rpc` 有 `goal.submitWindow`（`crates/pet-rpc/src/envelope.rs:208`
的方法表、`crates/pet-rpc/src/server.rs:1985` 的分派、
`crates/pet-harness/src/goals/rpc.rs:115` 的 `GoalPort::submit_window`），产品侧
`pet/scheduler/goal_submit.py::make_goal_submit` 产出的 submit 真发这个方法，由 `pet/scheduler/runtime.py:508` 的
`make_goal_submit(app)` 注入到 `SchedulerService`——走的是助手那条既有 Harness 连接，没有
第二条 RPC 通道。

**创建面也有了**：目标卡上的「按计划自动推进」开关（`pet/assistant/goal_schedule.py` +
`goal_page.py`）会建一条 `class: goal` 定时项——默认关，开了才建，关掉就撤，文案（"错过
的时间窗不补跑"）也在那个模块里。它走 `SchedulerService.create_task`，所以校验、凭据闸、
确定性确认卡、审计、`rearm()` 全都还是同一份实现，没有第二套定时机制。

顺带修掉一个挡在这条路前面的缺陷：`model._validate_action` 早先把 goal_id 整串按
`submissionId` 的字符集卡死（不许冒号），而生产目标 id 是 `goal:<16 hex>`
（`crates/pet-harness/src/goals/rpc.rs:325`）——于是**每一个真实目标 id 都建不出来**。
现在允许一个命名空间前缀，尾段仍按原判据卡（Rust 拼 submissionId 用的是
`crate::suffix()`，`crates/pet-harness/src/lib.rs:1311`）。
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

from . import engine

__all__ = [
    "WINDOW_KEY_FORMAT",
    "HarnessGoalAction",
    "latest_window",
    "window_key",
]

log = logging.getLogger(__name__)

#: 窗口键的格式。**没有冒号**：它会成为 `submissionId` 的一段。
WINDOW_KEY_FORMAT = "%Y-%m-%dT%H-%M"

#: 一次投递最多等多久（秒）。投递是阻塞调用（经 RPC 进 harness），不许把 tick 卡住。
SUBMIT_WAIT_S = 30.0


def _as_utc(moment) -> datetime:
    """把计划时刻归一成 UTC；认不出来就按 UTC 处理（调度器内部一律 UTC）。"""
    if isinstance(moment, datetime):
        parsed = moment
    else:
        text = str(moment or "").strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            parsed = datetime(1970, 1, 1, tzinfo=timezone.utc)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def window_key(planned_utc) -> str:
    """该 occurrence 的稳定窗口键。

    取**计划时刻**而不是"投递时刻"：重放、迟到、重启都不会改这个值，否则同一份计划会被
    算成两个窗口，幂等就没了意义。
    """
    return _as_utc(planned_utc).strftime(WINDOW_KEY_FORMAT)


def _key_moment(key: str) -> datetime | None:
    try:
        return datetime.strptime(key, WINDOW_KEY_FORMAT).replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def latest_window(planned_moments, *, now=None) -> str:
    """错过一批窗口时，只返回**最近一个**（`latest_window` 语义）。

    `now` 用来挡住"未来窗口"（时钟回拨或提前算出的计划）：未来的不算错过，不该被投递。
    """
    moment_now = _as_utc(now) if now is not None else None
    newest: datetime | None = None
    for planned in planned_moments:
        moment = _as_utc(planned)
        if moment_now is not None and moment > moment_now:
            continue
        if newest is None or moment > newest:
            newest = moment
    if newest is None:
        return ""
    return newest.strftime(WINDOW_KEY_FORMAT)


class HarnessGoalAction:
    """把一次到点变成一次 `submit_goal_window` 投递。

    形状照 `actions.ToolAction`：`dispatch(task, decision, *, on_done)` 立刻返回，真正
    的阻塞调用在短命 worker 线程里跑，结局经 `on_done(ActionReport)` 回到调度器线程。
    调度器自己不 join、不等待，所以这里不许在调用线程里发 RPC。

    `submit(goal_id, window, *, timeout_s) -> (ok, code, detail)` 由装配层注入——本模块
    不知道 RPC 长什么样，也不新起一条连接。
    """

    def __init__(self, submit, *, spawn=None, wait_s: float = SUBMIT_WAIT_S) -> None:
        self._submit = submit
        self._spawn = spawn or _default_spawn
        self._wait_s = float(wait_s)

    def dispatch(self, task, decision, *, on_done) -> None:
        goal_id = str(task.get("goal_id") or (task.get("action") or {}).get("goal_id") or "")
        window = window_key(getattr(decision, "planned_utc", "") or "")

        def _run() -> None:
            if not goal_id:
                on_done(
                    _report(
                        engine.END_FAILED,
                        "goal_unavailable",
                        detail="no_goal_id",
                    )
                )
                return
            try:
                ok, code, detail = self._submit(goal_id, window, timeout_s=self._wait_s)
            except Exception as exc:  # noqa: BLE001 - 投递边界，不许炸 tick
                log.warning("后台目标投递失败：%s（%s）", goal_id, type(exc).__name__)
                on_done(
                    _report(
                        engine.END_FAILED,
                        "goal_submit_error",
                        detail=f"{type(exc).__name__}",
                    )
                )
                return
            if ok:
                on_done(_report(engine.END_DELIVERED, "ok", detail=str(detail or window)))
            else:
                on_done(
                    _report(
                        engine.END_FAILED,
                        "goal_submit_failed",
                        detail=str(code or "unknown"),
                    )
                )

        self._spawn("scheduler-goal", _run)


def _report(status: str, code: str, *, detail: str = ""):
    """动作结局。延迟导入：本模块要能单独 import（键规则是纯函数，测试不该拉起 Qt）。"""
    from .actions import ActionReport

    return ActionReport(status, code, view={"status": code}, detail=detail)


def _default_spawn(name: str, target) -> None:
    import threading

    thread = threading.Thread(target=target, name=name, daemon=True)
    thread.start()


def windows_since(last_delivered: str, *, now, period_s: float) -> list[str]:
    """从上次投递到现在之间错过的窗口（含边界，不含未来）。

    只给诊断与测试用：真正投递时走 [`latest_window`]，一条就够。
    """
    moment_now = _as_utc(now)
    start = _key_moment(last_delivered) if last_delivered else None
    if start is None:
        return []
    step = timedelta(seconds=float(period_s))
    missed: list[str] = []
    cursor = start + step
    while cursor <= moment_now:
        missed.append(cursor.strftime(WINDOW_KEY_FORMAT))
        cursor = cursor + step
    return missed
