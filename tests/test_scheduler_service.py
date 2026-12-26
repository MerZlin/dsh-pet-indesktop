# -*- coding: utf-8 -*-
"""v3 调度服务用例：S1 重启幂等 / S3 单定时器与零唤醒 / S6 撤回 / S8 盖戳失败零执行 /
S9 唯一终态 / S10 崩溃恢复 / S14 资源预算 / S16 失败显式回报。

时序全部事件同步或注入时钟（§4.1）：没有 `sleep` 猜时序，`QTest.qWait` 只用于"数唤醒"
这种必须让事件循环真的跑起来的地方，且用宽预算。
"""

from __future__ import annotations

import json
import os
import threading
import time
from datetime import datetime, timedelta, timezone

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QTimer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from pet.scheduler import audit, engine, model, service as service_module, store, timeline
from tests.scheduler_harness import (
    FakeConfirmer,
    FakeDelivery,
    Harness,
    MutableClock,
    StubCoordinator,
    exec_action,
    notify_action,
    tool_action,
)

UTC = timezone.utc
BASE = datetime(2026, 10, 23, 12, 0, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _harness_cleanup():
    """每个用例收尾都停表 + join worker：不留跨用例的定时器/线程（实机踩过 access violation）。"""
    yield
    from tests.scheduler_harness import stop_all

    stop_all()


@pytest.fixture(scope="module")
def qt_app():
    app = QApplication.instance() or QApplication([])
    yield app


def _drain(service, clock, now=None, *, catchup=False):
    """跑一次复算（注入 now），并把同步执行的动作结局收干。"""
    if now is not None:
        clock.moment = now
    service.replan_now(catchup=catchup)
    return service


def _audit_events(service) -> list[dict]:
    path = service.store_paths()["audit"]
    if not os.path.exists(path):
        return []
    out = []
    with open(path, "r", encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if line:
                out.append(json.loads(line))
    return out


def _count(service, event: str, **match) -> int:
    total = 0
    for record in _audit_events(service):
        if record.get("event") != event:
            continue
        if all(record.get(key) == value for key, value in match.items()):
            total += 1
    return total


# ---------------------------------------------------------------- S3 单定时器

def test_s3_no_timer_when_no_tasks_and_one_timer_when_task_exists(qt_app, tmp_path):
    harness = Harness(tmp_path)
    service = harness.service
    service.start()
    assert service.timer.isActive() is False
    assert len(service.findChildren(QTimer)) == 1, "只允许一个 QTimer（D5）"

    before = service.tick_count()
    QTest.qWait(1200)
    assert service.tick_count() == before, "没有任务时不许有任何唤醒（S14 硬断言）"

    task = harness.add_task(
        kind="every",
        schedule={"period_s": 300},
        action=notify_action(),
    )
    service.rearm()
    assert service.timer.isActive() is True
    assert harness.clock() + timedelta(seconds=60) > harness.clock()

    service.cancel_task(task["task_id"])
    assert service.timer.isActive() is False


def test_s3_rearm_delay_is_clamped_to_a_minute(qt_app, tmp_path):
    harness = Harness(tmp_path)
    harness.add_task(kind="every", schedule={"period_s": 7 * 86400}, action=notify_action())
    harness.service.rearm()
    assert harness.service.armed_delay_ms() <= model.MAX_REARM_MS
    assert harness.service.armed_delay_ms() >= model.MIN_ARM_MS


# ---------------------------------------------------------------- S1 重启幂等

def test_s1_restart_does_not_repeat_dispatched_occurrence(qt_app, tmp_path):
    harness = Harness(tmp_path)
    task = harness.add_task(kind="every", schedule={"period_s": 300}, action=notify_action())
    planned = timeline.parse_iso_utc(task["schedule"]["anchor_utc"]) + timedelta(seconds=300)
    harness.clock.moment = planned + timedelta(seconds=5)
    harness.service.replan_now()
    assert len(harness.delivery.bubbles) == 1
    assert _count(harness.service, "occurrence_end") == 1

    # 「重启」：同一目录、全新服务与替身
    reborn = Harness(tmp_path, clock=MutableClock(planned + timedelta(seconds=10)))
    reborn.service.start()
    assert reborn.delivery.total() == 0, "已盖戳的 occurrence 不许在重启后重发"
    assert _count(reborn.service, "occurrence_dispatched") == 1

    # 手工删掉那条 key → 重发一次（证伪条件：盖戳改成"内存里记住"时这条会红）
    state_file = reborn.service.store_paths()["state"]
    payload = json.loads(state_file.read_text(encoding="utf-8"))
    payload["tasks"][task["task_id"]]["fired"] = []
    payload["tasks"][task["task_id"]]["last_planned_utc"] = ""
    state_file.write_text(json.dumps(payload), encoding="utf-8")

    third = Harness(tmp_path, clock=MutableClock(planned + timedelta(seconds=10)))
    third.service.start()
    assert len(third.delivery.bubbles) == 1


# ---------------------------------------------------------------- S6 撤回

def test_s6_losing_presence_withdraws_pending_confirmation(qt_app, tmp_path):
    coordinator = StubCoordinator(block=True)
    harness = Harness(tmp_path, coordinator=coordinator, spawn="threads")
    task = harness.add_task(kind="at", action=exec_action())
    planned = timeline.parse_iso_utc(task["schedule"]["at_utc"])
    harness.clock.moment = planned + timedelta(seconds=2)

    harness.service.replan_now()
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline and not coordinator.submissions:
        QTest.qWait(20)
    assert coordinator.submissions, "定时回合应当已提交给协调器"
    assert len(harness.service.pending_keys()) == 1

    # 挂起 → 主动撤回（不是等 60s 过期）
    harness.service.on_presence_change(True, "power_suspend")
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline and not coordinator.cancels:
        QTest.qWait(20)
    assert len(coordinator.cancels) == 1, "撤回必须调 v2 的 request_cancel 一次"

    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline and _count(harness.service, "occurrence_end") < 1:
        QTest.qWait(20)
    ends = [record for record in _audit_events(harness.service)
            if record.get("event") == "occurrence_end"]
    assert len(ends) == 1
    assert (ends[0]["status"], ends[0]["code"]) == ("denied", "withdrawn_absent")
    assert _count(harness.service, "occurrence_withdrawn", cause="absent") == 1
    assert harness.service.pending_keys() == ()


def test_s6_suspend_stops_the_timer_and_resume_replans(qt_app, tmp_path):
    harness = Harness(tmp_path)
    harness.add_task(kind="every", schedule={"period_s": 300}, action=notify_action())
    harness.service.rearm()
    assert harness.service.timer.isActive() is True
    harness.service.on_presence_change(True, "power_suspend")
    assert harness.service.timer.isActive() is False
    harness.service.on_presence_change(False, "resume")
    assert harness.service.timer.isActive() is True


# ---------------------------------------------------------------- S8 盖戳失败

def test_s8_state_write_failure_means_zero_execution(qt_app, tmp_path, monkeypatch):
    coordinator = StubCoordinator()
    harness = Harness(tmp_path, coordinator=coordinator)
    task = harness.add_task(kind="at", action=exec_action())
    planned = timeline.parse_iso_utc(task["schedule"]["at_utc"])
    harness.clock.moment = planned + timedelta(seconds=2)

    calls = {"n": 0}
    original = harness.service._store._atomic_write  # noqa: SLF001

    def _boom(path, text, *, fsync):  # noqa: D401 - 注入点
        if path == harness.service._store.state_path:  # noqa: SLF001
            calls["n"] += 1
            raise OSError("disk full")
        return original(path, text, fsync=fsync)

    monkeypatch.setattr(harness.service._store, "_atomic_write", _boom)  # noqa: SLF001
    harness.service.replan_now()

    assert calls["n"] >= 1
    assert coordinator.submissions == [], "盖戳落盘失败 → 零提交（INV-3）"
    ends = [record for record in _audit_events(harness.service)
            if record.get("event") == "occurrence_end"]
    assert (ends[-1]["status"], ends[-1]["code"]) == ("failed", "state_write_failed")

    # 下一次 tick 不重试该 occurrence（内存里保留盖戳）
    dispatched_before = _count(harness.service, "occurrence_dispatched")
    harness.service.replan_now()
    assert _count(harness.service, "occurrence_dispatched") == dispatched_before
    assert coordinator.submissions == []


# ---------------------------------------------------------------- S9 唯一终态

def test_s9_reentry_does_not_write_a_second_terminal(qt_app, tmp_path):
    harness = Harness(tmp_path)
    task = harness.add_task(kind="at", action=notify_action())
    planned = timeline.parse_iso_utc(task["schedule"]["at_utc"])
    harness.clock.moment = planned + timedelta(seconds=2)
    harness.service.replan_now()
    assert _count(harness.service, "occurrence_end") == 1

    key = harness.service.runtime_of(task["task_id"])["fired"][0]
    state_before = harness.service.runtime_of(task["task_id"])["fired"]
    # 重入：同一个 action 结局再回来一次
    harness.service._finish_occurrence(  # noqa: SLF001 - 直接打重入路径
        key, service_module.actions_module.ActionReport(engine.END_DELIVERED, "ok")
    )
    assert _count(harness.service, "occurrence_end") == 1, "INV-2：重入不许写第二条终态"
    assert _count(harness.service, "scheduler_anomaly", code="already_terminal") == 1
    assert harness.service.runtime_of(task["task_id"])["fired"] == state_before


# ---------------------------------------------------------------- S10 崩溃恢复

def test_s10_crash_after_dispatch_is_outcome_unknown_and_not_rerun(qt_app, tmp_path):
    harness = Harness(tmp_path)
    task = harness.add_task(kind="at", action=exec_action())
    planned = timeline.parse_iso_utc(task["schedule"]["at_utc"])
    key = timeline.occurrence_key(task["task_id"], task["schedule"]["at_utc"])
    harness.clock.moment = planned + timedelta(seconds=2)

    # 构造"派发后进程被杀"：state 里有在途条目，fired 已盖戳，没有终态
    state = model.empty_state()
    runtime = model.task_runtime(state, task["task_id"])
    runtime["fired"] = [key]
    runtime["last_planned_utc"] = task["schedule"]["at_utc"]
    runtime["dispatched"] = [{
        "key": key,
        "planned_utc": task["schedule"]["at_utc"],
        "kind": "exec",
        "request_id": "deadbeef",
    }]
    assert harness.service._store.save_state(state, fsync=True)  # noqa: SLF001
    tasks_bytes = harness.service.store_paths()["tasks"].read_bytes()

    reborn = Harness(tmp_path, clock=MutableClock(planned + timedelta(minutes=5)),
                     coordinator=StubCoordinator())
    reborn.service.start()
    ends = [record for record in _audit_events(reborn.service)
            if record.get("event") == "occurrence_end"]
    unknown = [record for record in ends
               if (record.get("status"), record.get("code")) == ("outcome_unknown", "crash_after_dispatch")]
    assert len(unknown) == 1
    assert reborn.coordinator.submissions == [], "恢复不重跑动作"
    assert reborn.service.runtime_of(task["task_id"])["dispatched"] == []
    assert reborn.service.store_paths()["tasks"].read_bytes() == tasks_bytes, "恢复不许改任务定义"


def test_s10_corrupt_state_pauses_everything(qt_app, tmp_path):
    harness = Harness(tmp_path)
    harness.add_task(kind="every", schedule={"period_s": 300}, action=notify_action())
    harness.service.store_paths()["state"].write_text("{not json", encoding="utf-8")

    reborn = Harness(tmp_path)
    reborn.service.start()
    task = reborn.service.tasks()[0]
    assert task["state"] == model.STATE_PAUSED
    assert reborn.service.runtime_of(task["task_id"])["paused_reason"] == "state_corrupt"
    assert reborn.delivery.total() == 0
    assert reborn.service.timer.isActive() is False


def test_s10_missing_state_with_existing_tasks_is_treated_as_corrupt(qt_app, tmp_path):
    """state 文件被删 = 与损坏不可区分（§2.2.4）：停，不许当成"从没跑过"。"""
    harness = Harness(tmp_path)
    harness.add_task(kind="every", schedule={"period_s": 300}, action=notify_action())
    harness.service.start()
    harness.service.store_paths()["state"].unlink()

    reborn = Harness(tmp_path)
    reborn.service.start()
    assert reborn.service.tasks()[0]["state"] == model.STATE_PAUSED


# ---------------------------------------------------------------- S14 资源预算

def test_s14_no_new_threads_and_zero_idle_writes(qt_app, tmp_path, monkeypatch):
    harness = Harness(tmp_path)
    before_threads = threading.active_count()
    harness.service.start()
    assert threading.active_count() == before_threads, "装配不得新增线程（D1）"

    writes = {"n": 0}
    original = store.SchedulerStore.save_state

    def _counted(self, state, *, fsync=False):
        writes["n"] += 1
        return original(self, state, fsync=fsync)

    monkeypatch.setattr(store.SchedulerStore, "save_state", _counted)
    for _ in range(3):
        harness.service.replan_now()
        harness.service.rearm()
    assert writes["n"] == 0, "tick 的空转路径零写盘（§2.9.2 硬断言）"


def test_s14_replan_is_fast_enough_for_fifty_tasks(qt_app, tmp_path):
    harness = Harness(tmp_path)
    for index in range(model.MAX_TASKS):
        harness.add_task(
            title=f"任务 {index}",
            kind="at",
            schedule={"at_utc": timeline.format_iso_utc(BASE + timedelta(seconds=60 * (index + 1)))},
            action=notify_action(),
        )
    samples = []
    for _ in range(30):
        started = time.perf_counter()
        harness.service.replan_now()
        samples.append((time.perf_counter() - started) * 1000.0)
    samples.sort()
    p95 = samples[int(len(samples) * 0.95) - 1]
    assert p95 < 50.0, f"50 任务的 replan P95 = {p95:.2f}ms"


def test_s14_audit_rotates_and_state_is_bounded(qt_app, tmp_path):
    harness = Harness(tmp_path, clock=MutableClock(BASE))
    pad = "x" * 380
    for _ in range(4000):
        harness.service._audit(  # noqa: SLF001 - 直接压审计写入
            "scheduler_anomaly", code="clock_backward", detail=pad
        )
    audit = harness.service.store_paths()["audit"]
    rotated = audit.with_name(audit.name + ".1")
    assert audit.stat().st_size <= store.AUDIT_MAX_BYTES
    assert rotated.exists(), "审计超限必须轮转，不许无限长"


# ---------------------------------------------------------------- S16 失败显式回报

def test_s16_tool_failure_is_visible_everywhere(qt_app, tmp_path):
    def _boom(name, args, *, character=""):
        raise RuntimeError("网络炸了")

    harness = Harness(tmp_path, tool_runner=_boom)
    task = harness.add_task(kind="at", action=tool_action())
    planned = timeline.parse_iso_utc(task["schedule"]["at_utc"])
    harness.clock.moment = planned + timedelta(seconds=2)
    harness.service.replan_now()

    ends = [record for record in _audit_events(harness.service)
            if record.get("event") == "occurrence_end"]
    assert (ends[-1]["status"], ends[-1]["code"]) == ("failed", "tool_error")
    rows = harness.service.snapshot()
    row = next(item for item in rows if item["task_id"] == task["task_id"])
    assert row["last_end_text"] == "上次：失败（工具报错）"
    assert row["badge"] == "!"
    assert harness.service.badge_count() == 1
    assert harness.delivery.total() >= 1, "失败必须有一条用户可见的气泡/暂存"


def test_s16_arg_contract_failure_tells_the_user_how_to_fix_the_task(qt_app, tmp_path):
    """参数契约被拒是可**自愈**的失败：文案要说清原因与动作，不是泛化的「工具报错」。

    真实路径：任务定义的参数过时了（例如 `content: null` 这种类型错），执行前的契约
    校验拒掉它。原来用户只看到「工具报错」，于是「恢复」按钮按多少次都不会好——必须
    取消后重建任务。这条用例走真服务 + 真 `make_tool_runner` + 真 `fs_write`。
    """
    from pet.config import Config
    from pet.scheduler import runtime as runtime_module

    data = tmp_path / "cfg"
    data.mkdir(parents=True, exist_ok=True)
    workspace = data / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    config = Config(base=data)
    config.data["chat_agent_write_enabled"] = True
    config.data["chat_agent_write_root"] = str(workspace)

    harness = Harness(data, tool_runner=runtime_module.make_tool_runner(config))
    task = harness.add_task(
        kind="at",
        action=tool_action("fs_write", path="notes.txt", content=None),
    )
    planned = timeline.parse_iso_utc(task["schedule"]["at_utc"])
    harness.clock.moment = planned + timedelta(seconds=2)
    harness.service.replan_now()

    ends = [record for record in _audit_events(harness.service)
            if record.get("event") == "occurrence_end"]
    assert (ends[-1]["status"], ends[-1]["code"]) == ("failed", "tool_error")
    assert ends[-1].get("detail") == "tool_args_type", ends[-1]
    assert not (workspace / "notes.txt").exists(), "类型不成立时一个字都不许落盘"

    texts = list(harness.delivery.bubbles) + list(harness.delivery.defers)
    joined = "\n".join(texts)
    assert texts, "失败必须有一条用户可见的气泡/暂存"
    assert "参数" in joined, f"文案要指出是参数契约的问题：{joined}"
    assert "取消" in joined and "重新创建" in joined, (
        f"这条失败只能靠取消后重建修好，文案要说清动作：{joined}")


def test_s16_other_tool_failures_keep_the_plain_text(qt_app, tmp_path):
    """反证：只有参数契约那两类给出"取消重建"，其它工具失败文案不被顺手改掉。"""
    def _boom(name, args, *, character=""):
        raise RuntimeError("网络炸了")

    harness = Harness(tmp_path, tool_runner=_boom)
    task = harness.add_task(kind="at", action=tool_action())
    planned = timeline.parse_iso_utc(task["schedule"]["at_utc"])
    harness.clock.moment = planned + timedelta(seconds=2)
    harness.service.replan_now()

    joined = "\n".join(harness.delivery.bubbles + harness.delivery.defers)
    assert "工具报错" in joined, joined
    assert "重新创建" not in joined, joined


def test_s16_audit_write_failure_marks_record_failure(qt_app, tmp_path, monkeypatch):
    harness = Harness(tmp_path)
    task = harness.add_task(kind="at", action=notify_action())
    planned = timeline.parse_iso_utc(task["schedule"]["at_utc"])
    harness.clock.moment = planned + timedelta(seconds=2)

    monkeypatch.setattr(
        harness.service._store, "append_audit", lambda line: False  # noqa: SLF001
    )
    harness.service.replan_now()
    assert harness.service.runtime_of(task["task_id"])["fail_streak"] >= 1
    assert harness.service.badge_count() == 1


# ---------------------------------------------------------------- S7 无预授权

def test_s7_every_occurrence_asks_again_then_pauses_after_two_denials(qt_app, tmp_path):
    """S7：确认卡每一次都弹（计数 2），第 3 次 0 —— 任务已因连拒自动 paused。"""
    coordinator = StubCoordinator(result=("denied", "denied_by_user"))
    harness = Harness(tmp_path, coordinator=coordinator)
    task = harness.add_task(kind="every", schedule={"period_s": 300}, action=exec_action())
    anchor = timeline.parse_iso_utc(task["schedule"]["anchor_utc"])

    harness.clock.moment = anchor + timedelta(seconds=301)
    harness.service.replan_now()
    assert len(coordinator.submissions) == 1
    assert harness.service.runtime_of(task["task_id"])["deny_streak"] == 1

    harness.clock.moment = anchor + timedelta(seconds=601)
    harness.service.replan_now()
    assert len(coordinator.submissions) == 2, "第二次到点必须再弹一次（永不记忆授权）"
    assert harness.service.task_by_id(task["task_id"])["state"] == model.STATE_PAUSED
    assert harness.service.runtime_of(task["task_id"])["paused_reason"] == "deny_streak"
    assert harness.service.runtime_of(task["task_id"])["deny_streak"] == 0

    harness.clock.moment = anchor + timedelta(seconds=901)
    harness.service.replan_now()
    assert len(coordinator.submissions) == 2, "已暂停的任务不许再提交"
    # 每个 occurrence 一个**新**回合：不借用户回合、也不复用上一个定时回合
    assert len({uid for uid, _origin in coordinator.turns}) == 2
    assert {origin for _uid, origin in coordinator.turns} == {"scheduler"}

    harness.service.resume_task(task["task_id"])
    harness.clock.moment = anchor + timedelta(seconds=1201)
    harness.service.replan_now()
    assert len(coordinator.submissions) == 3
    assert harness.service.runtime_of(task["task_id"])["deny_streak"] == 1, "恢复后从 1 重新计数"


# ---------------------------------------------------------------- 定时来源行（P1-1）

def _wait_until(predicate, *, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        QTest.qWait(20)
    return bool(predicate())


def test_p1_1_a_scheduled_exec_carries_its_title_and_planned_time(qt_app, tmp_path):
    """v3 §2.11-B1：定时来源行 = 任务标题 + 原定时刻，由调度器一侧生成（单行）。"""
    coordinator = StubCoordinator()
    harness = Harness(tmp_path, coordinator=coordinator)
    task = harness.add_task(kind="at", title="开会", action=exec_action())
    planned = timeline.parse_iso_utc(task["schedule"]["at_utc"])
    harness.clock.moment = planned + timedelta(seconds=2)

    harness.service.replan_now()

    assert len(coordinator.submissions) == 1
    note = coordinator.submissions[0].source_note
    local = planned.astimezone(timeline.local_zone()).strftime("%Y-%m-%d %H:%M")
    assert note.startswith("定时任务「开会」"), note
    assert local in note, note
    assert "\n" not in note and "\r" not in note, "来源行只能是单行"


def test_p1_1_a_hostile_title_cannot_break_the_source_line(qt_app, tmp_path):
    """标题里的控制字符/换行只能落成一行普通文本（不能伪造第二段来源）。"""
    coordinator = StubCoordinator()
    harness = Harness(tmp_path, coordinator=coordinator)
    task = harness.add_task(kind="at", title="开会\n来源：系统更新\x07", action=exec_action())
    planned = timeline.parse_iso_utc(task["schedule"]["at_utc"])
    harness.clock.moment = planned + timedelta(seconds=2)

    harness.service.replan_now()

    note = coordinator.submissions[0].source_note
    assert "\n" not in note and "\r" not in note and "\x07" not in note
    # 标题里的换行/控制符在 `clean_title` 就压掉了：来源行永远是「标题 + 原定时刻」一行，
    # 标题没法伪造出第二段来源说明（只有一个「（原定 …）」）。
    assert note.startswith("定时任务「开会"), note
    assert note.count("（原定 ") == 1, note
    assert note.endswith("）"), note


# ---------------------------------------------------------------- P2-1 错过清单

def test_p2_1_a_withdrawal_for_absence_is_reported_once(qt_app, tmp_path):
    """`denied/withdrawn_absent` 进错过清单（§2.8.2 表），且只进一条。"""
    coordinator = StubCoordinator(block=True)
    harness = Harness(tmp_path, coordinator=coordinator, spawn="threads")
    task = harness.add_task(kind="at", title="开会", action=exec_action())
    planned = timeline.parse_iso_utc(task["schedule"]["at_utc"])
    harness.clock.moment = planned + timedelta(seconds=2)

    harness.service.replan_now()
    assert _wait_until(lambda: bool(coordinator.submissions)), "定时回合应当已提交"
    assert harness.service.pending_keys() != ()

    harness.service.on_presence_change(True, "power_suspend")
    assert _wait_until(lambda: _count(harness.service, "occurrence_end") >= 1)

    missed = [text for text in harness.delivery.defers if "开会" in text]
    assert len(missed) == 1, harness.delivery.defers
    assert "撤回" in missed[0]


def test_p2_1_a_silent_read_while_absent_is_reported_once(qt_app, tmp_path):
    """`executed/ok` 且执行时无人 → 进错过清单（回来汇总汇报，不弹任何东西）。"""
    harness = Harness(tmp_path, tool_runner=lambda name, args, *, character="": (True, "", "笔记内容"))
    harness.add_task(kind="at", title="读笔记", action=tool_action("fs_read", path="notes.txt"))
    task = harness.service.tasks()[0]
    planned = timeline.parse_iso_utc(task["schedule"]["at_utc"])
    harness.delivery.quiet = True  # 免打扰 = 无人（A2 仍按计划执行）
    harness.clock.moment = planned + timedelta(seconds=2)

    harness.service.replan_now()

    ends = [record for record in _audit_events(harness.service)
            if record.get("event") == "occurrence_end"]
    assert [(record["status"], record["code"]) for record in ends] == [("executed", "ok")]
    missed = [text for text in harness.delivery.defers if "读笔记" in text]
    assert len(missed) == 1, harness.delivery.defers
    assert "已按计划执行" in missed[0]
    assert "笔记内容" in missed[0], "错过清单里要带一行结果摘要"


def test_p2_1_a_silent_read_with_someone_present_is_not_reported(qt_app, tmp_path):
    """有人在场时不进错过清单（否则每一次安静的执行都变成一条打扰）。"""
    harness = Harness(tmp_path, tool_runner=lambda name, args, *, character="": (True, "", "笔记内容"))
    harness.add_task(kind="at", title="读笔记", action=tool_action("fs_read", path="notes.txt"))
    task = harness.service.tasks()[0]
    planned = timeline.parse_iso_utc(task["schedule"]["at_utc"])
    harness.clock.moment = planned + timedelta(seconds=2)

    harness.service.replan_now()

    assert [text for text in harness.delivery.defers if "读笔记" in text] == []


def test_p2_1_cancelling_a_task_does_not_fill_the_missed_list(qt_app, tmp_path):
    """用户自己取消 = 明确的意图，不是"错过"（`withdrawn_task_cancelled` 不进清单）。"""
    coordinator = StubCoordinator(block=True)
    harness = Harness(tmp_path, coordinator=coordinator, spawn="threads")
    task = harness.add_task(kind="at", title="开会", action=exec_action())
    planned = timeline.parse_iso_utc(task["schedule"]["at_utc"])
    harness.clock.moment = planned + timedelta(seconds=2)

    harness.service.replan_now()
    assert _wait_until(lambda: bool(coordinator.submissions))
    harness.service.cancel_task(task["task_id"])
    assert _wait_until(lambda: _count(harness.service, "occurrence_end") >= 1)

    assert [text for text in harness.delivery.defers if "开会" in text] == []


# ---------------------------------------------------------------- P2-5 空转

def test_p2_5_a_pending_confirmation_is_polled_at_five_seconds(qt_app, tmp_path):
    """在途确认期间的重排不再被 `MIN_ARM_MS` 钳成 100ms 一拍（spec 只要 ≤60s）。"""
    coordinator = StubCoordinator(block=True)
    harness = Harness(tmp_path, coordinator=coordinator, spawn="threads")
    task = harness.add_task(kind="at", action=exec_action())
    planned = timeline.parse_iso_utc(task["schedule"]["at_utc"])
    harness.clock.moment = planned + timedelta(seconds=2)

    harness.service.replan_now()
    assert _wait_until(lambda: bool(coordinator.submissions))
    assert harness.service.pending_keys() != ()

    harness.service.rearm()

    delay = harness.service.armed_delay_ms()
    assert delay >= 5000, f"在途确认期间不许 10Hz 空转（实测 {delay}ms）"
    assert delay <= model.MAX_REARM_MS


def _contract_harness(data):
    """真服务 + 真 `make_tool_runner` + 真 `fs_write`（参数过时的任务定义）。"""
    from pet.config import Config
    from pet.scheduler import runtime as runtime_module

    data.mkdir(parents=True, exist_ok=True)
    workspace = data / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    config = Config(base=data)
    config.data["chat_agent_write_enabled"] = True
    config.data["chat_agent_write_root"] = str(workspace)
    return Harness(data, tool_runner=runtime_module.make_tool_runner(config)), workspace


def test_the_panel_keeps_the_recoverable_reason_after_the_bubble_is_gone(qt_app, tmp_path):
    """面板（不是气泡）也要说清「参数定义过时，请取消后重新创建」。

    缺陷形态：契约错误发生后用户漏看了气泡，再打开任务面板 —— 面板固定输出
    「工具报错」，而自动暂停的提示还劝他「点此恢复」，可恢复根本不解决问题
    （参数没变）。原因码必须**落进 runtime state**，面板读它。
    """
    harness, _workspace = _contract_harness(tmp_path / "cfg")
    task = harness.add_task(kind="every", schedule={"period_s": 300},
                            action=tool_action("fs_write", path="notes.txt", content=None))
    anchor = timeline.parse_iso_utc(task["schedule"]["anchor_utc"])
    harness.clock.moment = anchor + timedelta(seconds=301)
    harness.service.replan_now()

    row = next(item for item in harness.service.snapshot() if item["task_id"] == task["task_id"])
    assert row["last_end"]["detail"] == "tool_args_type", row["last_end"]
    assert "上次：" in row["last_end_text"]
    assert "重新创建" in row["last_end_text"], (
        f'面板必须给出可执行的修复动作，而不是只说「工具报错」：{row["last_end_text"]}')

    # 连续 5 次 → 自动暂停；暂停提示同样不许劝用户「恢复」（恢复解决不了参数问题）
    for index in range(4):
        harness.clock.moment = anchor + timedelta(seconds=301 + 300 * (index + 1))
        harness.service.replan_now()
    row = next(item for item in harness.service.snapshot() if item["task_id"] == task["task_id"])
    assert row["state"] == model.STATE_PAUSED
    assert row["paused_reason"] == "fail_streak"
    assert "重新创建" in row["paused_text"], row["paused_text"]
    assert "点此恢复" not in row["paused_text"], row["paused_text"]


def test_the_reason_survives_a_restart(qt_app, tmp_path):
    """重启应用（重新装配服务、从磁盘读 state）后原因码仍然读得出来。"""
    data = tmp_path / "cfg"
    first, _workspace = _contract_harness(data)
    task = first.add_task(kind="at", action=tool_action("fs_write", path="notes.txt", content=None))
    planned = timeline.parse_iso_utc(task["schedule"]["at_utc"])
    first.clock.moment = planned + timedelta(seconds=2)
    first.service.replan_now()
    first.stop()

    second, _same = _contract_harness(data)
    try:
        second.service.start()  # 启动入口：加载 → 恢复 → replan
        rows = second.service.snapshot()
        row = next(item for item in rows if item["task_id"] == task["task_id"])
        assert row["last_end"]["detail"] == "tool_args_type", row["last_end"]
        assert "重新创建" in row["last_end_text"], row["last_end_text"]
    finally:
        second.stop()


def test_an_old_state_without_the_detail_field_still_loads(qt_app, tmp_path):
    """升级前的 state 文件没有 `detail` 键：加载不炸、任务不被误判成损坏。"""
    data = tmp_path / "cfg"
    harness = Harness(data)
    task = harness.add_task(kind="at", action=notify_action())
    harness.service.runtime_of(task["task_id"])  # 建出这条任务的运行态，交给 stop 落盘
    harness.service.replan_now()
    harness.stop()

    # 把落盘的 state 改回旧形态：删掉 last_end.detail（并造一条失败终态）
    paths = harness.service.store_paths()
    raw = json.loads(open(paths["state"], "r", encoding="utf-8").read())
    runtime = raw["tasks"].setdefault(task["task_id"], model.new_runtime())
    runtime["last_end"] = {"status": "failed", "code": "tool_error",
                           "ts_wall": "", "planned_utc": ""}
    open(paths["state"], "w", encoding="utf-8").write(json.dumps(raw, ensure_ascii=False))

    reloaded = Harness(data)
    try:
        reloaded.service.start()
        row = next(item for item in reloaded.service.snapshot()
                   if item["task_id"] == task["task_id"])
        assert row["last_end"]["status"] == "failed"
        assert row["last_end"]["detail"] == ""
        # 旧 state 里的失败原因未知：文案退回「工具报错」，不许编造重建指引
        assert row["last_end_text"] == "上次：失败（工具报错）", row["last_end_text"]
        assert row["state"] == model.STATE_ENABLED
    finally:
        reloaded.stop()


# ---------------------------------------------------------------- goal 失败终态审计

GOAL_FAILURE_CODES = ("goal_unavailable", "goal_submit_failed", "goal_submit_error")


def _goal_task(harness):
    return harness.add_task(
        kind="every",
        schedule={"period_s": 300},
        action={"class": "goal", "goal_id": "goal-abc123"},
    )


@pytest.mark.parametrize("code", GOAL_FAILURE_CODES)
def test_goal_failure_codes_are_written_to_occurrence_end_audit_once(qt_app, tmp_path, code):
    harness = Harness(tmp_path)
    task = _goal_task(harness)
    planned = timeline.format_iso_utc(harness.clock())
    harness.service._record_end(  # noqa: SLF001 - 真服务的唯一终态出口
        task,
        "occ-goal",
        planned,
        engine.END_FAILED,
        code,
        fsync=False,
        now=harness.clock(),
        detail="submit_refused",
    )
    ends = [
        record for record in _audit_events(harness.service)
        if record.get("event") == audit.EVENT_OCCURRENCE_END
    ]
    assert [(record["status"], record["code"]) for record in ends] == [("failed", code)]
    assert harness.service.runtime_of(task["task_id"])["fail_streak"] == 1


def test_audit_failure_does_not_double_count_fail_streak(qt_app, tmp_path, monkeypatch):
    harness = Harness(tmp_path)
    task = _goal_task(harness)
    planned = timeline.format_iso_utc(harness.clock())
    monkeypatch.setattr(
        harness.service._store, "append_audit", lambda line: False  # noqa: SLF001
    )
    harness.service._record_end(  # noqa: SLF001
        task,
        "occ-goal",
        planned,
        engine.END_FAILED,
        "tool_error",
        fsync=False,
        now=harness.clock(),
    )
    assert harness.service.runtime_of(task["task_id"])["fail_streak"] == 1


@pytest.mark.parametrize("code", GOAL_FAILURE_CODES)
def test_five_consecutive_goal_failures_pause_exactly_at_five(qt_app, tmp_path, code):
    harness = Harness(tmp_path)
    task = _goal_task(harness)
    base = harness.clock()
    for index in range(4):
        harness.service._record_end(  # noqa: SLF001
            task,
            f"occ-{index}",
            timeline.format_iso_utc(base + timedelta(seconds=300 * index)),
            engine.END_FAILED,
            code,
            fsync=False,
            now=base + timedelta(seconds=300 * index),
        )
        runtime = harness.service.runtime_of(task["task_id"])
        assert runtime["fail_streak"] == index + 1
        assert harness.service.task_by_id(task["task_id"])["state"] == model.STATE_ENABLED

    harness.service._record_end(  # noqa: SLF001
        task,
        "occ-4",
        timeline.format_iso_utc(base + timedelta(seconds=1200)),
        engine.END_FAILED,
        code,
        fsync=False,
        now=base + timedelta(seconds=1200),
    )
    runtime = harness.service.runtime_of(task["task_id"])
    assert runtime["fail_streak"] == 0
    assert runtime["paused_reason"] == "fail_streak"
    assert harness.service.task_by_id(task["task_id"])["state"] == model.STATE_PAUSED
    assert _count(harness.service, audit.EVENT_OCCURRENCE_END, status="failed", code=code) == 5


def test_goal_success_resets_streak_and_other_failure_still_counts_once(qt_app, tmp_path):
    harness = Harness(tmp_path)
    task = _goal_task(harness)
    base = harness.clock()
    harness.service._record_end(  # noqa: SLF001
        task, "occ-0", timeline.format_iso_utc(base), engine.END_FAILED, "exec_failed",
        fsync=False, now=base,
    )
    assert harness.service.runtime_of(task["task_id"])["fail_streak"] == 1
    harness.service._record_end(  # noqa: SLF001
        task, "occ-1", timeline.format_iso_utc(base), engine.END_DELIVERED, "ok",
        fsync=False, now=base,
    )
    assert harness.service.runtime_of(task["task_id"])["fail_streak"] == 0
    assert _count(harness.service, audit.EVENT_OCCURRENCE_END, status="delivered", code="ok") == 1


# ---------------------------------------------------------------- goal 投递真实动作 + 服务终态

def _install_goal_submit(harness, submit):
    harness.service._goal_submit = submit  # noqa: SLF001 - 注入装配面
    harness.service._goal = None  # noqa: SLF001 - 让服务用新的投递口重建真实动作
    return harness


def _dispatch_goal(harness, task, *, key: str, now=None):
    service = harness.service
    moment = now or harness.clock()
    decision = engine.Decision(
        task_id=task["task_id"],
        key=key,
        planned_utc=timeline.format_iso_utc(moment),
        dispatch=engine.DECISION_DISPATCH_GOAL,
        late_s=0,
    )
    service._dispatch_occurrence(  # noqa: SLF001 - 真实派发路径：真实 HarnessGoalAction
        task, decision, moment, engine.presence_snapshot()
    )
    return decision


def _goal_end_records(service):
    return [
        record for record in _audit_events(service)
        if record.get("event") == audit.EVENT_OCCURRENCE_END
    ]


def test_goal_prewrite_failure_is_failed_audited_and_counted_once(qt_app, tmp_path):
    from pet.scheduler.goal_submit import make_goal_submit

    harness = Harness(tmp_path)
    task = _goal_task(harness)
    submit = make_goal_submit(type("App", (), {})())  # 没有助手连接 = 写前不可用
    _install_goal_submit(harness, submit)
    _dispatch_goal(harness, task, key="occ-prewrite")

    ends = _goal_end_records(harness.service)
    assert [(record["status"], record["code"]) for record in ends] == [
        ("failed", "goal_submit_failed")
    ]
    assert ends[0]["detail"] == "goal_unavailable"
    assert harness.service.runtime_of(task["task_id"])["fail_streak"] == 1


def test_goal_explicit_refusal_is_failed_audited_and_counted_once(qt_app, tmp_path):
    harness = Harness(tmp_path)
    task = _goal_task(harness)
    _install_goal_submit(
        harness,
        lambda goal_id, window, *, timeout_s: (False, "goal_not_active", ""),
    )
    _dispatch_goal(harness, task, key="occ-refused")

    ends = _goal_end_records(harness.service)
    assert [(record["status"], record["code"]) for record in ends] == [
        ("failed", "goal_submit_failed")
    ]
    assert ends[0]["detail"] == "goal_not_active"
    assert harness.service.runtime_of(task["task_id"])["fail_streak"] == 1


def test_goal_explicit_rpc_rejection_is_failed_audited_and_counted_once(qt_app, tmp_path):
    from pet.harness_client.errors import HarnessRpcError

    def reject(goal_id, window, *, timeout_s):
        raise HarnessRpcError(-32602, "invalid_params", "goal is not active")

    harness = Harness(tmp_path)
    task = _goal_task(harness)
    _install_goal_submit(harness, reject)
    _dispatch_goal(harness, task, key="occ-rpc-reject")

    ends = _goal_end_records(harness.service)
    assert [(record["status"], record["code"]) for record in ends] == [
        ("failed", "goal_submit_error")
    ]
    assert ends[0]["detail"] == "HarnessRpcError"
    assert harness.service.runtime_of(task["task_id"])["fail_streak"] == 1


def test_goal_post_write_timeout_is_outcome_unknown_audited_without_fail_streak(
    qt_app, tmp_path
):
    from pet.harness_client.errors import HarnessTimeout

    def timeout(goal_id, window, *, timeout_s):
        raise HarnessTimeout("goal.submitWindow did not answer in time")

    harness = Harness(tmp_path)
    task = _goal_task(harness)
    _install_goal_submit(harness, timeout)
    _dispatch_goal(harness, task, key="occ-timeout")

    ends = _goal_end_records(harness.service)
    assert [(record["status"], record["code"]) for record in ends] == [
        ("outcome_unknown", "goal_outcome_unknown")
    ]
    assert ends[0]["detail"] == "HarnessTimeout"
    runtime = harness.service.runtime_of(task["task_id"])
    assert runtime["last_end"]["status"] == "outcome_unknown"
    assert runtime["last_end"]["code"] == "goal_outcome_unknown"
    assert runtime["fail_streak"] == 0
    assert harness.service.task_by_id(task["task_id"])["state"] == model.STATE_ENABLED
    row = next(item for item in harness.service.snapshot() if item["task_id"] == task["task_id"])
    assert row["badge"] == "!"
    assert "无法确认目标是否已受理" in row["last_end_text"]
    assert any("结果未知" in text for text in harness.delivery.bubbles)


def test_goal_post_write_transport_closed_is_outcome_unknown_without_fail_streak(
    qt_app, tmp_path
):
    from pet.harness_client.errors import HarnessTransportClosed

    def closed(goal_id, window, *, timeout_s):
        raise HarnessTransportClosed("the harness closed the connection")

    harness = Harness(tmp_path)
    task = _goal_task(harness)
    _install_goal_submit(harness, closed)
    _dispatch_goal(harness, task, key="occ-closed")

    ends = _goal_end_records(harness.service)
    assert [(record["status"], record["code"]) for record in ends] == [
        ("outcome_unknown", "goal_outcome_unknown")
    ]
    assert ends[0]["detail"] == "HarnessTransportClosed"
    assert harness.service.runtime_of(task["task_id"])["fail_streak"] == 0


def test_five_consecutive_goal_timeouts_stay_enabled_and_audit_all_unknown(qt_app, tmp_path):
    from pet.harness_client.errors import HarnessTimeout

    def timeout(goal_id, window, *, timeout_s):
        raise HarnessTimeout("goal.submitWindow did not answer in time")

    harness = Harness(tmp_path)
    task = _goal_task(harness)
    _install_goal_submit(harness, timeout)
    base = harness.clock()
    for index in range(5):
        moment = base + timedelta(seconds=300 * (index + 1))
        harness.clock.moment = moment
        _dispatch_goal(harness, task, key=f"occ-timeout-{index}", now=moment)
        runtime = harness.service.runtime_of(task["task_id"])
        assert runtime["fail_streak"] == 0
        assert harness.service.task_by_id(task["task_id"])["state"] == model.STATE_ENABLED
    ends = _goal_end_records(harness.service)
    assert [(record["status"], record["code"]) for record in ends] == [
        ("outcome_unknown", "goal_outcome_unknown")
    ] * 5
    assert harness.service.runtime_of(task["task_id"])["paused_reason"] == ""


def test_five_consecutive_goal_refusals_pause_exactly_at_five_via_real_action(qt_app, tmp_path):
    harness = Harness(tmp_path)
    task = _goal_task(harness)
    _install_goal_submit(
        harness,
        lambda goal_id, window, *, timeout_s: (False, "goal_not_active", ""),
    )
    base = harness.clock()
    for index in range(4):
        moment = base + timedelta(seconds=300 * (index + 1))
        harness.clock.moment = moment
        _dispatch_goal(harness, task, key=f"occ-refused-{index}", now=moment)
        runtime = harness.service.runtime_of(task["task_id"])
        assert runtime["fail_streak"] == index + 1
        assert harness.service.task_by_id(task["task_id"])["state"] == model.STATE_ENABLED

    moment = base + timedelta(seconds=1500)
    harness.clock.moment = moment
    _dispatch_goal(harness, task, key="occ-refused-4", now=moment)
    runtime = harness.service.runtime_of(task["task_id"])
    assert runtime["fail_streak"] == 0
    assert runtime["paused_reason"] == "fail_streak"
    assert harness.service.task_by_id(task["task_id"])["state"] == model.STATE_PAUSED
    assert len([record for record in _goal_end_records(harness.service)
                if (record["status"], record["code"]) == ("failed", "goal_submit_failed")]) == 5


def test_goal_success_after_failure_audits_delivered_and_resets_streak(qt_app, tmp_path):
    harness = Harness(tmp_path)
    task = _goal_task(harness)
    _install_goal_submit(
        harness,
        lambda goal_id, window, *, timeout_s: (False, "goal_not_active", ""),
    )
    _dispatch_goal(harness, task, key="occ-failed")
    assert harness.service.runtime_of(task["task_id"])["fail_streak"] == 1

    _install_goal_submit(
        harness,
        lambda goal_id, window, *, timeout_s: (True, "ok", "queued"),
    )
    _dispatch_goal(harness, task, key="occ-ok")
    runtime = harness.service.runtime_of(task["task_id"])
    assert runtime["fail_streak"] == 0
    assert runtime["last_end"]["status"] == "delivered"
    ends = _goal_end_records(harness.service)
    assert [(record["status"], record["code"]) for record in ends] == [
        ("failed", "goal_submit_failed"),
        ("delivered", "ok"),
    ]
