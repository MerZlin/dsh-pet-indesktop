# -*- coding: utf-8 -*-
"""issue #338 回归：播放位置不再前进时，歌词必须按真实进度推进或如实降级。

汽水音乐（Soda Music 3.7.0）在 SMTC 里**上报了** end_time 与 position，却把
position 和 last_updated_time 一起冻结在起播那一刻（issue 实机采样）：

    sample 1: pos=0.245 end=222.305  last_updated=几分钟前
    sample 2: pos=0.245 end=222.305   ← 3 秒后，delta = +0.000s

旧实现只看 end_time 有没有值就判定"有真进度"，于是每拍都拿到 0.245，
歌词永远停在第一句，而「歌词对齐」因为"有真值"被整组置灰。

本文件钉死三种状态（验收口径）：

1. 位置正常前进 → 歌词逐句推进；
2. 位置冻结 → 判出"没有可信进度"，改按本地时钟推进，并把"已改为估算 + 去用
   歌词对齐"如实说给用户（断言具体文案，不是"看起来对"）；
3. 位置回跳 → 歌词回到对应那句，不许赖在旧句上。

全部用例离线：SMTC 用假会话（形状取自 issue 的实机采样），网络不碰。
"""
from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timedelta, timezone

import pytest
from PySide6.QtCore import QObject

from pet.music import now_playing as np_mod
from pet.music.lyric import Lyrics, LyricLine
from pet.music.lyric_controller import LyricTracker
from pet.music.now_playing import Playback, Track

# MediaPlaybackStatus: 4 = PLAYING, 5 = Paused
PLAYING = 4
PAUSED = 5

# 固定"现在"，让时间戳年龄可控（真实时间会让阈值边界抖动）。
_NOW = datetime(2026, 10, 26, 12, 0, 0, tzinfo=timezone.utc)

_EPOCH_ZERO = datetime(1601, 1, 1, tzinfo=timezone.utc)

# issue #338 缓存的歌词形状（credits 已被 #331 滤掉，正文从 0.2s 起）。
SODA_LINES = (
    LyricLine(0.0, "作词：陈没"),
    LyricLine(5.0, "时光是琥珀"),
    LyricLine(10.0, "泪一滴滴被反锁"),
    LyricLine(15.0, "情书再不朽"),
)


# ---------------------------------------------------------------- SMTC 假会话


class _Sec:
    """timeline 的时间字段（真实实现是 datetime.timedelta）。"""

    def __init__(self, value: float):
        self._value = value

    def total_seconds(self) -> float:
        return self._value


class _Timeline:
    def __init__(self, position: float, end: float, stamp):
        self.position = _Sec(position)
        self.end_time = _Sec(end)
        self.last_updated_time = stamp


class _Info:
    def __init__(self, status: int):
        self.playback_status = status


class _Props:
    def __init__(self, title: str, artist: str):
        self.title = title
        self.artist = artist
        self.album_title = ""


class _Session:
    """汽水音乐形状：有 end_time、有 position，position 与时间戳一起冻住。"""

    def __init__(
        self, *, position: float = 0.21, end: float = 98.149, stamp,
        status: int = PLAYING, app_id: str = "SodaMusic",
        title: str = "情歌", artist: str = "梁静茹",
    ):
        self.source_app_user_model_id = app_id
        self._position = position
        self._end = end
        self._stamp = stamp
        self._status = status
        self._title = title
        self._artist = artist

    def get_playback_info(self):
        return _Info(self._status)

    def get_timeline_properties(self):
        return _Timeline(self._position, self._end, self._stamp)

    async def try_get_media_properties_async(self):
        return _Props(self._title, self._artist)


class _Manager:
    def __init__(self, sessions):
        self._sessions = list(sessions)

    def get_sessions(self):
        return list(self._sessions)


