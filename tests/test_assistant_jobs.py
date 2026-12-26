# -*- coding: utf-8 -*-
"""D3：长任务后台化**内核与数据层**（`pet/assistant/jobs.py`）的守门用例。

缺口（`HARNESS-GAP-2026-10-31.md` §P0-5）：没有 job 注册表，没有"跑完通知你"，
关窗即结束。用户说"把这 20 个文件里的日期都改一下"然后切走，今天只能盯着或者放弃。

本批只做内核 + 数据层（**不接界面**），六条红线各有一组用例：

1. **四条主路径**（注册 / 查询 / 取消 / 完成）给的每一个事实都准：状态、进度、
   摘要、起止时间、失败原因；
2. **属主隔离**：另一个会话、或同一会话的另一个回合，`get` 拿到 `None`、`jobs`
   拿到空元组、`cancel`/`finish` 拿到 `False`——不是靠调用方自觉过滤，是根本没查过
   那个桶；
3. **有界**：并发 / 活动 / 保留条数 / 摘要长度 / 事件条数 / 缓存会话数，逐个撞上限；
4. **取消真的停下且状态准确**：取消之后不再停在"运行中"，迟到的 `finish` 不许翻案，
   排队中的取消掉之后**永远不会**被提升成运行；
5. **完成通知**：一条终态一条事件、重复回调不补发、窗口内限速、载荷与
   `notify.Notice` **同形**（复用既有通道的去重原语，不新造总线）；
6. **关窗之后查得到**：终态落盘到该会话自己的文件，`close_session` 之后同一个和
   全新的注册表都能读回。

另外三条静态钉子（都是"防未来的手滑"）：内核 import 不拉起 Qt、整个生命周期不新增
线程/定时器（事件驱动，没有常驻轮询）、侧车目录与 journal/usage 同一套根。

**零 Qt**：本文件不 import PySide6（第 7 组用子进程证明内核也拉不起 Qt）。
"""

from __future__ import annotations

import json
import math
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from pet.assistant import jobs as job_mod
from pet.assistant import notify as notify_mod
from pet.assistant import turn_journal as journal_mod

ROOT = Path(__file__).resolve().parents[1]

#: 用例里的两个会话、三个回合（属主）。
SESSION_A = "sess-a"
SESSION_B = "sess-b"
TURN_1 = "turn-1"
TURN_2 = "turn-2"


# ---------------------------------------------------------------- 夹具
class _Clock:
    """可推进的假时钟：注册/完成的时间字段与限速窗口都要确定性。"""

    def __init__(self, start: float) -> None:
        self.value = float(start)

    def __call__(self) -> float:
        return self.value

    def advance(self, delta: float) -> float:
        self.value += float(delta)
        return self.value


class _Harness:
    """一个注册表 + 假时钟 + 两个回调记录器（事件与状态变化分开记）。"""

    def __init__(self, root: Path, *, instance_id: str = "slot-1") -> None:
        self.root = Path(root)
        self.instance_id = instance_id
        self.clock = _Clock(1_700_000_000.0)
        self.mono = _Clock(1_000.0)
        self.events: list[job_mod.JobEvent] = []
        self.changes: list[job_mod.Job] = []
        self.registry = self.new_registry()

    def new_registry(self, *, sink=None, on_change=None) -> job_mod.JobRegistry:
        return job_mod.JobRegistry(
            self.root,
            instance_id=self.instance_id,
            sink=self.events.append if sink is None else sink,
            on_change=self.changes.append if on_change is None else on_change,
            clock=self.clock,
            mono=self.mono,
        )


@pytest.fixture
def harness(tmp_path):
    return _Harness(tmp_path / "jobs")


def _register(harness, *, session=SESSION_A, owner=TURN_1, kind="bulk-edit",
              title="改 20 个文件里的日期", **kwargs):
    return harness.registry.register(session, owner, kind, title=title, **kwargs)


# ---------------------------------------------------------------- 1. 注册 / 查询
def test_registered_job_carries_every_fact_the_task_center_needs(harness):
    """一个 job 至少要有：id、属主、状态、进度、结果摘要、开始与结束时间。"""
    job = _register(harness, turn_id=TURN_1, cancel=lambda _job: None)

    assert job is not None
    assert job.job_id and len(job.job_id) <= 64
    assert (job.session_id, job.owner, job.turn_id) == (SESSION_A, TURN_1, TURN_1)
    assert (job.kind, job.title) == ("bulk-edit", "改 20 个文件里的日期")
    assert job.status == job_mod.STATUS_RUNNING
    assert job.progress is None            # 未知就是未知，不伪造 0
    assert job.summary == "" and job.error == ""
    assert job.created_at == harness.clock()
    assert job.started_at == harness.clock()
    assert job.ended_at is None
    assert job.is_terminal is False
    assert job.duration_s is None


