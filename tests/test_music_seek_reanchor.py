# -*- coding: utf-8 -*-
"""采样层：用户拖动进度条（``Position`` 跳变）后不许被判成"时间轴冻结"。

现场形状（事件驱动型播放器，与 issue #417/#338 同一族）：播放器只在 play / seek
时写下时间轴，此后整个播放过程不再推送。

    t=0.2   pos=12.0  last_updated=t0      ← 起播写入（新鲜）
    t=30    pos=12.0  last_updated=t0      ← 30 秒没推送：``position`` 与时间戳一起冻住
    t=31    pos=60.0  last_updated=t0      ← 用户拖到 1:00，播放器**只写了 Position**

旧实现判"冻结"只看 ``last_updated_time`` 的年龄，于是第三行这条**全新的真值**被判成
冻结：``position=None``，换成一条按"陈旧年龄"外推出来的锚点（``60 + 30 = 90``）。
控制器收到 ``None`` ⇒ 撤销"有真值"、本地时钟从 seek **之前**的位置接着走 ⇒ 用户
拖完进度条，歌词留在原地（而且再也没有东西把它拉回来：播放器不推送）。

修好后的口径（两条证据，各自不可省）：

| 观测 | 时间轴是否刚被写过 | 后果 |
|---|---|---|
| 时间戳年龄 ≤ 5 s | 是（SMTC 语义：``Position`` 是 ``LastUpdatedTime`` 那一刻的位置） | 照旧外推 |
| 时间戳陈旧、但 ``Position`` 变了（≥ 抖动带宽 50 ms） | **是**（冻结的播放器写不出第二个值） | 这一拍就是新值，不外推 |
| 时间戳陈旧、``Position`` 也没动 | 否 | 判冻结（#338 的既有判据，不回归） |
| ``Position`` 只抖 µs~ms | 否（在抖动带宽内） | 判冻结（不把抖动当 seek） |

"重锚"指第二条成立之后的走向：时间轴再次静默超过 5 秒时，锚点必须从**这次 seek
那一刻**起算（``60 + 6``），而不是从那条陈旧时间戳起算（``60 + 36``）。

时钟模型（关键）：SMTC 的时间戳是 UTC、采样用本地单调钟，两者必须由**同一个虚拟
时钟**驱动——伪造"戳老了几十秒"却让真实墙钟只走几毫秒，跨拍记忆会得出与真实采样
完全不同的结论。所以这里同时替换 ``now_playing._utc_now``（时间戳年龄）与
``now_playing._mono_now``（本地单调钟），"时间轴被写下的时刻"由用例显式给出。

全部离线：SMTC 用假会话，控制器只走 ``_on_playback_ready`` / tracker 公开读数，
不起采样线程、不发网络请求。
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from pet.music import now_playing as np_mod
from pet.music.lyric import Lyrics, LyricLine
from tests.test_music_position_gate import (
    KEY,
    _Manager,
    _Session,
    _controller,
    _pb,
)

LINES = tuple(LyricLine(float(step) * 5.0, f"第{step}句") for step in range(30))
APP = "lx-music.exe"
# 虚拟"现在"（UTC）：时间戳 = 这个时刻 − 时间轴已经多久没被写过。
_NOW = datetime(2026, 10, 26, 12, 0, 0, tzinfo=timezone.utc)
# 播放器起播写入时间轴的虚拟单调时刻。
_T0 = 1000.0


@pytest.fixture(autouse=True)
def _fresh_timeline_memory():
    """每个用例从"这个播放器没有历史采样"开始（判定依赖上一拍的原始值）。"""
    np_mod.reset_timeline_memory()
    yield
    np_mod.reset_timeline_memory()


class _Sampler:
    """一台播放器 + 一个虚拟时钟：``written`` 是"时间轴最后一次被写下"的虚拟时刻。

    调用 :meth:`sample` 等于打一拍采样；:meth:`seek` 只改 ``Position``（时间戳不
    重盖，这正是本文件的现场）；:meth:`push` 是正常推送（位置与时间戳一起更新）。
    """

    def __init__(self, monkeypatch, *, end: float = 240.0, app_id: str = APP):
        self.mono = _T0
        self.written = _T0
        self.end = end
        self.app_id = app_id
        monkeypatch.setattr(np_mod, "_utc_now", lambda: _NOW)
        monkeypatch.setattr(np_mod, "_mono_now", lambda: self.mono)
        monkeypatch.setattr(np_mod, "_frozen_logged", set())
        self._monkeypatch = monkeypatch

    # ---------------------------------------------------------------- 时钟

    def advance(self, seconds: float) -> None:
        """时间流逝（播放器什么都没写）。"""
        self.mono += float(seconds)

    # ---------------------------------------------------------------- 采样

    def sample(self, position: float, *, rate: float | None = None):
        age = self.mono - self.written
        session = _session(
            position=position, end=self.end, app_id=self.app_id, rate=rate,
            stamp=_NOW - timedelta(seconds=age),
        )

        class _Cls:
            @staticmethod
            async def request_async():
                return _Manager([session])

        self._monkeypatch.setattr(np_mod, "_import_winrt", lambda: _Cls)
        return asyncio.run(np_mod._read_async(None))

    def seek(self, position: float, *, restamp: bool = False, **kwargs):
        """用户拖动进度条：播放器写下新 ``Position``（默认不重盖时间戳）。"""
        if restamp:
            self.written = self.mono
        return self.sample(position, **kwargs)

    def push(self, position: float, **kwargs):
        """正常推送：位置与时间戳一起更新（QQ 音乐 / Chrome 的形状）。"""
        self.written = self.mono
        return self.sample(position, **kwargs)


def _session(*, position, end, app_id, stamp, rate):
    if rate is None:
        return _Session(position=position, end=end, stamp=stamp, app_id=app_id,
                        title="情歌", artist="梁静茹")
    from tests.test_music_playback_rate import _Info, _Session as _Rateful

    class _InfoWithRate(_Info):
        def __init__(self, status):
            super().__init__(status)
            self.playback_rate = rate

    class _SessionWithRate(_Rateful):
        def get_playback_info(self):
            return _InfoWithRate(self._status)

    return _SessionWithRate(position=position, end=end, stamp=stamp,
                            app_id=app_id, title="情歌", artist="梁静茹")


def _quiet_then_seek(monkeypatch, *, at: float = 60.0, silent: float = 30.0):
    """起播写入一次 → 静默 ``silent`` 秒 → 用户 seek 到 ``at``（时间戳不重盖）。"""
    player = _Sampler(monkeypatch)
    first = player.sample(12.0)
    assert first is not None and first.position == pytest.approx(12.0)
    player.advance(silent)
    quiet = player.sample(12.0)
    assert quiet is not None and quiet.position is None, "静默超过 5 秒：既有判据照旧判冻结"
    player.advance(1.0)
    return player, player.seek(at)


# ------------------------------------------------- 第一半：seek 不是"冻结"


def test_seek_without_a_restamp_is_not_mistaken_for_a_freeze(monkeypatch):
    """主症状：``Position`` 跳变而时间戳没动 ⇒ 位置必须当真值交出去。

    旧的"只看时间戳年龄"判据在这一拍交 ``None``，用户拖到 1:00 却被告知"这个播放器
    不推进播放进度"，歌词停在原地。
    """
    _player, playback = _quiet_then_seek(monkeypatch)

    assert playback is not None
    assert playback.position == pytest.approx(60.0), (
        "刚写下的是 60.0 秒本身：不许丢成 None，也不许按陈旧年龄外推成 90"
    )
    assert playback.position_anchor is None, "位置是真值，不该再给一条猜出来的锚点"
    assert playback.track.duration == pytest.approx(240.0)
    assert playback.track.playing is True


def test_seek_backwards_is_reported_as_the_new_value(monkeypatch):
    """往回拖同样是新值（判据不许只认向前）。"""
    player, _seek = _quiet_then_seek(monkeypatch, at=60.0)
    playback = player.seek(5.0)

    assert playback is not None
    assert playback.position == pytest.approx(5.0)


def test_seek_is_reported_even_when_the_player_gives_no_duration(monkeypatch):
    """同一条判据在没有 ``end_time`` 的播放器上也要成立（与"位置/时长解耦"叠加）。"""
    player, playback = _quiet_then_seek(monkeypatch, at=60.0)
    assert playback is not None and playback.position == pytest.approx(60.0)

    player.end = 0.0
    player.advance(1.0)
    headless = player.seek(61.0, restamp=True)
    assert headless is not None
    assert headless.position == pytest.approx(61.0)
    assert headless.track.duration == 0.0


def test_a_restamped_seek_is_still_extrapolated(monkeypatch):
    """播放器重盖了时间戳的 seek：走时间戳那条路（SMTC 语义），与修复前一致。"""
    player = _Sampler(monkeypatch)
    player.sample(12.0)
    player.advance(30.0)
    player.advance(0.4)
    playback = player.seek(60.0, restamp=True)

    assert playback is not None
    assert playback.position == pytest.approx(60.0, abs=1e-6), "刚写下、戳也刚重盖"


def test_jitter_inside_the_band_is_still_a_freeze(monkeypatch):
    """位置只抖几毫秒（死值 + 微抖）：仍按冻结处理，不把抖动当 seek。"""
    player = _Sampler(monkeypatch)
    player.sample(12.0)
    player.advance(6.0)
    for step, offset in enumerate((0.0, 0.003, -0.002, 0.004, -0.003)):
        player.advance(1.0)
        playback = player.sample(12.0 + offset)
        assert playback is not None
        assert playback.position is None, f"第 {step} 拍把抖动当成了 seek"


def test_a_frozen_player_never_regains_trust_without_moving(monkeypatch):
    """对照组：位置一直不动 ⇒ 一直判冻结（改动不许顺手放行死值）。"""
    player = _Sampler(monkeypatch)
    player.sample(0.21)
    player.advance(6.0)        # 静默满 5 秒以上，闸门才开始判
    for step in range(8):
        player.advance(1.0)
        playback = player.sample(0.21)
        assert playback is not None and playback.position is None, (
            f"第 {step} 拍放行了死值"
        )


def test_a_fresh_timeline_still_extrapolates(monkeypatch):
    """对照组（不回归 #417 的推外修正）：每拍都在推送的播放器照旧外推。"""
    player = _Sampler(monkeypatch)
    player.sample(12.0)
    player.advance(0.6)
    playback = player.push(13.0)

    assert playback is not None
    assert playback.position == pytest.approx(13.0), "刚推送 ⇒ 这一拍的值就是真值"


