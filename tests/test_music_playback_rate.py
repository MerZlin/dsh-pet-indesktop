# -*- coding: utf-8 -*-
"""播放速率（SMTC ``PlaybackRate``）：非 1 倍速时位置推算必须按速率缩放。

issue #417 的原文把它写成修法的一部分：

    current = position + (now - lastUpdatedTime) * playbackRate   # Playing 时

而 Windows 的 ``GlobalSystemMediaTransportControlsSessionPlaybackInfo`` 确实有
``playback_rate`` 字段（本机实测：``python -c "from winrt... import
...PlaybackInfo as P; print([n for n in dir(P) if not n.startswith('_')])"`` 里有
``playback_rate``），不是猜的 API。

修复前整条链路都按 1.0 假设走，于是非 1 倍速下三处都偏：

| 位置 | 1.5 倍速下的实际偏差 | 用户看到 |
|---|---|---|
| ``_extrapolate``（新鲜时间轴外推） | (rate−1)×delta，delta 是推送间隔 | 最多一句的滞后/超前 |
| ``_stale_anchor``（事件驱动型播放器的锚点，issue #417/#338） | (rate−1)×age，age 可达几分钟 | 从第一句起就整首错位 |
| ``LyricTracker`` 的本地时钟推算（不报进度 / 判出冻结之后） | 每秒差 (rate−1) 秒，越走越偏 | 歌词越唱越落后，整首对不上 |

三条都是**同一条真值**（采样层已经读到的速率）没被用上，所以本文件按这三层分别钉：
采样层（``_read_async`` 真入口）、tracker（公开读数）、控制器（``_on_playback_ready``
与 ``_on_lyrics_ready`` 两个真入口）。

**脏值一律回 1.0**：读不到、``None``、0、负数、``NaN``、非数字 —— 播放器把字段填坏
不许让歌词去猜，也不许把位置算成负的或无穷。全部离线：SMTC 用假会话，网络不碰。
"""
from __future__ import annotations

import math

import pytest

from pet.music import now_playing as np_mod
from pet.music.lyric import Lyrics, LyricLine
from pet.music.lyric_controller import LyricTracker
from pet.music.now_playing import Playback, Track
from tests.test_music_position_gate import (
    KEY,
    _Info,
    _NOW,
    _controller,
    _read,
    _Session,
    _stamp,
)

# 每 5 秒一句：位置 ÷ 5 就是句号，断言里能直接读出"此刻应该唱到第几秒"。
LINES = tuple(LyricLine(float(step) * 5.0, f"第{step}句") for step in range(30))


@pytest.fixture
def frozen_now(monkeypatch):
    """把 SMTC 时间戳的"现在"钉住，并清掉"只警告一次"的去重表。"""
    monkeypatch.setattr(np_mod, "_utc_now", lambda: _NOW)
    monkeypatch.setattr(np_mod, "_frozen_logged", set())
    return _NOW


def _pb_rate(position, rate, *, playing=True, updated_at=100.0):
    """带速率的采样结果（``Playback`` 生产者是采样层，这里逐字段复刻）。"""
    return Playback(
        track=Track(title="情歌", artist="梁静茹", playing=playing),
        position=position,
        updated_at=updated_at,
        playback_rate=rate,
    )


def _session_with_rate(rate, **kwargs):
    """同 ``_Session`` 形状，但 ``PlaybackInfo`` 多一个 ``playback_rate``。"""

    class _InfoWithRate(_Info):
        def __init__(self, status):
            super().__init__(status)
            self.playback_rate = rate

    class _SessionWithRate(_Session):
        def get_playback_info(self):
            return _InfoWithRate(self._status)

    return _SessionWithRate(**kwargs)


# ------------------------------------------------------- 采样层：外推与锚点


def test_missing_rate_field_keeps_the_old_one_x_behaviour(monkeypatch, frozen_now):
    """没有 ``playback_rate`` 字段（旧播放器 / 测试替身）：按 1.0，行为与修复前逐位一致。"""
    playback = _read(
        monkeypatch, _Session(position=0.21, end=98.149, stamp=_stamp(0.4))
    )

    assert playback is not None
    assert playback.playback_rate == 1.0
    assert playback.position == pytest.approx(0.61, abs=1e-6), "0.21 + 0.4×1"