def test_query_returns_the_job_by_id_and_newest_first(harness):
    first = _register(harness)
    second = _register(harness, title="第二件事")

    assert harness.registry.get(SESSION_A, first.job_id) == first
    listed = harness.registry.jobs(SESSION_A)
    assert [job.job_id for job in listed] == [second.job_id, first.job_id]
    assert len(listed) == 2


def test_query_can_be_narrowed_by_status_owner_and_limit(harness):
    running = _register(harness)
    finished = _register(harness, owner=TURN_2, title="另一回合")
    harness.registry.finish(SESSION_A, finished.job_id, owner=TURN_2, summary="好了")

    assert [job.job_id for job in harness.registry.jobs(SESSION_A, status=job_mod.STATUS_DONE)] == [
        finished.job_id,
    ]
    assert [job.job_id for job in harness.registry.jobs(SESSION_A, owner=TURN_2)] == [
        finished.job_id,
    ]
    assert [job.job_id for job in harness.registry.jobs(SESSION_A, limit=1)] == [finished.job_id]
    assert [job.job_id for job in harness.registry.jobs(SESSION_A, owner=TURN_1)] == [
        running.job_id,
    ]


def test_an_unknown_job_is_simply_absent(harness):
    assert harness.registry.get(SESSION_A, "no-such-job") is None
    assert harness.registry.jobs(SESSION_A) == ()
    assert harness.registry.jobs("never-opened") == ()


def test_progress_is_clamped_and_visible_until_the_job_ends(harness):
    job = _register(harness)

    assert harness.registry.progress(SESSION_A, job.job_id, 0.4, note="3/20") is True
    live = harness.registry.get(SESSION_A, job.job_id)
    assert (live.progress, live.note) == (0.4, "3/20")

    harness.registry.progress(SESSION_A, job.job_id, 7.5)          # 超上界 → 夹到 1.0
    assert harness.registry.get(SESSION_A, job.job_id).progress == 1.0
    harness.registry.progress(SESSION_A, job.job_id, -3)           # 负值 → 夹到 0.0
    assert harness.registry.get(SESSION_A, job.job_id).progress == 0.0

    harness.registry.finish(SESSION_A, job.job_id, summary="好了")
    assert harness.registry.progress(SESSION_A, job.job_id, 0.5) is False   # 终态后一律拒绝
    assert harness.registry.get(SESSION_A, job.job_id).progress == 0.0


# ---------------------------------------------------------------- 2. 属主隔离
def test_another_session_cannot_see_or_cancel_the_job(harness):
    """另一个会话：查不到、列不出、取消不了、点评不了。"""
    cancelled: list[str] = []
    job = _register(harness, cancel=lambda snap: cancelled.append(snap.job_id))

    assert harness.registry.get(SESSION_B, job.job_id) is None
    assert harness.registry.jobs(SESSION_B) == ()
    assert harness.registry.cancel(SESSION_B, job.job_id, reason="想停你") is False
    assert harness.registry.finish(SESSION_B, job.job_id, summary="越权完成") is False
    assert harness.registry.progress(SESSION_B, job.job_id, 0.9) is False

    still = harness.registry.get(SESSION_A, job.job_id)          # A 这一份一点没被改
    assert still.status == job_mod.STATUS_RUNNING
    assert still.summary == "" and still.ended_at is None
    assert cancelled == []


def test_another_owner_in_the_same_session_cannot_see_or_cancel_the_job(harness):
    """同一会话的另一个回合：拿不到、取消不了；会话级视图（任务中心）仍看得到。"""
    cancelled: list[str] = []
    job = _register(harness, owner=TURN_1, cancel=lambda snap: cancelled.append(snap.job_id))

    assert harness.registry.get(SESSION_A, job.job_id, owner=TURN_2) is None
    assert harness.registry.jobs(SESSION_A, owner=TURN_2) == ()
    assert harness.registry.cancel(SESSION_A, job.job_id, owner=TURN_2) is False
    assert harness.registry.get(SESSION_A, job.job_id, owner=TURN_1) == job
    assert [item.job_id for item in harness.registry.jobs(SESSION_A)] == [job.job_id]
    assert cancelled == []


def test_another_pet_reads_a_different_store_and_sees_nothing(harness, tmp_path):
    """不同宠 = 不同实例目录（`sessions[-<inst>]`）：连文件都不在一处。"""
    job = _register(harness)
    other = _Harness(tmp_path / "jobs-slot-2", instance_id="slot-2")

    assert other.registry.get(SESSION_A, job.job_id) is None
    assert other.registry.jobs(SESSION_A) == ()
    assert other.registry.cancel(SESSION_A, job.job_id) is False


