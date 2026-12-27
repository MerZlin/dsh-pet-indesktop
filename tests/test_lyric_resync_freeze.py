# -*- coding: utf-8 -*-
"""歌词位置：无采样的查询不许改写冻结观测；用户主动对齐必须压得住冻结。

两个缺陷（独立审查 P1-01 + issue #417 的报告形态），用例全部从**控制器公开入口**
出发（``resync_to_start`` / ``resync_to_line`` / ``nudge`` / 采样拍
``_on_playback_ready``），不测 tracker 内部实现：

1. **P1-01**：``LyricTracker.position(reported=None)`` 曾经无条件把
   ``_position_frozen`` 清成 False。真实菜单路径（``resync_to_start`` /
   ``resync_to_line`` / ``nudge`` → ``_resync`` → ``_refresh_lyric_now`` →
   ``line_now``）每一次都先做一次"没有新采样"的位置查询，于是用户刚对齐的 anchor
   在**下一拍**被"首次判出冻结"的一次性补偿盖回 ``_advance_since + 上报值``——
   手动对齐等于失效，用户看见的是"按了没用，歌词又跳回原处"。
2. **#417（LX-Music）**：播放器只在 play/seek/切歌时写一次时间线，之后
   ``Position`` 与 ``LastUpdatedTime`` **都不变**。采样层的新鲜度闸门要等时间戳陈旧
   超过 5 秒才把 position 交成 ``None``，所以"歌已经播了一阵才打开歌词"时，唯一还
   存在的真实锚点（那条冻住的时间线）当场被丢掉，控制器只能从 0 起算——用户看到
   的歌词比音频慢几十秒。SMTC 的语义本来就是「Position 是在 LastUpdatedTime 那一刻
   的位置」，这条时间线仍然是有效锚点，只是不能当成实时真值。

全部离线：SMTC 用假会话（形状取自 #417 原文的实机采样），网络不碰。
"""
from __future__ import annotations

import dataclasses
import time

import pytest
from PySide6.QtCore import QObject

from pet.music import now_playing as np_mod
from pet.music.lyric import Lyrics, LyricLine
from pet.music.lyric_controller import LyricTracker
from pet.music.now_playing import Playback, Track
from tests.test_music_position_gate import _NOW, PAUSED, _Session, _read, _stamp

KEY = ("情歌", "梁静茹")

# 每 5 秒一句：位置 ÷ 5 就是句号，断言里能直接读出"此刻应该唱到第几秒"。
LINES = tuple(LyricLine(float(step) * 5.0, f"第{step}句") for step in range(13))


@pytest.fixture
def frozen_now(monkeypatch):
    """把 SMTC 时间戳的"现在"钉住，并清掉"只警告一次"的去重表。"""
    monkeypatch.setattr(np_mod, "_utc_now", lambda: _NOW)
    monkeypatch.setattr(np_mod, "_frozen_logged", set())
    return _NOW


# ------------------------------------------------------------- 控制器替身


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


def _pb(position, *, playing=True, updated_at=100.0, anchor=None, duration=0.0):
    """一拍采样。``anchor`` 是"播放器最后写下的时间线"给出的位置（#417）。"""
    playback = Playback(
        track=Track(title="情歌", artist="梁静茹", playing=playing, duration=duration),
        position=position,
        updated_at=updated_at,
    )
    if anchor is not None:
        # Playback 是 frozen dataclass：锚点字段是这次修复新加的，绕过 __setattr__
        # 才能在"旧代码"上构造同一份输入（旧代码会无视它，红得才有意义）。
        object.__setattr__(playback, "position_anchor", anchor)
    return playback


def _controller(monkeypatch, now: float = 100.0, *, primed: bool = True):
    import pet.music.lyric_controller as mod

    clock = _Clock(now)
    monkeypatch.setattr(mod, "time", clock)
    win = _Win()
    ctrl = mod.MusicLyricController(win)
    monkeypatch.setattr(ctrl, "_fetch_worker", lambda *a, **k: None)
    # primed=True：已过首次边界（不弹"开启时已在播"的一次性提示）；
    # False = 功能刚打开、此刻在播的就是第一首。
    ctrl._primed = primed
    ctrl._tracker.lead = 0.0
    return win, ctrl, clock


