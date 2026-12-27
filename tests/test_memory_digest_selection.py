import json
import random
from dataclasses import asdict
from datetime import date, datetime, timedelta, timezone

import pytest

from pet import memory_digest_core as core
from pet.chat import memory_digest as chat

NOW = datetime(2026, 1, 5, tzinfo=timezone.utc)


def _candidate(key, scale, text, *, at=NOW, digest=None):
    return core.Candidate(key, at, text, ((scale, at.date().isoformat()),), digest=digest)


def _three_scales(count):
    return [*(_candidate(f'd{i:03}', 'day', f'闲聊 {i:03}', at=NOW + timedelta(minutes=i))
              for i in range(count)),
            _candidate('week', 'week', '上周决定', at=NOW - timedelta(days=7)),
            _candidate('month', 'month', '上月约定', at=NOW - timedelta(days=30))]


def test_recent_chatter_cannot_crowd_out_week_and_month():
    result = core.select_scales(_three_scales(40), max_items=3, max_bytes=120)
    assert {row.key for row in result} == {'d039', 'week', 'month'}


@pytest.mark.parametrize('count', [1, 40, 298])
def test_bytes_and_slots_are_bounded(count):
    result = core.select_scales(_three_scales(count), max_items=3, max_bytes=34)
    assert len(result) == 3
    assert sum(len(row.text.encode()) for row in result) <= 34
    assert {period for row in result for period, _ in row.periods} == {'day', 'week', 'month'}


def test_same_digest_keeps_every_period_and_only_one_body():
    records = [_candidate(name, name, '同文𐐀') for name in ('day', 'week', 'month')]
    result, = core.select_scales(records, max_items=3, max_bytes=10)
    assert result.text == '同文𐐀'
    assert tuple(scale for scale, _ in result.periods) == ('day', 'week', 'month')
    assert not result.truncated


def test_selection_is_byte_identical_after_shuffle():
    records = _three_scales(298) + [_candidate('later', 'day', '甲𐐀乙𐐀' * 20)]
    def render(items):
        return json.dumps([asdict(row) for row in core.select_scales(items, max_items=6, max_bytes=71)],
                          ensure_ascii=False).encode()
    expected = render(records)
    random.Random(12).shuffle(records)
    assert render(records) == expected


def test_unicode_truncation_and_three_worst_case_layers_fit():
    records = [_candidate(scale, scale, '甲𐐀乙🙂' * 40) for scale in ('day', 'week', 'month')]
    records = [core.Candidate(row.key, row.at, str(i) + row.text, row.periods)
               for i, row in enumerate(records)]
    def cost(row):
        return 2 * len(json.dumps(asdict(row), ensure_ascii=False).encode())
    result = core.select_scales(records, max_items=3, max_bytes=960, measure=cost)
    assert len(result) == 3 and sum(map(cost, result)) <= 960
    original = {row.key: row.text for row in records}
    assert all(row.truncated and row.text.endswith('…')
               and original[row.key].startswith(row.text[:-1]) for row in result)


@pytest.mark.parametrize('char', ['甲', '𐐀'])
def test_complete_only_selection_drops_a_row_one_byte_short(char):
    """签名覆盖整行正文：关掉截断后，差一个字节就整行跳过，绝不裁短。"""
    text = char * 10
    size = len(text.encode())
    record, = [_candidate('edge', 'day', text)]
    exact, = core.select_scales([record], max_items=1, max_bytes=size, truncate=False)
    assert (exact.text, exact.truncated) == (text, False)
    assert core.select_scales([record], max_items=1, max_bytes=size - 1, truncate=False) == ()
    clipped, = core.select_scales([record], max_items=1, max_bytes=size - 1)
    assert clipped.truncated and clipped.text.endswith('…')  # chat 的既有默认不变


def test_complete_only_selection_skips_the_oversized_row_and_keeps_the_healthy_ones():
    records = [_candidate('day-huge', 'day', '巨' * 40, at=NOW + timedelta(minutes=3)),
               _candidate('day-ok', 'day', '当天决定', at=NOW + timedelta(minutes=2)),
               _candidate('week', 'week', '上周决定', at=NOW - timedelta(days=7)),
               _candidate('month', 'month', '上月约定', at=NOW - timedelta(days=30))]
    selected = core.select_scales(records, max_items=4, max_bytes=36, truncate=False)
    assert {row.key for row in selected} == {'day-ok', 'week', 'month'}
    assert {row.text for row in selected} == {'当天决定', '上周决定', '上月约定'}
    assert not any(row.truncated for row in selected)
    # 再少 1 字节：只有真的装不下的那一行让位，其余健康行照旧入选。
    assert {row.key for row in core.select_scales(records, max_items=4, max_bytes=35, truncate=False)} == {
        'week', 'month'}