# ---------------------------------------------------------------- 3. 完成 / 失败
def test_finish_marks_done_and_records_summary_and_end_time(harness):
    job = _register(harness)
    harness.clock.advance(12.5)

    assert harness.registry.finish(SESSION_A, job.job_id, summary="20 个文件都改完了") is True
    done = harness.registry.get(SESSION_A, job.job_id)
    assert done.status == job_mod.STATUS_DONE
    assert done.summary == "20 个文件都改完了"
    assert done.ended_at == harness.clock()
    assert done.duration_s == pytest.approx(12.5)
    assert done.is_terminal is True


def test_failed_finish_records_the_reason(harness):
    job = _register(harness)

    assert harness.registry.finish(
        SESSION_A, job.job_id, ok=False, summary="第 7 个文件被占用", error="file_locked",
    ) is True
    failed = harness.registry.get(SESSION_A, job.job_id)
    assert failed.status == job_mod.STATUS_FAILED
    assert (failed.summary, failed.error) == ("第 7 个文件被占用", "file_locked")


def test_a_terminal_job_never_changes_again(harness):
    """终态是终态：迟到的完成不许把「失败」翻成「完成」，也不许补一条事件。"""
    job = _register(harness)
    harness.registry.finish(SESSION_A, job.job_id, ok=False, error="boom")
    assert len(harness.events) == 1

    assert harness.registry.finish(SESSION_A, job.job_id, summary="其实成了") is False
    still = harness.registry.get(SESSION_A, job.job_id)
    assert still.status == job_mod.STATUS_FAILED
    assert still.summary == ""
    assert len(harness.events) == 1


def test_the_summary_is_truncated_to_the_ceiling(harness):
    job = _register(harness)
    harness.registry.finish(SESSION_A, job.job_id, summary="啊" * 5000)

    summary = harness.registry.get(SESSION_A, job.job_id).summary
    assert len(summary) == job_mod.SUMMARY_MAX_CHARS
    assert summary.endswith("…")


# ---------------------------------------------------------------- 4. 取消
def test_cancel_of_a_running_job_really_stops_it_and_settles_the_state(harness):
    """取消：回调被叫一次（协作式停止），状态**立刻**离开「运行中」。"""
    stops: list[str] = []
    job = _register(harness, cancel=lambda snap: stops.append(snap.job_id))
    harness.clock.advance(3.0)

    assert harness.registry.cancel(SESSION_A, job.job_id, reason="user_stop") is True
    cancelled = harness.registry.get(SESSION_A, job.job_id)
    assert cancelled.status == job_mod.STATUS_CANCELLED
    assert cancelled.is_terminal is True
    assert cancelled.cancel_reason == "user_stop"
    assert cancelled.ended_at == harness.clock()
    assert stops == [job.job_id]
    assert harness.registry.jobs(SESSION_A, status=job_mod.STATUS_RUNNING) == ()


def test_a_cancelled_job_cannot_be_finished_later(harness):
    job = _register(harness)
    harness.registry.cancel(SESSION_A, job.job_id)

    assert harness.registry.finish(SESSION_A, job.job_id, summary="迟到的好消息") is False
    assert harness.registry.cancel(SESSION_A, job.job_id) is False   # 幂等：第二次是 False
    after = harness.registry.get(SESSION_A, job.job_id)
    assert after.status == job_mod.STATUS_CANCELLED
    assert after.summary == ""


def test_no_status_can_stay_running_after_a_cancel_sweep(harness):
    """把每一档都取消一遍：任何一个 job 都不许停在「运行中」。"""
    jobs_seen = []
    for index in range(job_mod.MAX_ACTIVE_PER_SESSION):
        jobs_seen.append(_register(harness, title=f"第 {index} 件"))
    for job in jobs_seen:
        harness.registry.cancel(SESSION_A, job.job_id)
    for job in jobs_seen:
        assert harness.registry.get(SESSION_A, job.job_id).is_terminal, job


def test_cancelling_a_queued_job_means_it_never_starts(harness):
    """排队中被取消：之后有空位也不许把它提升成运行。"""
    started: list[str] = []
    running = [
        _register(harness, title=f"占位 {index}")
        for index in range(job_mod.MAX_RUNNING_PER_SESSION)
    ]
    queued = _register(harness, title="排队的那个", on_start=lambda snap: started.append(snap.job_id))
    assert queued.status == job_mod.STATUS_QUEUED
    assert queued.started_at is None

    assert harness.registry.cancel(SESSION_A, queued.job_id, reason="用户不等了") is True
    assert harness.registry.get(SESSION_A, queued.job_id).status == job_mod.STATUS_CANCELLED

    harness.registry.finish(SESSION_A, running[0].job_id, summary="腾出位置")
    assert started == []
    assert harness.registry.get(SESSION_A, queued.job_id).status == job_mod.STATUS_CANCELLED


