# -*- coding: utf-8 -*-
"""采样层：播放器只报 ``position``、不报时长（``end_time == 0``）时不许丢掉位置。

旧实现用一个 ``has_timeline = end_time > 0.01`` 同时回答两个不同的问题：

- **有没有总时长**（``Track.duration``，供取词候选打分与锚点越界判据看）；
- **有没有播放位置**（``Playback.position``，供歌词跟拍）。

两者在 SMTC 里是独立的字段：``end_time`` 是曲目长度，``position`` 是当前进度。
把后者绑在前者上，于是**报位置不报时长**的播放器（网络电台、只填 position 的
轻量播放器、以及某些把 end_time 填 0 的本地播放器）被判成"不上报进度"：
``position`` 交成 ``None`` ⇒ 歌词改按本地时钟估算、「歌词对齐」整组解灰、而
明明每一拍都读到一个在前进的真实位置。

本文件钉住修好后的口径：

| 采样形状 | ``position`` | ``Track.duration`` |
|---|---|---|
| ``end_time>0``（QQ 音乐 / Chrome） | 真实值（照旧，含外推） | 真实值 |
| ``position>0``、``end_time==0`` | **真实值**（本文件新增） | ``0.0``（如实：不知道） |
| ``position==0``、``end_time==0``（网易云） | ``None``（照旧，不回归） | ``0.0`` |
| ``position>0``、``end_time==0``、时间戳 давно 陈旧 | ``None``（新鲜度闸门照旧生效） | ``0.0`` |

全部离线：SMTC 用假会话，网络不碰，不起采样线程。
"""
from __future__ import annotations

import pytest

from pet.music import now_playing as np_mod
from pet.music.lyric import Lyrics, LyricLine
from tests.test_music_position_gate import (
    KEY,
    _NOW,
    _Session,
    _controller,
    _read,
    _stamp,
)

LINES = tuple(LyricLine(float(step) * 5.0, f"第{step}句") for step in range(30))


@pytest.fixture
def frozen_now(monkeypatch):
    monkeypatch.setattr(np_mod, "_utc_now", lambda: _NOW)
    monkeypatch.setattr(np_mod, "_frozen_logged", set())
    return _NOW


# --------------------------------------------------- 采样层：位置与时长解耦


def test_position_is_reported_even_without_a_duration(monkeypatch, frozen_now):
    """``position`` 有值、``end_time`` 为 0：位置是真值，时长如实报 0。"""
    playback = _read(
        monkeypatch, _Session(position=61.5, end=0.0, stamp=_stamp(0.4))
    )

    assert playback is not None
    assert playback.position == pytest.approx(61.9, abs=1e-6), "61.5 + 0.4（照旧外推）"
    assert playback.track.duration == 0.0, "不知道有多长就报 0，不许编一个时长"


def test_position_without_duration_survives_an_invalid_stamp(monkeypatch, frozen_now):
    """时间戳是 1601 纪元（很多轻量播放器不填）：位置照常交出去。"""
    playback = _read(monkeypatch, _Session(position=61.5, end=0.0, stamp=None))

    assert playback is not None
    assert playback.position == pytest.approx(61.5)
    assert playback.track.duration == 0.0


def test_zero_position_and_zero_duration_is_still_no_progress(monkeypatch, frozen_now):
    """网易云实测形状（position / end_time 恒 0）不回归：仍然判"无进度"。"""
    playback = _read(monkeypatch, _Session(position=0.0, end=0.0, stamp=_stamp(180.0)))

    assert playback is not None
    assert playback.position is None, "0 秒不是进度，是「这个播放器不报进度」"
    assert playback.track.duration == 0.0


def test_frozen_position_without_duration_is_still_dropped(monkeypatch, frozen_now):
    """没有时长不代表闸门失效：时间戳陈旧且位置不动，照样判冻结。"""
    playback = _read(
        monkeypatch, _Session(position=61.5, end=0.0, stamp=_stamp(180.0))
    )

    assert playback is not None
    assert playback.position is None, "冻结判据与「有没有时长」无关"
    assert playback.track.duration == 0.0


def test_zero_position_with_a_real_duration_keeps_working(monkeypatch, frozen_now):
    """``end_time`` 正常、``position`` 恰为 0（刚起播）：位置 0 是真值，不是"没有"。"""
    playback = _read(monkeypatch, _Session(position=0.0, end=200.0, stamp=_stamp(0.4)))

    assert playback is not None
    assert playback.position == pytest.approx(0.4, abs=1e-6)
    assert playback.track.duration == pytest.approx(200.0)


# ----------------------------------------------- 控制器：无时长也跟得上真实进度


def _loaded_without_duration(monkeypatch, position: float, *, now: float = 100.0):
    win, ctrl, clock = _controller(monkeypatch, now)
    ctrl._on_playback_ready(_no_duration_pb(position, updated_at=clock.now))
    ctrl._on_lyrics_ready(KEY, Lyrics(lines=LINES))
    assert ctrl._tracker.has_lyrics is True
    return win, ctrl, clock


def _no_duration_pb(position, *, playing=True, updated_at=100.0):
    from pet.music.now_playing import Playback, Track

    return Playback(
        track=Track(title="情歌", artist="梁静茹", playing=playing, duration=0.0),
        position=position,
        updated_at=updated_at,
    )


def test_controller_follows_reported_position_without_a_duration(monkeypatch):
    """端到端：只报位置的播放器，歌词照样按真实进度推进、手动对齐保持置灰。"""
    win, ctrl, clock = _loaded_without_duration(monkeypatch, 11.0)
    assert win.shown[-1] == ("我在唱《情歌》", "第2句"), win.shown[-1]
    assert ctrl.align_available() is False, "有真值 ⇒ 手动对齐让路"

    clock.now = 111.0
    ctrl._on_playback_ready(_no_duration_pb(16.0, updated_at=clock.now))
    assert win.shown[-1] == ("我在唱《情歌》", "第3句"), win.shown[-1]

    clock.now = 121.0
    ctrl._on_playback_ready(_no_duration_pb(26.0, updated_at=clock.now))
    assert win.shown[-1] == ("我在唱《情歌》", "第5句"), win.shown[-1]
    assert win.alerts == [], win.alerts


def test_sampler_to_controller_without_a_duration(monkeypatch, frozen_now):
    """整条链：采样层（end_time=0）→ 控制器 → 气泡，位置来自真实字段而不是估算。

    这是缺陷 A 的用户可见验收：修复前 `_read_async` 交 `None`，控制器只能从"检测到
    这首歌的时刻"当作第 0 秒往下估算，于是开着歌词时歌已经唱到 1:01 却从第一句开始。
    """
    win, ctrl, clock = _controller(monkeypatch, 61.0)
    first = _read(monkeypatch, _Session(position=61.5, end=0.0, stamp=_stamp(0.4)))
    assert first is not None and first.position is not None
    ctrl._on_playback_ready(first)
    ctrl._on_lyrics_ready(KEY, Lyrics(lines=LINES))

    assert ctrl._tracker.has_lyrics is True
    assert ctrl._tracker.uses_reported_position is True, "位置是真的，不是估算"
    assert ctrl.align_available() is False
    assert win.shown[-1] == ("我在唱《情歌》", "第12句"), win.shown[-1]
    assert win.alerts == [], win.alerts