def _read(monkeypatch, *sessions):
    """走生产入口 ``_read_async``（只替换 winrt 的 manager）。

    每次都从"这个播放器没有历史采样"开始：跨拍的时间轴记忆（判定"位置刚被重写"
    要靠它）在用例之间串台的话，上一支用例的伪造样本会决定下一支的结论。需要跨拍
    记忆的用例（seek 重锚）自己连续调 ``_read_async``，见
    ``tests/test_music_seek_reanchor.py``。
    """
    np_mod.reset_timeline_memory()

    class _Cls:
        @staticmethod
        async def request_async():
            return _Manager(sessions)

    monkeypatch.setattr(np_mod, "_import_winrt", lambda: _Cls)
    return asyncio.run(np_mod._read_async(None))


@pytest.fixture
def frozen_now(monkeypatch):
    """把 SMTC 时间戳的"现在"钉在 _NOW，并清掉"只警告一次"的去重表。"""
    monkeypatch.setattr(np_mod, "_utc_now", lambda: _NOW)
    monkeypatch.setattr(np_mod, "_frozen_logged", set())
    return _NOW


def _stamp(age_seconds: float) -> datetime:
    return _NOW - timedelta(seconds=age_seconds)


# ------------------------------------------------------- 采样层：新鲜度闸门


def test_frozen_timeline_yields_no_position(monkeypatch, frozen_now):
    """issue #338 主症状：position 冻在起播值 → 不许当成真进度交出去。

    断言的是**具体输出**：``position is None``（而不是"看起来合理"）。
    """
    soda = _Session(position=0.21, end=98.149, stamp=_stamp(180.0))
    playback = _read(monkeypatch, soda)

    assert playback is not None
    assert playback.position is None, "冻结的时间轴不能当真值：0.21 会被当成真进度"
    assert playback.track.duration == pytest.approx(98.149), "总时长是真的，照常上报"
    assert playback.track.playing is True
    assert playback.app_id == "SodaMusic"


def test_frozen_timeline_warns_once_per_app_id(monkeypatch, frozen_now, caplog):
    """每个播放器只警告一次，且警告里带实数（便于以后排查）。"""
    soda = _Session(position=0.21, end=98.149, stamp=_stamp(180.0))
    with caplog.at_level(logging.WARNING, logger="pet.music.now_playing"):
        _read(monkeypatch, soda)
        _read(monkeypatch, soda)
        _read(monkeypatch, _Session(app_id="cloudmusic.exe", position=0.3,
                                    end=90.0, stamp=_stamp(120.0)))

    records = [r for r in caplog.records if "不推进播放进度" in r.getMessage()]
    assert len(records) == 2, [r.getMessage() for r in caplog.records]
    first = records[0].getMessage()
    assert "0.21" in first and "180.0" in first, first
    assert "SodaMusic" in first, first


def test_paused_frozen_timeline_keeps_position(monkeypatch, frozen_now):
    """暂停时位置本来就该冻结：闸门只在播放中生效，不许误伤暂停场景。"""
    soda = _Session(position=0.21, end=98.149, stamp=_stamp(180.0), status=PAUSED)
    playback = _read(monkeypatch, soda)

    assert playback is not None
    assert playback.position == pytest.approx(0.21)
    assert playback.track.playing is False


def test_fresh_timeline_keeps_extrapolated_position(monkeypatch, frozen_now):
    """新鲜时间轴（0.4 秒前）照旧走外推：0.21 + 0.4 = 0.61。"""
    soda = _Session(position=0.21, end=98.149, stamp=_stamp(0.4))
    playback = _read(monkeypatch, soda)

    assert playback is not None
    assert playback.position == pytest.approx(0.61, abs=1e-6)


def test_gate_threshold_boundary(monkeypatch, frozen_now):
    """阈值 5 秒：4.9 秒还算新鲜（照常外推），5.2 秒判为冻结（交出 None）。"""
    fresh = _read(monkeypatch, _Session(position=0.21, end=98.149, stamp=_stamp(4.9)))
    assert fresh is not None
    assert fresh.position == pytest.approx(5.11, abs=1e-6)

    stale = _read(monkeypatch, _Session(position=0.21, end=98.149, stamp=_stamp(5.2)))
    assert stale is not None
    assert stale.position is None