# ---------------------------------------------------------------- 5. 并发与活动上限
def test_the_running_ceiling_queues_the_next_job_and_promotes_the_oldest(harness):
    started: list[str] = []
    running = [
        _register(harness, title=f"占位 {index}")
        for index in range(job_mod.MAX_RUNNING_PER_SESSION)
    ]
    queued = _register(harness, title="排队的那个", on_start=lambda snap: started.append(snap.job_id))
    assert queued.status == job_mod.STATUS_QUEUED
    assert started == []                     # 没空位：一个都没启动

    harness.registry.finish(SESSION_A, running[0].job_id, summary="先完成一个")
    promoted = harness.registry.get(SESSION_A, queued.job_id)
    assert promoted.status == job_mod.STATUS_RUNNING
    assert promoted.started_at == harness.clock()
    assert started == [queued.job_id]        # 提升回调恰好一次
    assert len(harness.registry.jobs(SESSION_A, status=job_mod.STATUS_RUNNING)) == (
        job_mod.MAX_RUNNING_PER_SESSION
    )


def test_queued_jobs_start_in_registration_order(harness):
    started: list[str] = []
    running = [
        _register(harness, title=f"占位 {index}")
        for index in range(job_mod.MAX_RUNNING_PER_SESSION)
    ]
    waiting = [
        _register(harness, title=f"排队 {index}", on_start=lambda snap: started.append(snap.job_id))
        for index in range(3)
    ]
    for job in running:
        harness.registry.finish(SESSION_A, job.job_id, summary="好了")
    assert started == [job.job_id for job in waiting]


def test_the_active_ceiling_refuses_to_register_more(harness):
    accepted = [
        _register(harness, title=f"第 {index} 件")
        for index in range(job_mod.MAX_ACTIVE_PER_SESSION)
    ]
    assert all(job is not None for job in accepted)

    refused = _register(harness, title="第 9 件")
    assert refused is None                                  # 拒绝，不抛异常
    assert len(harness.registry.jobs(SESSION_A)) == job_mod.MAX_ACTIVE_PER_SESSION


def test_retention_keeps_the_newest_jobs_and_bounds_the_file(harness):
    total = job_mod.MAX_JOBS_PER_SESSION + 8
    for index in range(total):
        job = _register(harness, title=f"第 {index} 件")
        harness.registry.finish(SESSION_A, job.job_id, summary="做完了")

    kept = harness.registry.jobs(SESSION_A)
    assert len(kept) == job_mod.MAX_JOBS_PER_SESSION
    assert kept[0].title == f"第 {total - 1} 件"
    assert kept[-1].title == f"第 {total - job_mod.MAX_JOBS_PER_SESSION} 件"

    payload = json.loads(harness.root.joinpath(f"{SESSION_A}.json").read_text(encoding="utf-8"))
    assert len(payload["jobs"]) == job_mod.MAX_JOBS_PER_SESSION
    assert harness.root.joinpath(f"{SESSION_A}.json").stat().st_size < job_mod.MAX_STORE_BYTES


def test_the_cached_session_count_is_bounded(harness, tmp_path):
    """12 个会话各留一份结果：内存里缓存的会话数不许超过上限，文件一个不少。"""
    count = job_mod.MAX_SESSIONS + 4
    for index in range(count):
        name = f"s{index}"
        job = harness.registry.register(name, f"t{index}", "bulk", title=f"第 {index} 件")
        harness.registry.finish(name, job.job_id, summary="好了")

    assert len(harness.registry) <= job_mod.MAX_SESSIONS
    assert harness.registry.stats()["jobs"] <= job_mod.MAX_SESSIONS * job_mod.MAX_JOBS_PER_SESSION
    for index in range(count):
        assert harness.root.joinpath(f"s{index}.json").is_file()
    # 被挤出内存的那个会话照样能读回来（读侧是瞬时的，不占缓存）
    assert harness.registry.jobs("s0")[0].status == job_mod.STATUS_DONE


def test_a_ninth_busy_session_is_refused_instead_of_growing_without_bound(harness):
    for index in range(job_mod.MAX_SESSIONS):
        assert harness.registry.register(f"busy{index}", f"t{index}", "bulk", title="占位") is not None

    assert harness.registry.register("busy-too-many", "t", "bulk", title="第 9 个会话") is None
    assert len(harness.registry) == job_mod.MAX_SESSIONS


# ---------------------------------------------------------------- 6. 完成通知
def test_one_completion_emits_exactly_one_notice_shaped_event(harness):
    job = _register(harness, turn_id=TURN_1)
    harness.registry.finish(SESSION_A, job.job_id, summary="20 个文件都改完了")

    assert len(harness.events) == 1
    event = harness.events[0]
    assert (event.job_id, event.session_id, event.owner, event.turn_id) == (
        job.job_id, SESSION_A, TURN_1, TURN_1)
    assert (event.status, event.job_title) == (job_mod.STATUS_DONE, job.title)
    assert event.title == notify_mod.TITLE
    assert "做完了" in event.body and "点一下回到那一轮结果" in event.body
    assert len(event.body) <= job_mod.NOTICE_BODY_MAX_CHARS

    notice = event.as_notice()
    assert isinstance(notice, notify_mod.Notice)
    assert (notice.instance_id, notice.session_id, notice.turn_id) == (
        harness.instance_id, SESSION_A, TURN_1)
    assert (notice.title, notice.body) == (event.title, event.body)
    assert notice.outcome == journal_mod.OUTCOME_COMPLETED


