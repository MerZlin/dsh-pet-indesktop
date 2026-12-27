from datetime import datetime, timedelta, timezone
from importlib import import_module
from importlib.util import find_spec

import pytest


def _core():
    name = "pet.memory_digest_core"
    assert find_spec(name) is not None, "C4 has no deterministic calendar digest core"
    return import_module(name)


def test_calendar_periods_use_utc_days_iso_weeks_and_months():
    core = _core()
    texts = ["年尾", "跨年 ISO 周", "新的 ISO 周"]
    entries = [core.Source(key, datetime.fromisoformat(at), text)
               for key, at, text in zip("abc", (
                   "2025-12-31T23:59:00+00:00", "2026-01-02T08:00:00+08:00",
                   "2026-01-05T00:00:00+00:00"), texts, strict=True)]
    digest = core.build_digest(entries)
    assert digest == core.build_digest(reversed(entries))
    memberships = {(row.period, row.bucket): tuple(entry.key for entry in row.entries)
                   for row in digest}
    assert memberships == {
        ("day", "2025-12-31"): ("a",), ("day", "2026-01-02"): ("b",),
        ("day", "2026-01-05"): ("c",), ("week", "2026-W01"): ("b", "a"),
        ("week", "2026-W02"): ("c",), ("month", "2025-12"): ("a",),
        ("month", "2026-01"): ("c", "b"),
    }


def test_byte_and_item_budget_is_shared_by_the_three_periods():
    core = _core()
    now = datetime(2026, 1, 5, tzinfo=timezone.utc)
    entries = [core.Source("same-time-b", now, "甲𐐀x"), core.Source("same-time-a", now, "乙")]
    digest = core.build_digest(entries, max_items=2, max_bytes=10, excerpt_bytes=7)
    excerpts = [entry for row in digest for entry in row.entries]
    assert [(entry.key, entry.text) for entry in excerpts] == [
        ("same-time-b", "甲𐐀"), ("same-time-b", "甲")]
    assert sum(len(entry.text.encode("utf-8")) for entry in excerpts) == 10


def test_empty_input_and_invalid_inputs_fail_without_guessing():
    core = _core()
    valid = core.Source("id", datetime(2026, 1, 5, tzinfo=timezone.utc), "abc")
    assert core.build_digest([]) == ()
    assert core.build_digest([valid], max_bytes=0) == ()
    assert core.build_digest([valid], max_items=0) == ()
    assert core.build_digest([valid], excerpt_bytes=0) == ()
    assert core.build_digest([core.Source("empty", valid.at, " \n")]) == ()
    with pytest.raises(ValueError, match="timezone"):
        core.build_digest([core.Source("bad", datetime(2026, 1, 5), "abc")])
    with pytest.raises(ValueError, match="budget"):
        core.build_digest([valid], max_items=-1)
    with pytest.raises(ValueError, match="duplicate"):
        core.build_digest([valid, core.Source("id", valid.at, "different")])


def test_calendar_uses_the_callers_local_day_across_new_year():
    core = _core()
    source = core.Source('cross-year', datetime(2025, 12, 31, 22, tzinfo=timezone.utc), 'text')
    east = timezone(timedelta(hours=8))
    digest = core.build_digest([source], bucket_date=lambda moment: moment.astimezone(east).date())
    assert {row.period: row.bucket for row in digest} == {
        'day': '2026-01-01', 'week': '2026-W01', 'month': '2026-01',
    }