def test_invalid_or_missing_stamp_keeps_position(monkeypatch, frozen_now):
    """时间戳读不到/是 1601 纪元时无从判断新鲜度 → 放行（保持旧行为）。"""
    no_stamp = _read(monkeypatch, _Session(position=42.0, end=200.0, stamp=None))
    epoch_stamp = _read(
        monkeypatch, _Session(position=42.0, end=200.0, stamp=_EPOCH_ZERO)
    )
    assert no_stamp is not None and no_stamp.position == pytest.approx(42.0)
    assert epoch_stamp is not None and epoch_stamp.position == pytest.approx(42.0)


# ------------------------------------------------ 控制器替身（Qt 只在 QObject）


class _Clock:
    """可控时钟（替换 lyric_controller 模块里的 time）。"""

    def __init__(self, now: float):
        self.now = now

    def monotonic(self) -> float:
        return self.now

    def __getattr__(self, name):
        return getattr(time, name)


class _Win(QObject):
    """最小窗口替身：气泡 + 提醒两个 seam，其余属性给安全默认。"""

    _alert_current = None
    _sticky_bubble_active = False
    _speech_bubble = None

    def __init__(self):
        super().__init__()
        self.shown: list[tuple[str, str]] = []
        self.alerts: list[dict] = []

    def show_bubble(self, text, duration_ms=3200, subtitle=None, **kw):
        self.shown.append((subtitle or "", text))

    def hold_bubble(self, seconds=0.0):
        pass

    def show_alert(self, text, **kw):
        self.alerts.append({"text": text, **kw})

    def set_instrumental_playing(self, on):
        pass

    def isVisible(self):
        return True


KEY = ("情歌", "梁静茹")


def _pb(position, *, playing=True, updated_at=100.0):
    return Playback(
        track=Track(title="情歌", artist="梁静茹", playing=playing),
        position=position,
        updated_at=updated_at,
    )


def _controller(monkeypatch, now: float = 100.0):
    import pet.music.lyric_controller as mod

    clock = _Clock(now)
    monkeypatch.setattr(mod, "time", clock)
    win = _Win()
    ctrl = mod.MusicLyricController(win)
    monkeypatch.setattr(ctrl, "_fetch_worker", lambda *a, **k: None)
    ctrl._primed = True          # 已过首次边界：不弹"开启时已在播"的一次性提示
    ctrl._tracker.lead = 0.0     # 提前量固定 0，断言才能落在具体句子上
    return win, ctrl, clock


def _loaded(monkeypatch, position, *, now: float = 100.0, lines=SODA_LINES):
    """走生产路径装载歌词：先采样建上下文，再让取词结果回来。"""
    win, ctrl, clock = _controller(monkeypatch, now)
    ctrl._on_playback_ready(_pb(position, updated_at=clock.now))
    ctrl._on_lyrics_ready(KEY, Lyrics(lines=tuple(lines)))
    assert ctrl._tracker.has_lyrics is True
    return win, ctrl, clock


# ----------------------------------------------- 状态 1：位置正常前进 → 推进


def test_advancing_position_advances_lyrics(monkeypatch):
    """上报位置每拍前进：歌词按句推进，且仍然"有真值"（对齐保持置灰）。"""
    win, ctrl, clock = _loaded(monkeypatch, 0.5)
    assert win.shown[-1] == ("我在唱《情歌》", "作词：陈没"), win.shown[-1]

    clock.now = 106.0
    ctrl._on_playback_ready(_pb(6.0, updated_at=clock.now))
    assert win.shown[-1] == ("我在唱《情歌》", "时光是琥珀"), win.shown[-1]

    clock.now = 111.0
    ctrl._on_playback_ready(_pb(11.0, updated_at=clock.now))
    assert win.shown[-1] == ("我在唱《情歌》", "泪一滴滴被反锁"), win.shown[-1]

    assert ctrl.align_available() is False, "真进度跟得上，手动对齐应继续让路"
    assert win.alerts == [], win.alerts