def _frozen_track(monkeypatch, *, start: float = 40.0, now: float = 100.0):
    """装载歌词并跑到"上报值连续 ≥3 秒没动"的冻结态（采样层判不出来的形状）。"""
    win, ctrl, clock = _controller(monkeypatch, now)
    ctrl._on_playback_ready(_pb(start, updated_at=clock.now))
    ctrl._on_lyrics_ready(KEY, Lyrics(lines=LINES))
    assert ctrl._tracker.uses_reported_position is True

    clock.now = now + 4.0
    ctrl._on_playback_ready(_pb(start, updated_at=clock.now))
    assert ctrl._tracker.position_frozen is True, "4 秒同值必须判出冻结"
    # 冻结点 40.0 + 已过 4 秒 = 44 秒 → 第 8 句。
    assert win.shown[-1] == ("我在唱《情歌》", "第8句"), win.shown[-1]
    return win, ctrl, clock


# --------------------------------------- P1-01：无采样的查询不得改写冻结观测


def test_tracker_position_query_without_sample_keeps_frozen_observation():
    """``position(now)``（没有新采样）只推位置，不许清掉冻结观测。

    菜单的刷新路径（``line_now`` → ``position(reported=None)``）就是这条查询。
    它一旦把 ``_position_frozen`` 清掉，下一拍就会被当成"首次判出冻结"，把用户
    刚对齐的 anchor 重新盖成 ``_unchanged_since + 上报值``。
    """
    t = LyricTracker()
    t.lead = 0.0
    t.load(list(LINES), now=100.0, position=40.0, reported=True)
    t.position(101.0, reported=40.0)
    assert t.position(104.0, reported=40.0) == pytest.approx(44.0)
    assert t.position_frozen is True

    t.reanchor(30.0, now=105.0)          # 用户对齐："此刻唱到第 30 秒"
    assert t.position(105.0) == pytest.approx(30.0)
    assert t.position_frozen is True, "一次无采样的查询不得改写冻结观测"
    assert t.last_reported_position == pytest.approx(40.0)

    # 下一拍播放器还是那个死值：用户锚点必须留着，冻结结论也必须留着。
    assert t.position(106.0, reported=40.0) == pytest.approx(31.0)
    assert t.position_frozen is True


def test_resync_to_line_survives_the_next_frozen_tick(monkeypatch):
    """「上一句」：气泡当场换句，下一拍不许跳回去。"""
    win, ctrl, clock = _frozen_track(monkeypatch)
    assert ctrl.align_available() is True, "降级后手动对齐必须可用"

    assert ctrl.resync_to_line(-1) is True
    assert win.shown[-1] == ("我在唱《情歌》", "第7句"), win.shown[-1]

    clock.now += 1.0
    ctrl._on_playback_ready(_pb(40.0, updated_at=clock.now))
    assert win.shown[-1] == ("我在唱《情歌》", "第7句"), (
        f"用户按的「上一句」被下一拍撤销了：{win.shown[-1]}")


def test_resync_to_start_survives_the_next_frozen_tick(monkeypatch):
    """「回到开头」：同样不许被下一拍盖回冻结值。"""
    win, ctrl, clock = _frozen_track(monkeypatch)

    assert ctrl.resync_to_start() is True
    assert win.shown[-1] == ("我在唱《情歌》", "第0句"), win.shown[-1]

    clock.now += 1.0
    ctrl._on_playback_ready(_pb(40.0, updated_at=clock.now))
    assert win.shown[-1] == ("我在唱《情歌》", "第0句"), (
        f"用户按的「回到开头」被下一拍撤销了：{win.shown[-1]}")


