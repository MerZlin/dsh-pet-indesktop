# -*- coding: utf-8 -*-
"""v3 定时任务：时间算术 / occurrence 身份 / DST（SPEC §2.2、§4.3-2）。

纯函数用例：全部注入 `now` 与时区，不读真实时钟、不需要窗口。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from pet.scheduler import timeline

UTC = timezone.utc
NOW = datetime(2026, 10, 23, 12, 0, 0, tzinfo=UTC)


def _at_task(moment: datetime, task_id: str = "t1") -> dict:
    return {
        "task_id": task_id,
        "kind": "at",
        "schedule": {"at_utc": timeline.format_iso_utc(moment)},
        "created_at_utc": timeline.format_iso_utc(NOW),
    }


def _period_task(anchor: datetime, period: int, task_id: str = "t2") -> dict:
    return {
        "task_id": task_id,
        "kind": "every",
        "schedule": {"period_s": period, "anchor_utc": timeline.format_iso_utc(anchor)},
        "created_at_utc": timeline.format_iso_utc(anchor),
    }


def _anchor_task(hhmm: str, days=None, task_id: str = "t3") -> dict:
    schedule = {"anchor_local_hhmm": hhmm}
    schedule["days"] = "daily" if days is None else days
    return {
        "task_id": task_id,
        "kind": "every",
        "schedule": schedule,
        "created_at_utc": timeline.format_iso_utc(NOW),
    }


# ---------------------------------------------------------------- 基本往返

def test_iso_roundtrip_and_second_precision():
    moment = datetime(2026, 10, 23, 12, 34, 56, 789000, tzinfo=UTC)
    text = timeline.format_iso_utc(moment)
    assert text == "2026-10-23T12:34:56Z"
    assert timeline.parse_iso_utc(text) == datetime(2026, 10, 23, 12, 34, 56, tzinfo=UTC)
    assert timeline.parse_iso_utc("2026-10-23T20:34:56+08:00") == datetime(
        2026, 10, 23, 12, 34, 56, tzinfo=UTC
    )
    assert timeline.parse_iso_utc("") is None
    assert timeline.parse_iso_utc("2026-10-23 20:34") is None


def test_occurrence_key_is_derived_from_planned_instant_not_actual():
    a = timeline.occurrence_key("task", "2026-10-23T12:00:00Z")
    b = timeline.occurrence_key("task", "2026-10-23T12:00:00Z")
    c = timeline.occurrence_key("task", "2026-10-23T12:05:00Z")
    d = timeline.occurrence_key("other", "2026-10-23T12:00:00Z")
    assert a == b and a != c and a != d
    assert len(a) == 16


# ---------------------------------------------------------------- next_planned_after

def test_next_planned_after_is_strictly_greater_than_now():
    """防自旋的核心不变量（§2.3.3）：任何时刻都不许返回 ≤ now 的计划点。"""
    anchor = NOW - timedelta(days=3)
    task = _period_task(anchor, 300)
    cursor = anchor
    for _ in range(200):
        nxt = timeline.next_planned_after(task, cursor)
        assert nxt is not None and nxt > cursor
        cursor = nxt
    # 边界：恰好落后一个周期时也必须给出下一个点，而不是同一个点
    exact = anchor + timedelta(seconds=300)
    assert timeline.next_planned_after(task, exact) == exact + timedelta(seconds=300)


def test_next_planned_after_at_is_one_shot():
    planned = NOW + timedelta(seconds=30)
    task = _at_task(planned)
    assert timeline.next_planned_after(task, NOW) == planned
    assert timeline.next_planned_after(task, planned) is None


def test_next_planned_after_respects_last_planned_floor():
    anchor = NOW
    task = _period_task(anchor, 600)
    stored = timeline.format_iso_utc(anchor + timedelta(seconds=600))
    nxt = timeline.next_planned_after(task, NOW, last_planned_utc=stored)
    assert nxt == anchor + timedelta(seconds=1200)


@pytest.mark.parametrize("hours", [1, 6, 12, 23, 24, 48, 168])
def test_period_curves_are_monotonic(hours):
    task = _period_task(NOW, 3600)
    after = NOW + timedelta(hours=hours)
    nxt = timeline.next_planned_after(task, after)
    assert nxt is not None and nxt > after
    assert (nxt - NOW).total_seconds() % 3600 == 0


# ---------------------------------------------------------------- due_points

def test_due_points_lists_every_unhandled_occurrence():
    task = _period_task(NOW, 300)
    later = NOW + timedelta(seconds=1500)  # 5 个周期
    scan = timeline.due_points(task, (), later)
    assert len(scan.points) == 5
    assert scan.newest == NOW + timedelta(seconds=1500)
    assert scan.truncated == 0
    # 已盖戳的点不再出现
    key = timeline.occurrence_key(task["task_id"], timeline.format_iso_utc(scan.points[0]))
    scan2 = timeline.due_points(task, (key,), later)
    assert scan2.points[0] == scan.points[1]


def test_due_points_respects_last_planned_floor():
    task = _period_task(NOW, 300)
    later = NOW + timedelta(seconds=1500)
    floor = timeline.format_iso_utc(NOW + timedelta(seconds=1200))
    scan = timeline.due_points(task, (), later, last_planned_utc=floor)
    assert len(scan.points) == 1
    assert scan.newest == NOW + timedelta(seconds=1500)


def test_due_points_truncates_and_reports_count():
    task = _period_task(NOW, 300)
    later = NOW + timedelta(seconds=300 * 80)
    scan = timeline.due_points(task, (), later, cap=50)
    assert len(scan.points) == 50
    assert scan.newest == later
    assert scan.truncated == 30


# ---------------------------------------------------------------- anchor_local + DST

def test_anchor_local_daily_next_time():
    task = _anchor_task("09:00")
    tz = ZoneInfo("Asia/Shanghai")
    nxt = timeline.next_planned_after(task, NOW, tz=tz)
    assert nxt is not None
    local = nxt.astimezone(tz)
    assert (local.hour, local.minute) == (9, 0)
    assert local.date() >= NOW.astimezone(tz).date()


def test_anchor_local_weekday_filter():
    task = _anchor_task("09:00", days=[1, 3])  # 周一、周三
    tz = ZoneInfo("Asia/Shanghai")
    cursor = NOW
    for _ in range(6):
        nxt = timeline.next_planned_after(task, cursor, tz=tz)
        assert nxt is not None
        assert nxt.astimezone(tz).isoweekday() in (1, 3)
        cursor = nxt


def test_anchor_local_dst_gap_takes_first_valid_instant():
    """前拨缺位（02:30 不存在）→ 取其后第一个有效瞬时（§6.3-4）。"""
    tz = ZoneInfo("Europe/Berlin")
    task = _anchor_task("02:30")
    before = datetime(2026, 3, 29, 0, 0, tzinfo=UTC)  # 2026-03-29 01:00 CET → 03:00 CEST
    nxt = timeline.next_planned_after(task, before, tz=tz)
    assert nxt is not None
    local = nxt.astimezone(tz)
    assert local.hour == 3, f"缺位时刻应落到 03:30 之后第一个有效瞬时，实际 {local}"
    scan = timeline.due_points(
        task, (), datetime(2026, 3, 30, 12, 0, tzinfo=UTC), tz=tz
    )
    assert scan.dst_adjusted is True


def test_anchor_local_dst_duplicate_fires_once():
    """回拨重复（02:30 出现两次）→ 只触发一次，取较早的那一次。"""
    tz = ZoneInfo("Europe/Berlin")
    task = _anchor_task("02:30")
    after = datetime(2026, 10, 24, 23, 0, tzinfo=UTC)  # 2026-10-25 回拨日
    first = timeline.next_planned_after(task, after, tz=tz)
    second = timeline.next_planned_after(task, first, tz=tz)
    assert first is not None and second is not None
    assert first.astimezone(tz).hour == 2 and first.astimezone(tz).minute == 30
    # 重复时刻只触发一次：下一次是**次日**的 02:30（UTC 上看是 +25h，因为回拨一小时），
    # 而不是同一天第二次 02:30。
    assert second.astimezone(tz).date() == first.astimezone(tz).date() + timedelta(days=1)
    assert second.astimezone(tz).hour == 2 and second.astimezone(tz).minute == 30


def test_no_dst_zone_still_covered():
    """中国时区没有 DST，但同一批断言必须有覆盖（§4.3-2）。"""
    tz = ZoneInfo("Asia/Shanghai")
    task = _anchor_task("23:59")
    nxt = timeline.next_planned_after(task, NOW, tz=tz)
    assert nxt.astimezone(tz).strftime("%H:%M") == "23:59"


@pytest.mark.parametrize("day_text", ["2026-02-28", "2026-12-31", "2026-01-01"])
def test_month_and_year_boundaries(day_text):
    day = datetime.fromisoformat(day_text + "T00:00:00").replace(tzinfo=UTC)
    task = _anchor_task("00:05")
    nxt = timeline.next_planned_after(task, day, tz=UTC)
    assert nxt is not None and nxt > day


def test_leap_day_2028():
    task = _anchor_task("12:00")
    after = datetime(2028, 2, 28, 23, 0, tzinfo=UTC)
    nxt = timeline.next_planned_after(task, after, tz=UTC)
    assert nxt is not None
    assert nxt.astimezone(UTC).date().isoformat() in ("2028-02-29", "2028-03-01")


# ---------------------------------------------------------------- 展示

def test_human_schedule_and_next_fires():
    task = _period_task(NOW, 3600)
    assert timeline.human_schedule(task) == "每 1 小时一次"
    fires = timeline.next_fires(task, NOW, 3)
    assert len(fires) == 3
    assert fires[1] - fires[0] == timedelta(hours=1)
    assert timeline.next_fire_local_text(task, NOW).endswith("后）")


def test_human_schedule_variants():
    at_task = _at_task(NOW + timedelta(days=1))
    assert timeline.human_schedule(at_task).startswith("一次性：周")
    anchor = _anchor_task("09:00")
    assert timeline.human_schedule(anchor) == "每天 09:00"
    weekly = _anchor_task("09:00", days=[1, 3])
    assert timeline.human_schedule(weekly) == "每周一、周三 09:00"
    assert timeline.human_schedule(_period_task(NOW, 300)) == "每 5 分钟一次"