# ------------------------------------ 状态 2：位置冻结 → 降级 + 文案如实


def test_frozen_sampler_degrades_and_keeps_lyrics_moving(monkeypatch, frozen_now):
    """端到端（SMTC 字段 → 气泡）：时间轴冻结后歌词改按本地时钟推进并如实提示。

    采样层输出直接来自 ``now_playing._read_async``，与控制器的输入是同一份。
    """
    win, ctrl, clock = _loaded(monkeypatch, 0.61)
    assert win.shown[-1] == ("我在唱《情歌》", "作词：陈没"), win.shown[-1]

    # 歌词到位后的常规拍：还拿得到可信进度（闸门此时尚未触发）。
    clock.now = 101.0
    ctrl._on_playback_ready(_pb(1.61, updated_at=clock.now))

    # 6 秒后：汽水仍报 pos=0.21，last_updated_time 一条没动 → 采样层判出冻结。
    clock.now = 106.0
    playback = _read(monkeypatch, _Session(position=0.21, end=98.149,
                                           stamp=_stamp(6.4)))
    assert playback is not None and playback.position is None, "闸门先判出冻结"

    ctrl._on_playback_ready(playback)
    # 本地时钟从最后一次可信位置 1.61 起算：1.61 + 5 = 6.61 → 第二句。
    assert win.shown[-1] == ("我在唱《情歌》", "时光是琥珀"), win.shown[-1]
    assert ctrl.align_available() is True, "降级后必须能手动对齐（这就是补救入口）"

    # 下一拍继续前进：不修复也必须真的在走，而不是又停住。
    clock.now = 111.0
    ctrl._on_playback_ready(playback)
    assert win.shown[-1] == ("我在唱《情歌》", "泪一滴滴被反锁"), win.shown[-1]


def test_frozen_sampler_tells_user_with_numbers(monkeypatch, frozen_now):
    """降级文案必须如实：写出冻结在几秒、说明改成了估算、指向歌词对齐。"""
    win, ctrl, clock = _loaded(monkeypatch, 0.61)
    clock.now = 101.0
    ctrl._on_playback_ready(_pb(1.61, updated_at=clock.now))   # 一拍可信进度
    clock.now = 106.0
    ctrl._on_playback_ready(_pb(None, updated_at=clock.now))   # 闸门判出的形状

    assert len(win.alerts) == 1, win.alerts
    alert = win.alerts[0]
    assert alert["alert_id"] == "music-lyric-stalled"
    assert "停在 1.61 秒" in alert["text"], alert["text"]
    assert "不推进播放进度" in alert["text"], alert["text"]
    assert "按时间估算" in alert["text"], alert["text"]
    assert "歌词对齐" in alert["text"], alert["text"]
    # 每曲只提示一次：再降级一次也不重复刷屏。
    clock.now = 107.0
    ctrl._on_playback_ready(_pb(None, updated_at=clock.now))
    assert len(win.alerts) == 1, win.alerts


def test_frozen_reported_value_with_fresh_stamp_also_degrades(monkeypatch):
    """兜底闸门：播放器重盖了时间戳、position 却不动（采样层判不出来）。

    tracker 里连续 3 秒上报同一个值 → 也按"没有可信进度"处理。
    """
    win, ctrl, clock = _loaded(monkeypatch, 40.0)
    assert win.shown[-1] == ("我在唱《情歌》", "情书再不朽"), win.shown[-1]

    clock.now = 101.0
    ctrl._on_playback_ready(_pb(40.0, updated_at=clock.now))
    assert ctrl._tracker.uses_reported_position is True, "1 秒内同值还不够判冻结"

    clock.now = 104.0
    ctrl._on_playback_ready(_pb(40.0, updated_at=clock.now))
    assert ctrl._tracker.uses_reported_position is False, "3 秒同值必须判为冻结"
    assert ctrl.align_available() is True
    assert len(win.alerts) == 1 and "停在 40.00 秒" in win.alerts[0]["text"], win.alerts