def test_the_notice_payload_is_a_superset_of_the_existing_notice(harness):
    """同形：既有 `notify.Notice` 的每个字段这里都有（接线只需原样换过去）。"""
    from dataclasses import fields

    event_fields = {field.name for field in fields(job_mod.JobEvent)}
    notice_fields = {field.name for field in fields(notify_mod.Notice)}
    assert notice_fields <= event_fields


def test_a_failed_job_notifies_with_the_failure_wording(harness):
    job = _register(harness)
    harness.registry.finish(SESSION_A, job.job_id, ok=False, error="boom")

    event = harness.events[0]
    assert event.status == job_mod.STATUS_FAILED
    assert "没做成" in event.body and "点一下回到那一轮看现场" in event.body
    assert event.as_notice().outcome == journal_mod.OUTCOME_FAILED


def test_a_job_never_notifies_twice(harness):
    job = _register(harness)
    harness.registry.finish(SESSION_A, job.job_id, summary="好了")
    harness.registry.finish(SESSION_A, job.job_id, summary="好了")
    assert len(harness.events) == 1


def test_a_user_cancel_does_not_notify(harness):
    """用户自己点的取消不弹通知（他就在现场，而且是他让停的）。"""
    job = _register(harness)
    harness.registry.cancel(SESSION_A, job.job_id, reason="user_stop")
    assert harness.events == []


def test_notices_are_rate_limited_per_session_and_recover_after_the_window(harness):
    burst = job_mod.EVENT_BURST
    for index in range(burst + 4):
        job = _register(harness, title=f"第 {index} 件")
        harness.registry.finish(SESSION_A, job.job_id, summary="好了")

    assert len(harness.events) == burst                  # 窗口内只发 burst 条
    assert harness.registry.stats()["suppressed"] == 4   # 被压掉的如实计数

    harness.mono.advance(job_mod.EVENT_WINDOW_S + 0.1)   # 窗口过去，额度回来
    job = _register(harness, title="窗口之后")
    harness.registry.finish(SESSION_A, job.job_id, summary="好了")
    assert len(harness.events) == burst + 1


def test_the_rate_limit_is_per_session_not_global(harness):
    for session in (SESSION_A, SESSION_B):
        for index in range(job_mod.EVENT_BURST):
            job = harness.registry.register(session, TURN_1, "bulk", title=f"第 {index} 件")
            harness.registry.finish(session, job.job_id, summary="好了")
    assert len(harness.events) == job_mod.EVENT_BURST * 2


def test_a_broken_sink_never_breaks_the_job(harness, caplog):
    def boom(_event):
        raise RuntimeError("通知出口炸了")

    registry = harness.new_registry(sink=boom)
    job = registry.register(SESSION_A, TURN_1, "bulk", title="照常跑")
    assert registry.finish(SESSION_A, job.job_id, summary="好了") is True
    assert registry.get(SESSION_A, job.job_id).status == job_mod.STATUS_DONE


def test_a_broken_cancel_callback_never_breaks_the_cancel(harness):
    def boom(_snapshot):
        raise RuntimeError("停不下来")

    job = _register(harness, cancel=boom)
    assert harness.registry.cancel(SESSION_A, job.job_id) is True
    assert harness.registry.get(SESSION_A, job.job_id).status == job_mod.STATUS_CANCELLED


def test_every_transition_is_pushed_to_on_change(harness):
    """界面拿得到"变了"：注册 / 进度 / 完成各推一次快照（不需要轮询）。"""
    job = _register(harness)
    harness.registry.progress(SESSION_A, job.job_id, 0.5)
    harness.registry.finish(SESSION_A, job.job_id, summary="好了")

    assert [snapshot.status for snapshot in harness.changes] == [
        job_mod.STATUS_RUNNING, job_mod.STATUS_RUNNING, job_mod.STATUS_DONE,
    ]
    assert harness.changes[1].progress == 0.5


# ---------------------------------------------------------------- 7. 关窗 / 落盘
def test_the_result_survives_a_closed_session(harness):
    job = _register(harness)
    harness.registry.finish(SESSION_A, job.job_id, summary="20 个文件都改完了")

    assert harness.registry.close_session(SESSION_A) == 0      # 没有活动任务要结算
    reopened = harness.registry.jobs(SESSION_A)
    assert [(item.job_id, item.status, item.summary) for item in reopened] == [
        (job.job_id, job_mod.STATUS_DONE, "20 个文件都改完了"),
    ]
    assert harness.root.joinpath(f"{SESSION_A}.json").is_file()