def test_push_lag_is_still_corrected(monkeypatch):
    """对照组：推送后过了 0.4 秒才采到，仍按 SMTC 语义外推（13.0 + 0.4）。"""
    player = _Sampler(monkeypatch)
    player.sample(12.0)
    player.push(13.0)          # 播放器在 mono=T0+? 写下 13.0（时间戳同步）
    player.advance(0.4)
    # 这一拍读到的是同一条时间线（值没再变），时间戳年龄 0.4 秒。
    playback = player.sample(13.0)

    assert playback is not None
    assert playback.position == pytest.approx(13.4, abs=1e-6)


def test_a_qq_chrome_style_player_never_drops_out(monkeypatch):
    """不回归主路径：QQ 音乐 / Chrome 形状（每拍位置与时间戳一起走）30 拍零掉线。"""
    player = _Sampler(monkeypatch)
    for step in range(30):
        if step:
            player.advance(1.0)
        pushed = step + 0.5
        playback = player.push(pushed)
        assert playback is not None
        assert playback.position == pytest.approx(pushed), f"第 {step} 拍位置被改写"
        assert playback.position_anchor is None
        assert playback.track.duration == pytest.approx(240.0)
    assert np_mod._frozen_logged == set(), "正常播放器一次都不该被判冻结"


def test_a_qq_chrome_style_player_never_drops_out_at_two_x(monkeypatch):
    """同一条主路径在 2 倍速下也不回归（每拍推进 2 秒位置）。"""
    player = _Sampler(monkeypatch)
    position = 0.0
    for step in range(20):
        if step:
            position += 2.0
            player.advance(1.0)
        playback = player.push(position, rate=2.0)
        assert playback is not None
        assert playback.position == pytest.approx(position), f"第 {step} 拍位置被改写"
        assert playback.playback_rate == pytest.approx(2.0)
    assert np_mod._frozen_logged == set()