# ---------------------------------------- 状态 3：位置回跳 → 歌词跟着回去


def test_backward_jump_moves_lyrics_back(monkeypatch):
    """用户往后拖：上报位置变小，歌词必须回到对应那句（不许赖在旧句）。"""
    win, ctrl, clock = _loaded(monkeypatch, 40.0)
    assert win.shown[-1] == ("我在唱《情歌》", "情书再不朽"), win.shown[-1]

    clock.now = 101.0
    ctrl._on_playback_ready(_pb(11.0, updated_at=clock.now))
    assert win.shown[-1] == ("我在唱《情歌》", "泪一滴滴被反锁"), win.shown[-1]

    clock.now = 102.0
    ctrl._on_playback_ready(_pb(2.0, updated_at=clock.now))
    assert win.shown[-1] == ("我在唱《情歌》", "作词：陈没"), win.shown[-1]

    assert ctrl.align_available() is False, "回跳是真进度，不该被当成冻结"
    assert win.alerts == [], win.alerts


# ------------------------------------------------------ tracker 级闸门细节


def test_tracker_reported_value_frozen_after_three_seconds():
    """连续 3 秒同一个上报值 → 撤销"有真值"，位置改按本地时钟接着走。

    本地时钟的起点是**这个值第一次出现的时刻**（装载那一刻的 100.0），不是"上一
    次调用的时刻"。按上一拍算的话，1Hz 采样下相邻两拍的差值恒约为 1 秒，3 秒阈值
    永远不成立，冻结永远判不出来——那正是"歌词停在第一句"的原始形态。
    """
    t = LyricTracker()
    t.lead = 0.0
    t.load(list(SODA_LINES), now=100.0, position=10.0, reported=True)
    assert t.position(101.0, reported=10.0) == pytest.approx(10.0)
    assert t.uses_reported_position is True
    assert t.position_frozen is False

    # 10.0 从 100.0 起就没变过：到 104.0 已经 4 秒 → 判冻结，从那一刻接着推算。
    assert t.position(104.0, reported=10.0) == pytest.approx(14.0)
    assert t.uses_reported_position is False
    assert t.position_frozen is True
    assert t.line_at(t.position(104.0)) == 2, "14 秒落在第三句（10.0s）"


def test_tracker_frozen_value_stays_frozen_while_it_keeps_not_moving():
    """冻结成立后继续同值：不许因为"又收到一拍"就变回新鲜。

    这是本次修复的第二半：起点只在**值变化**时重置，同值时保留——否则每拍都把
    起点挪到"现在"，冻结只维持一拍，歌词下一拍又要等 3 秒才继续。
    """
    t = LyricTracker()
    t.lead = 0.0
    t.load(list(SODA_LINES), now=100.0, position=0.21, reported=True)
    for step in range(0, 4):
        t.position(100.0 + step, reported=0.21)
    assert t.position_frozen is True
    assert t.position(110.0, reported=0.21) == pytest.approx(10.21)
    assert t.position_frozen is True
    assert t.uses_reported_position is False


def test_tracker_pause_resume_is_not_mistaken_for_freeze():
    """暂停期间时间轴本来就冻着：恢复后的第一拍不许被判成"不推进"。"""
    t = LyricTracker()
    t.lead = 0.0
    t.load(list(SODA_LINES), now=100.0, position=10.0, reported=True)
    assert t.position(101.0, reported=10.0) == pytest.approx(10.0)

    t.set_paused(True, now=102.0)
    t.set_paused(False, now=112.0)          # 暂停 10 秒
    assert t.position(112.0, reported=10.0) == pytest.approx(10.0)
    assert t.uses_reported_position is True, "恢复播放是真值回来了，不是冻结"
    assert t.position_frozen is False


