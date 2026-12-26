# -*- coding: utf-8 -*-
"""复核补记：重盖时间戳的播放器，"时间戳年龄"抖动本身也会影响冻结判据。

上一批（`PR-REPORT-LYRIC-JITTER-FREEZE-2026-11-01.md`）的判据把"重盖时间戳、位置死住"
这一形态按 **年龄恒定** 来建模（端到端用例里 `_stamp(0.05)` 每拍一样），于是外推后的值
只抖 µs~ms，全部落在 50 ms 下限内侧。真实采样里年龄不是恒定的：播放器按自己的节奏重盖，
我们的 1 Hz 轮询与它没有相位关系，读数落在一个推送间隔内的任意位置。

本文件把两侧都钉住（`_restamp_end_to_end` 走 ``now_playing._read_async`` 真入口）：

| 每拍时间戳年龄的抖动幅度 | 判据 | 用例 |
|---|---|---|
| 恒定 0.05 s / 抖 3~4 ms | 判得出来（3 秒后转本地时钟、对齐解灰、提示一条） | 抖动 < 下限即安全，这是**已覆盖**的带宽 |
| 锯齿 ≥ 50 ms（推送间隔 60 ms 就够） | **判不出来**（已知盲区，见下） | 钉住现状，修好时本条会红 |

盲区的机理：外推是 ``position + (now − stamp)``，年龄每拍在 ``[0, 推送间隔)`` 里取值，
死值经外推后变成幅度≈推送间隔的**锯齿**；判据只看"相对窗口起点的净移动"，锯齿一摆就
够 50 ms ⇒ 每拍都像"真的推进了"⇒ 冻结永不成立。它与 #338 的症状同形（歌词卡住 +
「歌词对齐」置灰 + 零提示），只是成因在**外推**而不是判据本身。

为什么本批不修：正确判据要看**播放器写下的原始 position**（它才是"没动"的那个量），
而 tracker 只拿得到外推后的值 ⇒ 必须在 ``Playback`` 上多交一条基础位置、并给 tracker
一条新的判据维度。这是采样层接口的扩展，而该形态**没有任何远端 issue 证据**
（#338/#417 的实机采样都是"时间戳也冻住"，走 5 秒陈旧闸门那条路），故按"未确认不扩面"
留给下一版；本条用例就是它的登记凭证。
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
)

LINES = tuple(LyricLine(float(step) * 5.0, f"第{step}句") for step in range(30))
DEAD_POSITION = 0.21


@pytest.fixture
def frozen_now(monkeypatch):
    monkeypatch.setattr(np_mod, "_utc_now", lambda: _NOW)
    monkeypatch.setattr(np_mod, "_frozen_logged", set())
    return _NOW


class _AgedSession(_Session):
    """``_Session``＋可控的时间戳年龄（每拍由调用方给，模拟采样相位漂移）。"""

    def __init__(self, *, age: float, position: float = DEAD_POSITION, end: float = 98.149):
        super().__init__(position=position, end=end, stamp=None, app_id="Restamp")
        from datetime import timedelta

        self._stamp = _NOW - timedelta(seconds=age)


def _restamp_end_to_end(monkeypatch, clock, ctrl, *, ages, steps: int = 30):
    """按 1 Hz 打 ``steps`` 拍：位置恒为 0.21，时间戳每拍重盖、年龄按 ``ages`` 循环。"""
    for step in range(1, steps + 1):
        clock.now = 100.0 + step
        playback = _read(monkeypatch, _AgedSession(age=ages[step % len(ages)]))
        assert playback is not None
        ctrl._on_playback_ready(playback)


def _loaded(monkeypatch):
    win, ctrl, clock = _controller(monkeypatch, now=100.0)
    ctrl._tracker.lead = 0.0
    ctrl._primed = True
    first = _read(monkeypatch, _AgedSession(age=0.05))
    ctrl._on_playback_ready(first)
    ctrl._on_lyrics_ready(KEY, Lyrics(lines=LINES))
    assert ctrl._tracker.has_lyrics is True
    return win, ctrl, clock


def test_age_jitter_below_the_floor_is_still_judged_frozen(monkeypatch, frozen_now):
    """年龄抖 3~4 ms（相位微抖）：仍在下限内侧，3 秒后照旧判出冻结。

    这条把"已覆盖的带宽"写死：判据能容忍的年龄抖动必须明显小于 50 ms，
    实机相位微抖是这个量级，不该被误伤成"永远新鲜"。
    """
    win, ctrl, clock = _loaded(monkeypatch)
    _restamp_end_to_end(
        monkeypatch, clock, ctrl, ages=[0.050, 0.053, 0.049, 0.051, 0.052, 0.048]
    )

    assert ctrl._tracker.position_frozen is True
    assert ctrl._tracker.uses_reported_position is False
    assert ctrl.align_available() is True, "判出冻结后手动对齐必须可用"
    assert win.shown[-1] == ("我在唱《情歌》", "第6句"), win.shown[-1]
    assert len(win.alerts) == 1, win.alerts


def test_age_drifting_past_the_floor_stays_unjudged_known_blind_spot(
    monkeypatch, frozen_now
):
    """已知盲区（本批不修）：年龄在 [0, 推送间隔) 里锯齿移动 ⇒ 冻结判不出来。

    钉的是**现状**：`position_frozen` 为 False、`uses_reported_position` 仍 True、
    「歌词对齐」置灰、零提示——与 #338 的症状同形。修好它的做法写在模块 docstring
    里（把播放器写下的**原始 position** 一并交给 tracker 判定）。届时本条会红，
    请连同 `docs/PR-REPORT-LYRIC-PLAYBACK-RATE-2026-11-01.md` 的边界一节一起更新。
    """
    win, ctrl, clock = _loaded(monkeypatch)
    # 推送间隔 1 秒：年龄在 0~0.84 秒之间锯齿移动（1 Hz 轮询与播放器无相位关系）。
    _restamp_end_to_end(
        monkeypatch, clock, ctrl, ages=[0.02, 0.22, 0.42, 0.62, 0.82]
    )

    assert ctrl._tracker.position_frozen is False
    assert ctrl._tracker.uses_reported_position is True
    assert ctrl.align_available() is False, "被判成有真值 ⇒ 纠正入口置灰（#338 同形）"
    assert win.alerts == [], win.alerts
    assert win.shown[-1] == ("我在唱《情歌》", "第0句"), win.shown[-1]