def test_a_future_stamp_is_treated_as_just_written(monkeypatch):
    """时间戳落在未来（播放器时钟偏了）：按"就是现在"算，不许让时间轴永远新鲜。

    负年龄在旧判据里也是"放行"（``age <= 5``），所以位置照旧交出去——但它是**真值**
    还是**死值**不能由一条未来时间戳决定：这里钉住"按刚写过处理"（不外推、不判冻结、
    不给锚点），以及"那条未来时刻不许把记忆顶死"（下一拍还能正常判冻结）。
    """
    player = _Sampler(monkeypatch)
    player.written = player.mono + 3600.0        # 时间戳比现在晚一小时
    playback = player.sample(12.0)

    assert playback is not None
    assert playback.position == pytest.approx(12.0), "不外推"
    assert playback.position_anchor is None

    player.written = player.mono - 60.0           # 时钟回到正常，时间轴也真的老了
    player.advance(7.0)
    stale = player.sample(12.0)
    assert stale is not None and stale.position is None, "记忆没被未来的时间戳顶住"


# --------------------------------------------- 第二半：seek 之后的重锚


def test_anchor_after_a_seek_counts_from_the_seek(monkeypatch):
    """seek 之后再次静默：锚点从 seek 那一刻起算（60 + 6），不是陈旧戳（60 + 36）。"""
    player, _seek = _quiet_then_seek(monkeypatch, at=60.0)
    player.advance(6.0)
    quiet_again = player.sample(60.0)

    assert quiet_again is not None
    assert quiet_again.position is None, "又静默 6 秒：位置回到「不可信」"
    assert quiet_again.position_anchor == pytest.approx(66.0, abs=1e-6), (
        "锚点必须从这次 seek 起算；按那条陈旧时间戳算会得到 96 秒，整首错位"
    )