def test_tracker_paused_ticks_with_the_same_value_are_never_frozen():
    """暂停期间**每拍都收到同一个上报值**：持续再久也不许判冻结。

    与上一条的区别：那条只跨过暂停（两拍），这条在被暂停的十几秒里持续收到同样的
    上报值——没有暂停守卫的话第 4 拍就会被判成"播放器不推进"。
    """
    t = LyricTracker()
    t.lead = 0.0
    t.load(list(SODA_LINES), now=100.0, position=10.0, reported=True)
    t.position(100.0, reported=10.0)
    t.set_paused(True, now=101.0)

    for step in range(1, 10):
        assert t.position(101.0 + step, reported=10.0) == pytest.approx(10.0)
        assert t.position_frozen is False, f"暂停第 {step} 秒被误判成冻结"
    assert t.uses_reported_position is True, "暂停不算'播放器不推进'"


def test_tracker_advancing_value_is_never_frozen():
    """正常播放器（每秒 +1）：跑 40 拍一次都不许判冻结。"""
    t = LyricTracker()
    t.lead = 0.0
    t.load(list(SODA_LINES), now=100.0, position=0.0, reported=True)
    for step in range(0, 40):
        pos = t.position(100.0 + step, reported=float(step))
        assert pos == pytest.approx(float(step))
        assert t.position_frozen is False, f"第 {step} 秒被误判成冻结"
    assert t.uses_reported_position is True
    assert t.last_reported_position == pytest.approx(39.0)


def test_tracker_new_value_after_freeze_restores_trust():
    """播放器回魂（位置重新变化）→ 立刻解冻、重新锚定，冻结判定不许粘住。"""
    t = LyricTracker()
    t.lead = 0.0
    t.load(list(SODA_LINES), now=100.0, position=40.0, reported=True)
    t.position(101.0, reported=40.0)
    assert t.position(104.0, reported=40.0) == pytest.approx(44.0)
    assert t.uses_reported_position is False
    assert t.position_frozen is True

    assert t.position(105.0, reported=2.0) == pytest.approx(2.0)
    assert t.uses_reported_position is True
    assert t.position_frozen is False
    # 重新锚定过的证据：播放器又改口不给进度时，从 2.0 接着走（不是旧值 40）。
    assert t.position(107.0) == pytest.approx(4.0)


def test_tracker_manual_realign_survives_later_frozen_ticks():
    """冻结期间用户手动对齐：后续冻结拍不许把 anchor 盖回那个死值。

    判出冻结的那一刻会把本地时钟起点挪到"这个值第一次出现"的时刻——那一步只能做
    一次，否则用户按下「歌词对齐」之后又被下一拍挪回去，菜单等于失效。
    """
    t = LyricTracker()
    t.lead = 0.0
    t.load(list(SODA_LINES), now=100.0, position=0.21, reported=True)
    for step in range(0, 4):
        t.position(100.0 + step, reported=0.21)
    assert t.position_frozen is True

    t.reanchor(30.0, now=104.0)        # 用户把"此刻"对齐到第 30 秒
    assert t.position(105.0, reported=0.21) == pytest.approx(31.0)
    assert t.position(107.0, reported=0.21) == pytest.approx(33.0)


# ------------------------------------- 第二道闸门：新鲜度判出后的交接


def test_drop_frozen_position_thresholds(frozen_now):
    """采样层闸门的四格：旧戳判 None、新戳放行、暂停放行、无效戳放行。"""
    from pet.music.now_playing import _drop_frozen_position

    stale = _Timeline(0.21, 98.149, _stamp(30.0))
    assert _drop_frozen_position(
        0.21, stale, is_playing=True, app_id="SodaMusic"
    ) is None

    fresh = _Timeline(0.21, 98.149, _stamp(0.4))
    assert _drop_frozen_position(
        0.21, fresh, is_playing=True, app_id="SodaMusic"
    ) == pytest.approx(0.21)

    assert _drop_frozen_position(
        0.21, stale, is_playing=False, app_id="SodaMusic"
    ) == pytest.approx(0.21), "暂停时位置该冻着，不许当冻结判掉"

    epoch = _Timeline(0.21, 98.149, _EPOCH_ZERO)
    assert _drop_frozen_position(
        0.21, epoch, is_playing=True, app_id="SodaMusic"
    ) == pytest.approx(0.21), "时间戳无效 = 无从判断，必须放行"