def test_a_brand_new_registry_reads_the_result_from_the_session_directory(harness):
    job = _register(harness)
    harness.registry.finish(SESSION_A, job.job_id, summary="好了")

    fresh = harness.new_registry()
    assert [item.job_id for item in fresh.jobs(SESSION_A)] == [job.job_id]
    assert fresh.jobs(SESSION_A)[0].summary == "好了"
    assert fresh.jobs(SESSION_B) == ()          # 另一条会话仍然是空的


def test_closing_a_session_settles_its_running_jobs_as_cancelled(harness):
    stops: list[str] = []
    running = _register(harness, cancel=lambda snap: stops.append(snap.job_id))
    queued = [
        _register(harness, title=f"排队 {index}", on_start=lambda snap: stops.append("started"))
        for index in range(2)
    ]

    settled = harness.registry.close_session(SESSION_A)
    assert settled == 1 + len(queued)
    assert stops == [running.job_id]            # 只有真在跑的那个需要叫停
    for job in [running, *queued]:
        record = harness.registry.get(SESSION_A, job.job_id)
        assert record.status == job_mod.STATUS_CANCELLED
        assert record.cancel_reason == job_mod.CANCEL_OWNER_CLOSED
        assert record.is_terminal is True


def test_an_orphaned_running_record_is_settled_on_the_next_load(harness):
    """进程没了，运行中的任务不可能还在跑：载入时一律结算为已取消（interrupted）。"""
    job = _register(harness)
    path = harness.root / f"{SESSION_A}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "version": job_mod.VERSION,
        "session": SESSION_A,
        "jobs": [{
            "id": job.job_id, "owner": TURN_1, "turn_id": TURN_1, "kind": "bulk-edit",
            "title": "上次没跑完", "status": job_mod.STATUS_RUNNING,
            "created": 1.0, "started": 2.0,
        }],
    }, ensure_ascii=False), encoding="utf-8")

    loaded = harness.new_registry().jobs(SESSION_A)[0]
    assert loaded.status == job_mod.STATUS_CANCELLED
    assert loaded.error == job_mod.INTERRUPTED
    assert loaded.ended_at is not None


def test_the_store_path_follows_the_session_namespace(tmp_path):
    """侧车路径与 journal/usage 同根：`sessions[-<inst>]/<ns>/jobs/<session>.json`。"""
    class _Config:
        dir = str(tmp_path)
        instance_id = "slot-2"

    root = job_mod.jobs_root(_Config())
    assert root == tmp_path / "sessions-slot-2" / "assistant" / "jobs"
    assert job_mod.jobs_path(_Config(), SESSION_A) == root / f"{SESSION_A}.json"
    # 与 journal 的 sessions 根同一份公式（第三份副本必须有守卫，不许各自漂移）
    assert root.parents[1] == journal_mod._sessions_root(_Config())

    _Config.instance_id = "slot-0"               # slot-0 与空后缀同一档
    assert job_mod.jobs_root(_Config()) == tmp_path / "sessions" / "assistant" / "jobs"
    _Config.instance_id = ""
    assert job_mod.jobs_root(_Config()) == tmp_path / "sessions" / "assistant" / "jobs"


def test_no_store_path_for_an_illegal_session_id(tmp_path):
    class _Config:
        dir = str(tmp_path)
        instance_id = ""

    for bad in ("", "../etc", "a" * 65, "sess/with/slash", "sess a"):
        assert job_mod.jobs_path(_Config(), bad) is None


def test_the_record_file_shape_is_pinned(harness):
    job = _register(harness)
    harness.registry.finish(SESSION_A, job.job_id, summary="好了")

    payload = json.loads(harness.root.joinpath(f"{SESSION_A}.json").read_text(encoding="utf-8"))
    assert payload["version"] == job_mod.VERSION
    assert payload["session"] == SESSION_A
    row = payload["jobs"][0]
    assert set(row) == {
        "id", "owner", "turn_id", "kind", "title", "status", "progress", "note",
        "summary", "error", "cancel_reason", "created", "started", "ended",
    }
    assert row["status"] == job_mod.STATUS_DONE


# ---------------------------------------------------------------- 8. 坏数据
@pytest.mark.parametrize("content", [
    "这不是 JSON",
    "",
    "[]",
    '{"version": 99, "jobs": []}',
    '{"version": 1, "jobs": "不是列表"}',
    '{"version": 1, "jobs": [1, "x", null, []]}',
    '{"version": 1, "jobs": [{"id": null, "status": "running"}]}',
    '{"version": 1, "jobs": [{"id": "a", "status": "飞行中"}]}',
])
def test_a_corrupt_store_degrades_to_empty_without_raising(harness, content):
    harness.root.mkdir(parents=True, exist_ok=True)
    harness.root.joinpath(f"{SESSION_A}.json").write_text(content, encoding="utf-8")

    assert harness.new_registry().jobs(SESSION_A) == ()