def test_nudge_survives_the_next_frozen_tick(monkeypatch):
    """「-20 秒」：nudge 自己会先做一次无采样的位置查询，也不许把对齐吃掉。"""
    win, ctrl, clock = _frozen_track(monkeypatch)

    assert ctrl.nudge(-20.0) is True          # 44 - 20 = 24 秒
    assert win.shown[-1] == ("我在唱《情歌》", "第4句"), win.shown[-1]

    clock.now += 1.0
    ctrl._on_playback_ready(_pb(40.0, updated_at=clock.now))
    # 24 + 1 秒 = 25 秒 → 第 5 句（用户对齐的点往后走了一拍）。
    assert win.shown[-1] == ("我在唱《情歌》", "第5句"), (
        f"用户按的「-20 秒」被下一拍撤销了：{win.shown[-1]}")


# ------------------------------- #417：歌播了一阵才开歌词，锚点不能凭空丢失


def test_stale_timeline_still_hands_over_its_anchor(monkeypatch, frozen_now):
    """采样层：冻住的时间线不许当实时进度，但它是**唯一**真实锚点，不能一起丢掉。

    形状取自 #417 原文的实机采样（LX-Music，间隔 12 秒两次都一样）：
    ``Position`` 与 ``LastUpdatedTime`` 只在 play/seek/切歌时刷新一次。
    这里模拟"已经播了 40 秒"：时间戳是 40 秒前写的，那一刻报的是 0.025 秒。
    """
    lx = _Session(
        position=0.0249570, end=199.64, stamp=_stamp(40.0),
        app_id="lx-music-desktop.exe", title="不介意", artist="鹤The Crane",
    )
    playback = _read(monkeypatch, lx)

    assert playback is not None
    assert playback.position is None, "冻结的时间轴照旧不许冒充实时进度"

    anchor = getattr(playback, "position_anchor", None)
    assert anchor == pytest.approx(40.024957, abs=1e-3), (
        f"冻住的时间线仍是可用锚点（0.025 + 已过 40 秒），实际交出 {anchor!r}")

    # 12 秒后再采一次：Position 与 LastUpdatedTime **一模一样**，锚点却跟着"现在"
    # 走——那正是 SMTC 的语义（Position 是 LastUpdatedTime 那一刻的位置）。
    later = _read(monkeypatch, _Session(
        position=0.0249570, end=199.64, stamp=_stamp(52.0),
        app_id="lx-music-desktop.exe", title="不介意", artist="鹤The Crane",
    ))
    assert later.position is None
    assert getattr(later, "position_anchor", None) == pytest.approx(
        52.024957, abs=1e-3
    ), "锚点必须随「现在」推进，否则歌词还是不会滚"

    # 时间轴新鲜时 position 本身就是真值：不需要、也不许再给锚点。
    fresh = _read(monkeypatch, _Session(
        position=0.21, end=98.149, stamp=_stamp(0.4), app_id="lx-music-desktop.exe",
    ))
    assert fresh.position == pytest.approx(0.61, abs=1e-6)
    assert getattr(fresh, "position_anchor", None) is None

    # 暂停中：位置本来就该冻着，既不判冻结也不给锚点。
    paused = _read(monkeypatch, _Session(
        position=0.21, end=98.149, stamp=_stamp(40.0),
        status=PAUSED, app_id="lx-music-desktop.exe",
    ))
    assert paused.position == pytest.approx(0.21)
    assert getattr(paused, "position_anchor", None) is None