def test_dropped_position_goes_through_drop_reported_position(monkeypatch):
    """第二道闸门判出后必须走 ``drop_reported_position``：撤"真值"、留 anchor。

    留 anchor 是重点：本地时钟要从最后一次可信位置接着走，打回 0 等于把歌词重新
    按回第一句。
    """
    win, ctrl, clock = _loaded(monkeypatch, 1.61)
    clock.now = 101.0
    ctrl._on_playback_ready(_pb(1.61, updated_at=clock.now))
    assert ctrl._tracker.uses_reported_position is True

    calls = []
    original = ctrl._tracker.drop_reported_position
    ctrl._tracker.drop_reported_position = lambda: (calls.append(1), original())[1]

    clock.now = 106.0
    ctrl._on_playback_ready(_pb(None, updated_at=clock.now))   # 闸门判出的形状

    assert calls, "位置被判成 None 的那一拍必须调 drop_reported_position"
    assert ctrl._tracker.uses_reported_position is False
    assert ctrl.align_available() is True, "降级后手动对齐必须重新可用"
    assert ctrl._tracker.position(106.0) == pytest.approx(6.61), \
        "anchor 必须保留：本地时钟从 1.61 接着走，不许打回 0"


def test_drop_frozen_position_is_blind_to_a_fresh_stamp(frozen_now):
    """兜底闸门的存在理由：重盖了新鲜时间戳、值却不动时，采样层是瞎的。

    所以这条形状只能由 tracker 判出（下一条），两道闸门互为补充。
    """
    from pet.music.now_playing import _drop_frozen_position

    assert _drop_frozen_position(
        0.21, _Timeline(0.21, 98.149, _stamp(0.1)),
        is_playing=True, app_id="lx-music.exe",
    ) == pytest.approx(0.21)


# ------------------------------------------- 端到端：1Hz 冻结也要滚到底


def test_frozen_position_1hz_keeps_lyrics_scrolling_end_to_end(monkeypatch):
    """汽水/LX-Music 形状：每拍都回同一个值，1Hz 跑 25 拍 → 歌词必须滚到最后一句。

    用户可见的验收。旧实现里位置恒为 0.21（credits 那句），整首歌一句不动。
    """
    win, ctrl, clock = _loaded(monkeypatch, 0.21)
    assert win.shown[-1] == ("我在唱《情歌》", "作词：陈没"), win.shown[-1]

    for step in range(1, 26):
        clock.now = 100.0 + step
        ctrl._on_playback_ready(_pb(0.21, updated_at=clock.now))

    lyrics = [text for _subtitle, text in win.shown]
    assert "时光是琥珀" in lyrics, f"歌词停在第一句没有滚动：{lyrics}"
    assert lyrics[-1] == "情书再不朽", lyrics
    assert ctrl._tracker.position_frozen is True
    assert ctrl.align_available() is True, "降级后必须恢复手动对齐入口"
    assert len(win.alerts) == 1, win.alerts
    assert "停在 0.21 秒" in win.alerts[0]["text"], win.alerts[0]["text"]


def test_advancing_player_never_degrades_or_hints(monkeypatch):
    """对照组：正常推进的播放器既不解冻也不提示，对齐保持置灰。"""
    win, ctrl, clock = _loaded(monkeypatch, 0.0)
    for step in range(1, 26):
        clock.now = 100.0 + step
        ctrl._on_playback_ready(_pb(float(step), updated_at=clock.now))
        assert ctrl._tracker.position_frozen is False, f"第 {step} 拍被误判成冻结"
        assert ctrl._tracker.uses_reported_position is True

    assert win.alerts == [], win.alerts
    assert ctrl._stall_hint_shown is False
    assert ctrl.align_available() is False, "真值跟得上时不该让手动对齐去打架"