def test_a_job_with_a_bad_field_still_loads_with_that_field_dropped(harness):
    """坏字段只丢它自己（进度读不懂 = 未知），不许因为一个字段把整条记录扔掉。"""
    harness.root.mkdir(parents=True, exist_ok=True)
    harness.root.joinpath(f"{SESSION_A}.json").write_text(json.dumps({
        "version": job_mod.VERSION,
        "session": SESSION_A,
        "jobs": [{"id": "a", "status": job_mod.STATUS_DONE, "progress": "NaN?",
                  "summary": None, "created": "昨天"}],
    }), encoding="utf-8")

    loaded = harness.new_registry().jobs(SESSION_A)
    assert len(loaded) == 1
    assert loaded[0].job_id == "a"
    assert loaded[0].progress is None and loaded[0].summary == ""
    assert loaded[0].created_at == 0.0


def test_an_oversized_store_is_treated_as_unreadable(harness):
    harness.root.mkdir(parents=True, exist_ok=True)
    big = json.dumps({"version": job_mod.VERSION, "session": SESSION_A,
                      "jobs": [{"id": "spam", "status": "done"}]})
    harness.root.joinpath(f"{SESSION_A}.json").write_text(
        big + " " * (job_mod.MAX_STORE_BYTES + 1), encoding="utf-8")

    assert harness.new_registry().jobs(SESSION_A) == ()


def test_absurd_arguments_never_raise(harness):
    job = _register(harness)

    assert harness.registry.get("", job.job_id) is None
    assert harness.registry.get("../etc", job.job_id) is None
    assert harness.registry.jobs("") == ()
    assert harness.registry.jobs(None) == ()
    assert harness.registry.register("", TURN_1, "bulk") is None
    assert harness.registry.register("../etc", TURN_1, "bulk") is None
    assert harness.registry.register(SESSION_A, "", "") is not None      # 空属主/空 kind 兜底
    assert harness.registry.cancel(SESSION_A, None) is False
    assert harness.registry.finish(SESSION_A, "") is False
    assert harness.registry.close_session("") == 0
    for bad in (float("nan"), float("inf"), "abc", None, object()):
        assert harness.registry.progress(SESSION_A, job.job_id, bad) in (True, False)


def test_absurd_strings_are_truncated_instead_of_stored_raw(harness):
    job = harness.registry.register(
        SESSION_A, "o" * 500, "k" * 500, title="标" * 500, turn_id="t" * 500,
    )
    assert job is not None
    assert len(job.owner) <= job_mod.OWNER_MAX_CHARS
    assert len(job.kind) <= job_mod.KIND_MAX_CHARS
    assert len(job.title) == job_mod.TITLE_MAX_CHARS
    assert len(job.turn_id) <= job_mod.OWNER_MAX_CHARS


def test_a_nan_progress_is_ignored_rather_than_stored(harness):
    job = _register(harness)
    harness.registry.progress(SESSION_A, job.job_id, 0.25)
    harness.registry.progress(SESSION_A, job.job_id, float("nan"))
    assert harness.registry.get(SESSION_A, job.job_id).progress == 0.25
    assert not math.isnan(harness.registry.get(SESSION_A, job.job_id).progress)


def test_an_unwritable_store_does_not_break_the_turn(harness, tmp_path):
    """磁盘写不出去：任务状态照样正确，只是不落盘（不许把回合炸掉）。"""
    blocker = tmp_path / "blocked"
    blocker.write_text("我是文件不是目录", encoding="utf-8")
    registry = job_mod.JobRegistry(blocker / "jobs")

    job = registry.register(SESSION_A, TURN_1, "bulk", title="照常跑")
    assert job is not None
    assert registry.finish(SESSION_A, job.job_id, summary="好了") is True
    assert registry.get(SESSION_A, job.job_id).status == job_mod.STATUS_DONE