def test_lyrics_enabled_mid_song_land_on_the_right_line(monkeypatch, frozen_now):
    """#417 端到端：歌播了 40 秒才打开歌词 → 歌词必须落在第 40 秒那句。

    并且下一拍（时间线仍然冻着）要继续走——issue 的原话是"始终不滚动"。
    """
    win, ctrl, clock = _controller(monkeypatch, now=100.0, primed=False)
    lx = _Session(
        position=0.0249570, end=199.64, stamp=_stamp(40.0),
        app_id="lx-music-desktop.exe", title="情歌", artist="梁静茹",
    )
    playback = dataclasses.replace(_read(monkeypatch, lx), updated_at=clock.now)

    ctrl._on_playback_ready(playback)
    ids = [alert.get("alert_id") for alert in win.alerts]
    assert ids == ["music-lyric-estimated"], win.alerts
    assert "歌词对齐" in win.alerts[0]["text"], win.alerts[0]["text"]

    clock.now = 101.0
    ctrl._on_lyrics_ready(KEY, Lyrics(lines=LINES))
    # 0.025 + 40（打开前已播）+ 1（取词那一拍）= 41.02 秒 → 第 8 句。
    # 从 0 起算只会是第 0 句，那正是"歌词比音频慢几十秒"。
    assert win.shown[-1] == ("我在唱《情歌》", "第8句"), win.shown[-1]
    assert ctrl.align_available() is True, "锚点是推算的，用户仍必须能手动校正"

    clock.now = 106.0
    ctrl._on_playback_ready(dataclasses.replace(playback, updated_at=clock.now))
    assert win.shown[-1] == ("我在唱《情歌》", "第9句"), (
        f"时间线冻着，歌词也必须继续走：{win.shown[-1]}")

    # 用户此刻按「上一句」：对齐当场生效，后续每一拍都留在他选的那一句。
    assert ctrl.resync_to_line(-1) is True
    assert win.shown[-1] == ("我在唱《情歌》", "第8句"), win.shown[-1]
    clock.now = 107.0
    ctrl._on_playback_ready(dataclasses.replace(playback, updated_at=clock.now))
    assert win.shown[-1] == ("我在唱《情歌》", "第8句"), (
        f"#417 形状下的手动对齐被下一拍吃掉了：{win.shown[-1]}")


def test_later_tracks_do_not_trust_a_stale_anchor(monkeypatch, frozen_now):
    """护栏：不是"开启功能时已在播"的那一首，冻住的锚点不许用。

    汽水音乐跨曲目都不刷新时间线（issue #338 实机），那条冻住的时间线可能属于
    上一首；拿它当锚点会把第二首直接推到曲尾。只有第一首（控制器还没握过任何
    真实位置）才值得用。
    """
    win, ctrl, clock = _controller(monkeypatch, now=100.0)   # 已过首次边界
    ctrl._on_playback_ready(_pb(None, anchor=198.0, updated_at=clock.now))
    ctrl._on_lyrics_ready(KEY, Lyrics(lines=LINES))
    assert win.shown[-1] == ("我在唱《情歌》", "第0句"), win.shown[-1]


# -------------------- P1-2：过期的锚点宁可丢掉，也不许把用户丢到曲尾


def test_anchor_is_dropped_when_it_cannot_fit_the_track(monkeypatch, frozen_now):
    """锚点落在曲尾之外 / 时间线比整首歌还老 → 丢弃，绝不夹到 ``end`` 交上去。

    issue #338 的汽水音乐跨曲目都不刷新时间线。用户在第 N 首才打开歌词时，采样层
    算出的是「上一首的旧位置 + 很久之前到现在的时长」，旧实现把它夹到 ``end`` 交给
    控制器当基准 ⇒ 歌词直接落到**最后一句**，比修复前的「从第 0 句起」更糟（P1-2）。
    宁可丢掉锚点（退回从 0 起算），也不许把用户丢到曲尾。
    """
    # (a) 位置 + 年龄越过曲尾：150 + 60 = 210 > 200
    overrun = _read(monkeypatch, _Session(
        position=150.0, end=200.0, stamp=_stamp(60.0), app_id="SodaMusic",
    ))
    assert overrun is not None
    assert overrun.position is None, "冻结的时间轴照旧不许冒充实时进度"
    anchor_a = getattr(overrun, "position_anchor", None)
    assert anchor_a is None, (
        f"锚点 150 + 60 = 210 越过曲长 200，夹到曲尾只会把用户丢到最后一句：{anchor_a!r}")

    # (b) 时间线比整首歌还老：position 冻在起播值、时间戳一小时前（汽水音乐实机形状）
    ancient = _read(monkeypatch, _Session(
        position=0.245, end=222.305, stamp=_stamp(3600.0), app_id="SodaMusic",
    ))
    assert ancient is not None
    assert ancient.position is None
    anchor_b = getattr(ancient, "position_anchor", None)
    assert anchor_b is None, (
        f"时间线比整首歌（222 秒）还老 3600 秒，它属于别的曲目，不是这首的锚点："
        f"{anchor_b!r}")