def test_fresh_timeline_extrapolates_by_playback_rate(monkeypatch, frozen_now):
    """2.0 倍速：0.4 秒的推送间隔里位置走了 0.8 秒，不是 0.4 秒。"""
    playback = _read(
        monkeypatch,
        _session_with_rate(2.0, position=0.21, end=98.149, stamp=_stamp(0.4)),
    )

    assert playback is not None
    assert playback.playback_rate == pytest.approx(2.0)
    assert playback.position == pytest.approx(1.01, abs=1e-6), "0.21 + 0.4×2"


def test_stale_anchor_scales_by_playback_rate(monkeypatch, frozen_now):
    """事件驱动型播放器（#417）的锚点：时间轴停在 40 秒前，1.5 倍速要推到 60 秒后。"""
    playback = _read(
        monkeypatch,
        _session_with_rate(1.5, position=0.21, end=200.0, stamp=_stamp(40.0)),
    )

    assert playback is not None
    assert playback.position is None, "时间轴仍是冻结的：位置不许冒充真值"
    assert playback.position_anchor == pytest.approx(0.21 + 40.0 * 1.5, abs=1e-6)


def test_stale_anchor_is_still_dropped_when_the_timeline_outlives_the_track(
    monkeypatch, frozen_now
):
    """"这条时间线不属于当前这首"的判据是**墙钟**年龄，不随速率缩放。"""
    playback = _read(
        monkeypatch,
        _session_with_rate(2.0, position=0.21, end=98.149, stamp=_stamp(120.0)),
    )

    assert playback is not None
    assert playback.position_anchor is None, "时间轴比整首歌还老 ⇒ 丢弃锚点"


@pytest.mark.parametrize("dirty", [None, 0.0, -1.0, float("nan"), float("inf"), "快"])
def test_dirty_playback_rate_falls_back_to_one(monkeypatch, frozen_now, dirty):
    """字段填坏（0 / 负数 / NaN / inf / 非数字）一律按 1.0，不许把位置算成负或无穷。"""
    playback = _read(
        monkeypatch,
        _session_with_rate(dirty, position=0.21, end=98.149, stamp=_stamp(0.4)),
    )

    assert playback is not None
    assert playback.playback_rate == 1.0
    assert playback.position == pytest.approx(0.61, abs=1e-6)


# ------------------------------------------------- tracker：本地时钟按速率走


def test_local_estimate_advances_at_the_playback_rate():
    """2.0 倍速下判出冻结：本地时钟每秒走 2 秒，而不是 1 秒。"""
    tracker = LyricTracker()
    tracker.lead = 0.0
    tracker.load(list(LINES), now=100.0, position=10.0, reported=True)
    tracker.set_rate(2.0, now=100.0)

    # 3 秒窗口内上报值一动不动 → 判冻结（既有判据，不因速率改变）。判出冻结的
    # 那一拍返回的就是按倍速推算的位置：起点被挪到窗口起点 100.0，10 + 3×2。
    assert tracker.position(103.0, reported=10.0) == pytest.approx(16.0, abs=0.05)
    assert tracker.position_frozen is True

    assert tracker.position(110.0) == pytest.approx(30.0, abs=0.05)


def test_rate_change_does_not_jump_the_estimate():
    """播放中途改倍速：位置必须连续（按改速那一刻重新起算），不许瞬间跳。"""
    tracker = LyricTracker()
    tracker.lead = 0.0
    tracker.load(list(LINES), now=100.0, position=10.0, reported=True)
    tracker.set_rate(2.0, now=100.0)
    tracker.position(103.0, reported=10.0)          # 判冻结，本地时钟起算
    before = tracker.position(105.0)
    assert before == pytest.approx(20.0, abs=0.05)

    tracker.set_rate(1.0, now=105.0)
    assert tracker.position(105.0) == pytest.approx(before, abs=0.01), "换速那一刻不许跳"
    assert tracker.position(106.0) == pytest.approx(before + 1.0, abs=0.01)