def test_anchor_after_a_seek_scales_by_playback_rate(monkeypatch):
    """重锚同样按倍速：2 倍速下 seek 之后 6 秒墙钟走了 12 秒播放时间。"""
    player = _Sampler(monkeypatch)
    player.sample(12.0, rate=2.0)
    player.advance(30.0)
    seek = player.seek(60.0, rate=2.0)
    assert seek is not None and seek.position == pytest.approx(60.0)
    assert seek.playback_rate == pytest.approx(2.0)

    player.advance(6.0)
    quiet_again = player.sample(60.0, rate=2.0)
    assert quiet_again is not None
    assert quiet_again.position_anchor == pytest.approx(60.0 + 6.0 * 2.0, abs=1e-6)


def test_anchor_out_of_the_track_is_still_dropped_after_a_seek(monkeypatch):
    """重锚也要过越界判据：推出来越过曲尾的锚点照旧丢掉（不猜）。"""
    player = _Sampler(monkeypatch, end=100.0)
    player.sample(12.0)
    player.advance(30.0)
    player.seek(95.0)
    player.advance(6.0)
    quiet_again = player.sample(95.0)

    assert quiet_again is not None
    assert quiet_again.position is None
    assert quiet_again.position_anchor is None, "95 + 6 越过 100 秒的曲长 ⇒ 丢掉"


# ------------------------------------------------- 端到端：拖完进度条歌词跟上


def _loaded(monkeypatch, position: float, *, now: float = 100.0):
    win, ctrl, clock = _controller(monkeypatch, now)
    ctrl._on_playback_ready(_pb(position, updated_at=clock.now))
    ctrl._on_lyrics_ready(KEY, Lyrics(lines=LINES))
    assert ctrl._tracker.has_lyrics is True
    return win, ctrl, clock


def test_seek_moves_the_lyrics_end_to_end(monkeypatch):
    """真值贯穿采样层 → 控制器：seek 之后歌词跳到 60 秒那一句，且重新"有真值"。"""
    win, ctrl, clock = _loaded(monkeypatch, 12.0)
    assert win.shown[-1] == ("我在唱《情歌》", "第2句"), win.shown[-1]

    player = _Sampler(monkeypatch)
    player.sample(12.0)
    player.advance(30.0)
    clock.now = 130.0
    ctrl._on_playback_ready(player.sample(12.0))
    assert ctrl.align_available() is True, "冻结后手动对齐必须重新可用"

    player.advance(1.0)
    clock.now = 131.0
    ctrl._on_playback_ready(player.seek(60.0))

    assert ctrl._tracker.index == 12, (
        f"60 秒应落在第12句（每 5 秒一句），实际 {ctrl._tracker.index}"
    )
    assert ctrl.align_available() is False, "seek 给回了真值，手动对齐应重新让路"
    assert win.alerts == [], win.alerts


def test_seek_after_a_freeze_does_not_leave_the_lyrics_behind(monkeypatch):
    """旧实现的用户可见形态：拖到 1:00 之后歌词仍在原地不动。"""
    win, ctrl, clock = _loaded(monkeypatch, 12.0)

    player = _Sampler(monkeypatch)
    player.sample(12.0)
    player.advance(30.0)
    clock.now = 130.0
    ctrl._on_playback_ready(player.sample(12.0))

    for step in range(1, 6):
        clock.now = 130.0 + step
        player.advance(1.0)
        ctrl._on_playback_ready(player.seek(60.0))

    lyrics = [text for _sub, text in win.shown]
    assert "第12句" in lyrics, f"拖完进度条歌词没跟上：{lyrics[-6:]}"