def test_soda_style_ancient_timeline_does_not_drop_the_user_at_the_track_end(
    monkeypatch, frozen_now
):
    """端到端（汽水音乐形状）：时间线是上一首的，用户在第 N 首才开歌词。

    采样层把这种锚点整个丢掉 → 控制器从 0 起算（第 0 句）。修复前它被夹成曲长
    222.305 交给控制器，用户被直接丢到最后一句（第 12 句）——比"从第 0 句起"更糟。
    """
    win, ctrl, clock = _controller(monkeypatch, now=100.0, primed=False)
    soda = _Session(
        position=0.245, end=222.305, stamp=_stamp(3600.0),
        app_id="SodaMusic", title="情歌", artist="梁静茹",
    )
    playback = dataclasses.replace(_read(monkeypatch, soda), updated_at=clock.now)
    assert playback is not None
    # 不在这里断言 anchor 是不是 None——采样层那条判据有自己的用例；这条只钉
    # 用户真正看见的东西：歌词落在哪一句。
    ctrl._on_playback_ready(playback)
    clock.now = 101.0
    ctrl._on_lyrics_ready(KEY, Lyrics(lines=LINES))
    assert win.shown[-1] == ("我在唱《情歌》", "第0句"), (
        f"上一首的冻住时间线不许把这首歌的歌词推到曲尾：{win.shown[-1]}")


def test_first_track_after_enabling_lyrics_ignores_an_anchor_beyond_the_track(monkeypatch):
    """开歌词之后的第一首 + 锚点已在曲长之外 → 不许把用户丢到最后一句（P1-2）。

    ``_primed`` 每次关/开歌词都会复位，所以代码里的"第一首"其实是"**开歌词之后**的
    第一首"。汽水音乐跨曲目都不刷新时间线，那条锚点属于上一首、被夹到 ``end`` 之后
    正好等于曲长——拿它当基准就是曲尾那一句。
    """
    win, ctrl, clock = _controller(monkeypatch, now=100.0, primed=False)
    ctrl._on_playback_ready(
        _pb(None, anchor=200.0, updated_at=clock.now, duration=200.0)
    )
    ctrl._on_lyrics_ready(KEY, Lyrics(lines=LINES))
    assert win.shown[-1] == ("我在唱《情歌》", "第0句"), (
        f"锚点 200.0 已在曲长（200.0）之外，仍被当成基准 ⇒ 歌词落到最后一句："
        f"{win.shown[-1]}")


# ------------------- P2-1：暂停不解冻，恢复播放后同一个死值不许再当真值


def test_resume_after_pause_does_not_accept_the_dead_value_again():
    """对齐 → 暂停 → 恢复：播放器还是那个死值，恢复后的第一拍不许把它当真值。

    旧实现在暂停时把冻结判定的起点清成 ``None``，于是恢复播放后的第一拍"看起来像
    一个新值"（冻结判不出来）→ anchor 被拉回死值 40.0，用户的对齐只活到下一次暂停，
    再等 3 秒又按"死值 + 已过多久"往前滚（探针：40.0 → 5 秒后 46.0）。
    """
    t = LyricTracker()
    t.lead = 0.0
    t.load(list(LINES), now=100.0, position=40.0, reported=True)
    t.position(101.0, reported=40.0)
    assert t.position(104.0, reported=40.0) == pytest.approx(44.0)
    assert t.position_frozen is True

    t.reanchor(10.0, now=105.0)              # 用户对齐："此刻唱到第 10 秒"
    assert t.position(105.0) == pytest.approx(10.0)

    t.set_paused(True, now=105.0)
    t.set_paused(False, now=111.0)           # 暂停 6 秒后恢复
    pos = t.position(113.0, reported=40.0)   # 恢复后第 2 秒，播放器还是死值 40.0
    assert pos == pytest.approx(12.0), (
        f"恢复播放后死值 40.0 又被当真值收下了（应停在用户对齐的 10 + 2 秒）：{pos}")

    # 播放器真的继续推进（值变了）→ 真值照常优先，冻结判定不许粘住。
    assert t.position(114.0, reported=45.0) == pytest.approx(45.0)
    assert t.uses_reported_position is True