def test_reset_restores_one_x():
    """关掉歌词/切歌前复位：速率回到 1.0，不把上一首的倍速带到下一首。"""
    tracker = LyricTracker()
    tracker.lead = 0.0
    tracker.set_rate(2.0, now=100.0)
    tracker.reset()
    tracker.load(list(LINES), now=100.0, position=0.0, reported=False)
    assert tracker.position(110.0) == pytest.approx(10.0)


# ------------------------------------------------- 控制器：两个真入口的整链


def _loaded(monkeypatch, playback, *, lines=LINES):
    win, ctrl, clock = _controller(monkeypatch, now=100.0)
    ctrl._tracker.lead = 0.0
    ctrl._on_playback_ready(playback)
    ctrl._on_lyrics_ready(KEY, Lyrics(lines=lines))
    assert ctrl._tracker.has_lyrics is True
    return win, ctrl, clock


def test_frozen_soda_at_double_speed_advances_lyrics_twice_as_fast(
    monkeypatch, frozen_now
):
    """汽水音乐形状（#338）× 2 倍速：判出冻结后歌词按 2× 走，不是 1×。

    修复前这条链的第二段（tracker 本地时钟）写死 1×，2 倍速用户看到的歌词会以
    每秒 1 秒的速度前进，越唱越落后——正是"冻结改成本地估算"这一档的残留偏差。
    """
    win, ctrl, clock = _loaded(
        monkeypatch, _pb_rate(0.0, 2.0), lines=LINES
    )
    assert win.shown[-1] == ("我在唱《情歌》", "第0句"), win.shown[-1]

    # 30 拍、每拍 1 秒墙钟，播放器一步没走（汽水形状）。
    for step in range(1, 31):
        clock.now = 100.0 + step
        ctrl._on_playback_ready(
            _pb_rate(0.0, 2.0, updated_at=clock.now)
        )

    assert ctrl._tracker.position_frozen is True
    shown = [text for _sub, text in win.shown]
    # 30 秒墙钟 × 2 = 60 秒播放位置 → 第 12 句（60 ÷ 5）。
    assert win.shown[-1] == ("我在唱《情歌》", "第12句"), shown[-4:]


def test_lyrics_ready_estimate_scales_with_rate(monkeypatch):
    """取词耗时也是播放时间：1.5 倍速下 10 秒取词 = 15 秒进度（不许按 10 秒算）。"""
    win, ctrl, clock = _controller(monkeypatch, now=100.0)
    ctrl._tracker.lead = 0.0
    ctrl._on_playback_ready(_pb_rate(None, 1.5))
    assert ctrl._current_key == KEY

    clock.now = 110.0                      # 取词花了 10 秒墙钟
    ctrl._on_lyrics_ready(KEY, Lyrics(lines=LINES))

    assert win.shown[-1] == ("我在唱《情歌》", "第3句"), win.shown[-1]  # 15 ÷ 5 = 3


def test_no_rate_field_in_the_playback_object_is_one_x(monkeypatch, frozen_now):
    """控制器侧的兜底：``Playback`` 没带速率（foobar 标题源 / 测试替身）按 1.0。"""
    playback = Playback(
        track=Track(title="情歌", artist="梁静茹", playing=True),
        position=0.0,
        updated_at=100.0,
    )
    assert math.isclose(np_mod.read_playback_rate(None), 1.0)
    win, ctrl, clock = _loaded(monkeypatch, playback, lines=LINES)

    for step in range(1, 8):
        clock.now = 100.0 + step
        ctrl._on_playback_ready(
            Playback(
                track=Track(title="情歌", artist="梁静茹", playing=True),
                position=0.0,
                updated_at=clock.now,
            )
        )
    assert win.shown[-1] == ("我在唱《情歌》", "第1句"), win.shown[-1]  # 7 秒墙钟 ÷ 5