def test_missing_pointer_and_conflicts_are_not_reinvented():
    records = [_candidate('', 'day', '不应编造指针'), _candidate('clash', 'week', '甲'),
               _candidate('clash', 'month', '乙'), _candidate('a', 'day', '丙', digest='conflict'),
               _candidate('b', 'week', '丁', digest='conflict'), _candidate('ok', 'month', '戊')]
    assert [row.key for row in core.select_scales(records, max_items=5, max_bytes=100)] == ['ok']
    assert core.select_scales([], max_items=3, max_bytes=100) == ()
    assert core.select_scales(records, max_items=3, max_bytes=2) == ()
    assert core.select_scales(records, max_items=0, max_bytes=100) == ()
    assert core.select_scales(records, max_items=3, max_bytes=-1) == ()
    assert core.select_scales([None], max_items=3, max_bytes=10) == ()


def test_local_calendar_crosses_both_year_and_iso_week():
    local = timezone(timedelta(hours=8))
    for start, expected in [('2025-12-31T22:00:00+00:00', ('2026-01-01', '2026-W01', '2026-01')),
                            ('2026-01-04T20:00:00+00:00', ('2026-01-05', '2026-W02', '2026-01'))]:
        moment = datetime.fromisoformat(start)
        assert tuple(key for _, key in core.calendar_periods(moment, local_tz=local)) == expected
        week_start, week_end = core.period_of(moment, 'week', local_tz=local)
        assert week_start.weekday() == 0 and week_end - week_start == timedelta(days=7)
        assert week_start.date() == (date(2025, 12, 29) if expected[1].endswith('01') else date(2026, 1, 5))


def _chat_record(key, scale, text, day):
    return {'id': key, 'scale': scale, 'summary': text, 'period_start': day, 'period_end': day}


def test_chat_render_preserves_single_and_reserves_each_scale():
    rows = [_chat_record(f'd{i}', 'day', f'当天{i}', f'2026-01-{i + 1:02}') for i in range(8)]
    rows.extend([_chat_record('w', 'week', '上周', '2025-12-29'),
                 _chat_record('m', 'month', '上个月', '2025-12-01')])
    assert chat.render_digest_block([]) == ''
    assert chat.render_digest_block(rows[:1]) == chat.WARM_DIGEST_HEADER + '\n- [日] 2026-01-01 当天0'
    block = chat.render_digest_block(rows)
    assert '[日] 2026-01-08 当天7' in block and '[周]' in block and '[月]' in block
    assert block == chat.render_digest_block(reversed(rows))
    assert len(block) <= chat.WARM_DIGEST_CHAR_LIMIT


def test_chat_long_summaries_fit_and_same_text_is_not_repeated():
    records = [_chat_record(scale, scale, char * chat.DIGEST_SUMMARY_CHARS + '…', '2026-01-05')
               for scale, char in zip(('day', 'week', 'month'), '甲乙丙', strict=True)]
    assert chat.render_digest_block(records).count('\n- ') == 3
    for record in records:
        record['summary'] = '同文测试'
    block = chat.render_digest_block(records)
    assert block.count('同文测试') == 1
    assert '[日／周／月]' in block


def test_shared_body_does_not_make_its_old_week_newer_than_the_latest_week():
    items = [_candidate('current', 'day', '重复主题'),
             _candidate('older', 'week', '重复主题', at=NOW - timedelta(days=14)),
             _candidate('latest-week', 'week', '上周新决定', at=NOW - timedelta(days=7))]
    result = core.select_scales(items, max_items=2, max_bytes=100)
    assert [row.key for row in result] == ['current', 'latest-week']


def test_explicit_quota_bounds_fill_and_zero_disables_reservation():
    rows = core.select_scales(_three_scales(40), max_items=6, max_bytes=120,
                             quotas={'day': 2, 'week': 1, 'month': 0})
    assert [row.key for row in rows] == ['d039', 'week', 'd038']


def test_chat_single_legacy_summary_keeps_its_exact_fallback():
    record = {'summary': '旧档    摘录', 'period_start': 'unknown'}
    assert chat.render_digest_block([record]) == chat.WARM_DIGEST_HEADER + '\n- [记] unknown 旧档 摘录'