# ---------------------------------------------------------------- 9. 静态钉子
def test_the_bounds_are_pinned():
    """上限就是这几个数字（报告里的实测数字以这里为唯一真源）。"""
    assert job_mod.MAX_RUNNING_PER_SESSION == 4
    assert job_mod.MAX_ACTIVE_PER_SESSION == 8
    assert job_mod.MAX_JOBS_PER_SESSION == 32
    assert job_mod.MAX_SESSIONS == 8
    assert job_mod.TITLE_MAX_CHARS == 80
    assert job_mod.SUMMARY_MAX_CHARS == 200
    assert job_mod.NOTE_MAX_CHARS == 120
    assert job_mod.ERROR_MAX_CHARS == 120
    assert job_mod.OWNER_MAX_CHARS == 64
    assert job_mod.KIND_MAX_CHARS == 32
    assert job_mod.MAX_STORE_BYTES == 256 * 1024
    assert job_mod.EVENT_MEMORY == 256
    assert job_mod.EVENT_BURST == 3
    assert job_mod.EVENT_WINDOW_S == 10.0
    assert job_mod.NOTICE_BODY_MAX_CHARS == 160
    # H0-W3b（2026-11-15）：第六档「未确认」进闭集——断链之后既不是运行中（假忙）也
    # 不是终态（替未知下结论）。判据没有放松，反而多钉一条：**终态仍然只有三个**
    # （四态还是四个，"未确认"不是第五个终态），且它与运行中互斥。
    #
    # W30-N07（2026-11-17）：第七档 `delivered_unverified` 进闭集，而且它是**第四个
    # 终态**——Harness 的第五终态（已交付、未独立核验）落到 job 上必须有自己的中性
    # 终止值；漏映射会落 `failed` 缺省，把用户的正常答复涂成失败红。闭集判据照旧是
    # 等号（多一个、少一个都红），不做成"至少包含"。
    assert set(job_mod.STATUSES) == {
        job_mod.STATUS_QUEUED, job_mod.STATUS_RUNNING, job_mod.STATUS_UNCONFIRMED,
        job_mod.STATUS_DONE, job_mod.STATUS_FAILED, job_mod.STATUS_CANCELLED,
        job_mod.STATUS_DELIVERED_UNVERIFIED,
    }
    assert job_mod.STATUS_UNCONFIRMED == "unconfirmed"
    assert job_mod.STATUS_DELIVERED_UNVERIFIED == "delivered_unverified"
    assert set(job_mod.TERMINAL_STATUSES) == {
        job_mod.STATUS_DONE, job_mod.STATUS_FAILED, job_mod.STATUS_CANCELLED,
        job_mod.STATUS_DELIVERED_UNVERIFIED,
    }, "「未确认」不是终态：替未知下结论正是它要修的缺陷"
    assert job_mod.STATUS_UNCONFIRMED not in job_mod.TERMINAL_STATUSES


def test_the_kernel_never_starts_a_thread_or_a_timer(tmp_path):
    """事件驱动，没有常驻轮询：整个生命周期里线程数一条不变。"""
    import inspect

    source = inspect.getsource(job_mod)
    for forbidden in ("threading.Thread(", "QTimer", ".after(", "while True"):
        assert forbidden not in source, forbidden

    before = threading.active_count()
    registry = job_mod.JobRegistry(tmp_path / "probe")
    job = registry.register(SESSION_A, TURN_1, "bulk", title="别落盘")
    registry.progress(SESSION_A, job.job_id, 0.5)
    registry.cancel(SESSION_A, job.job_id)
    assert threading.active_count() == before


def test_the_kernel_imports_without_qt():
    """脱离 Qt 单测的证据：新解释器里 import 完不许有 PySide6（也不许拖 chat.service）。"""
    code = (
        "import sys, threading;"
        "import pet.assistant.jobs;"
        "qt = any(m == 'PySide6' or m.startswith('PySide6.') for m in sys.modules);"
        "chat = 'pet.chat.service' in sys.modules;"
        "print('QT=%s CHAT_SERVICE=%s THREADS=%d' % (qt, chat, threading.active_count()))"
    )
    out = subprocess.run([sys.executable, "-c", code], cwd=str(ROOT),
                         capture_output=True, text=True, timeout=180)
    assert out.returncode == 0, out.stderr
    assert "QT=False CHAT_SERVICE=False" in out.stdout, out.stdout


def test_the_store_never_enumerates_the_sessions_root():
    """守卫自证：本模块不许对 `*.root` 做目录枚举（会把 assistant 目录当角色）。"""
    import inspect

    source = inspect.getsource(job_mod)
    for forbidden in (".root.iterdir(", ".root.glob(", "scandir(", "listdir("):
        assert forbidden not in source, forbidden


def test_weak_callback_does_not_keep_the_owner_alive():
    """注册表常驻回调不许把面板钉住（2026-10-31 首次全量抓到的泄漏根因）。"""
    import gc
    import weakref

    class _Owner:
        def __init__(self):
            self.seen = []

        def changed(self, job):
            self.seen.append(job)
            return "ok"

    owner = _Owner()
    callback = job_mod.weak_callback(owner, "changed")
    assert callback("第一个") == "ok"
    assert owner.seen == ["第一个"]

    ref = weakref.ref(owner)
    del owner
    gc.collect()
    assert ref() is None, "weak_callback 仍持有 owner"
    assert callback("第二个") is None, "owner 已回收时应静默 no-op"
