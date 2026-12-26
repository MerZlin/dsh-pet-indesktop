# -*- coding: utf-8 -*-
"""歌词冻结判据：从"上报值是否逐字相等"改成"播放中上报推进量不足"。

issue #338 的兜底闸门（``LyricTracker`` 里的 ``FROZEN_POSITION_SECONDS``）原来按
``abs(新值 - 上次值) > 1e-6`` 判"这个值有没有变"。实机上有第二种冻结形态漏在网外：
播放器**每拍都重盖** ``LastUpdatedTime``，而 ``Position`` 经采样层外推
（``position + 时间戳年龄``）之后只抖几微秒到几毫秒——相邻两拍的差值远大于 1e-6，
于是"值变了"永远成立，观测起点每拍被重置，3 秒闸门永远不成立。用户看到的是 30 拍
之后歌词还停在第一句，而「歌词对齐」因为"有真值"一直置灰（连纠正入口都没有）。

判据现在问的是**播放中一个窗口里上报值净移动了多少**：3 秒窗口内净移动不足 50 ms
（≫ 抖动带宽、≪ 任何合法播放速率在该窗口里的推进量）就判"播放器不推进时间轴"，
改由本地时钟接着走并撤销"有真值"。真值表：

| 播放中 3 秒窗口内的上报净移动 | 判定 | 现实形状 |
|---|---|---|
| ≥ 50 ms | 活（重开窗口） | 1x（3 s）、2x（6 s）、0.5x（1.5 s）、seek（回退也算移动） |
| < 50 ms（含 0） | 冻结（本地时钟 + 一次性降级提示） | 精确冻结（#338 汽水音乐）、µs/ms 抖动冻结（本文件） |
| 暂停（``_paused``） | 不判 | 时间轴本来就该冻着 |
| 无采样（``reported=None``） | 不判、不碰观测字段 | 菜单刷新路径（P1-01） |

阈值理由写在 ``pet/music/lyric_controller.py`` 的
``REPORTED_ADVANCE_FLOOR_SECONDS`` 旁边。本文件只用控制器公开入口
（``_on_playback_ready`` / ``resync_*``）与 tracker 公开读数
（``position`` / ``position_frozen`` / ``uses_reported_position``），不测内部实现。
全部离线：不起采样线程、不发网络请求。
"""
from __future__ import annotations

import dataclasses

import pytest

from pet.music import lyric_controller as mod
from pet.music import now_playing as np_mod
from pet.music.lyric import Lyrics, LyricLine
from pet.music.lyric_controller import LyricTracker
from pet.music.now_playing import Playback, Track
from tests.test_music_position_gate import (
    KEY,
    _NOW,
    _Session,
    _controller,
    _pb,
    _read,
    _stamp,
)

# 每 5 秒一句：位置 ÷ 5 就是句号，断言里能直接读出"此刻应该唱到第几秒"。
LINES = tuple(LyricLine(float(step) * 5.0, f"第{step}句") for step in range(13))

# 实机抖动形状：播放器每拍重盖时间戳，Position 经外推后围绕死值往复几毫秒。
# 相邻两拍差值 ~1~7 ms，全部远大于旧判据的 1e-6。
JITTER_MS = (0.0, 0.003, -0.002, 0.001, 0.004, -0.003)
# 同一形状的微秒档：差值 ~2~5 µs，仍然远大于 1e-6（旧判据同样判"值变了"）。
JITTER_US = (0.0, 2e-6, -1e-6, 1e-6, -2e-6, 3e-6)

OTHER_KEY = ("晴天", "周杰伦")


def _loaded(monkeypatch, *, base: float = 0.21, lines=LINES):
    """走生产路径装载歌词：先采样建上下文，再让取词结果回来。"""
    win, ctrl, clock = _controller(monkeypatch, now=100.0)
    ctrl._on_playback_ready(_pb(base, updated_at=clock.now))
    ctrl._on_lyrics_ready(KEY, Lyrics(lines=lines))
    assert ctrl._tracker.has_lyrics is True
    return win, ctrl, clock


def _jitter_beats(ctrl, clock, *, base: float, steps: int, offsets=JITTER_MS,
                  start: float = 101.0) -> None:
    """按 1 Hz 打 ``steps`` 拍，每拍的位置围绕死值抖动 ``offsets``。"""
    for step in range(steps):
        clock.now = start + step
        ctrl._on_playback_ready(
            _pb(base + offsets[step % len(offsets)], updated_at=clock.now)
        )


def _lyrics_shown(win) -> list[str]:
    return [text for _subtitle, text in win.shown]


# ------------------------------------------------ 抖动冻结：主症状（旧实现红）


def test_millisecond_jitter_is_judged_frozen_and_lyrics_keep_moving(monkeypatch):
    """毫秒级抖动的死值：30 拍之后歌词必须往前走，不能停在第一句。

    修复前：``_value_changed`` 每拍都为真 ⇒ 观测起点每拍重置 ⇒ 永不冻结 ⇒
    ``uses_reported_position`` 一直是 True ⇒ 歌词停在第一句、「歌词对齐」置灰。
    """
    win, ctrl, clock = _loaded(monkeypatch)
    assert win.shown[-1] == ("我在唱《情歌》", "第0句"), win.shown[-1]

    _jitter_beats(ctrl, clock, base=0.21, steps=30)

    shown = _lyrics_shown(win)
    assert "第6句" in shown, f"30 拍后歌词仍停在第一句：{shown}"
    assert win.shown[-1] == ("我在唱《情歌》", "第6句"), win.shown[-1]
    assert ctrl._tracker.position_frozen is True
    assert ctrl._tracker.uses_reported_position is False
    # 唯一能从"歌词不走了"里救回来的入口必须重新亮起来。
    assert ctrl.align_available() is True
    assert len(win.alerts) == 1, win.alerts
    assert win.alerts[0]["alert_id"] == "music-lyric-stalled"
    assert "停在 0.21 秒" in win.alerts[0]["text"], win.alerts[0]["text"]


def test_microsecond_jitter_slips_through_the_1e6_equality_rule(monkeypatch):
    """微秒级抖动：旧判据的 1e-6 相等判据同样判"值变了"，同一条路漏掉。

    这条顺带把"为什么 1e-6 不行"钉在测试里：相邻两拍的差值恒大于 1e-6，逐字相等
    判据在这里必然失效——所以判据不能再问"值相等吗"，只能问"推进了吗"。
    """
    assert abs(JITTER_US[1] - JITTER_US[0]) > 1e-6
    assert abs(JITTER_US[1] - JITTER_US[0]) < mod.REPORTED_ADVANCE_FLOOR_SECONDS

    win, ctrl, clock = _loaded(monkeypatch)
    _jitter_beats(ctrl, clock, base=0.21, steps=30, offsets=JITTER_US)

    assert win.shown[-1] == ("我在唱《情歌》", "第6句"), win.shown[-1]
    assert ctrl._tracker.position_frozen is True
    assert ctrl.align_available() is True
    assert len(win.alerts) == 1, win.alerts


def test_exact_freeze_keeps_the_same_three_second_discipline(monkeypatch):
    """精确冻结（#338 原形状）照旧：3 秒前不判，3 秒整判冻结。

    抖动判据放宽/收紧都不许动这条既有纪律——它是降级提示与「歌词对齐」恢复的
    唯一扳机。
    """
    win, ctrl, clock = _loaded(monkeypatch)
    clock.now = 102.0
    ctrl._on_playback_ready(_pb(0.21, updated_at=clock.now))
    assert ctrl._tracker.position_frozen is False, "2 秒同值还不够判冻结"

    clock.now = 103.0
    ctrl._on_playback_ready(_pb(0.21, updated_at=clock.now))
    assert ctrl._tracker.position_frozen is True, "3 秒整必须判出冻结"
    assert ctrl.align_available() is True


# ------------------------------------- 抖动冻结期间的手动对齐（P1-01 同一条）


def test_manual_align_survives_jitter_frozen_ticks(monkeypatch):
    """抖动判出冻结后用户按「下一句」两次：下一拍的抖动值不许把它吃掉。"""
    win, ctrl, clock = _loaded(monkeypatch)
    _jitter_beats(ctrl, clock, base=0.21, steps=4)      # t=101..104 → 104 判冻结
    assert ctrl._tracker.position_frozen is True
    assert ctrl.align_available() is True, "降级后手动对齐必须可用"

    assert ctrl.resync_to_line(2) is True               # 对齐到第 2 句（第 10 秒）
    assert win.shown[-1] == ("我在唱《情歌》", "第2句"), win.shown[-1]

    clock.now = 105.0
    ctrl._on_playback_ready(_pb(0.21 + JITTER_MS[4], updated_at=clock.now))
    assert win.shown[-1] == ("我在唱《情歌》", "第2句"), (
        f"抖动拍把用户的对齐盖回去了：{win.shown[-1]}")


# ---------------------------------------- 不许误伤：合法播放速率 / 暂停 / seek


@pytest.mark.parametrize("rate", [0.5, 1.0, 2.0])
def test_healthy_playback_rates_are_never_judged_frozen(monkeypatch, rate):
    """0.5x / 1x / 2x：30 拍全程真值，不降级、不提示、对齐保持置灰。"""
    win, ctrl, clock = _loaded(monkeypatch, base=0.0)
    for step in range(1, 31):
        clock.now = 100.0 + step
        ctrl._on_playback_ready(_pb(rate * step, updated_at=clock.now))
        assert ctrl._tracker.position_frozen is False, f"{rate}x 第 {step} 拍被误判冻结"

    assert ctrl._tracker.uses_reported_position is True
    assert ctrl.align_available() is False, "真值跟得上时不该让手动对齐去打架"
    assert win.alerts == [], win.alerts


def test_pause_after_jitter_freeze_does_not_trust_the_dead_value_again(monkeypatch):
    """抖动冻结 → 暂停 → 恢复：同一个死值不许在恢复后的第一拍当真值。

    与 P2-1 同一条纪律，只是形状换成抖动：没有 ``_resume_hold`` 的话，恢复那一拍
    的 anchor 会被拉回 0.21，用户看到的歌词当场退回第一句。
    """
    win, ctrl, clock = _loaded(monkeypatch)
    _jitter_beats(ctrl, clock, base=0.21, steps=4)      # 104 判冻结
    assert ctrl._tracker.position_frozen is True

    clock.now = 105.0
    ctrl._on_playback_ready(_pb(0.21, playing=False, updated_at=clock.now))
    clock.now = 115.0
    ctrl._on_playback_ready(_pb(0.21, playing=False, updated_at=clock.now))
    est = ctrl._tracker.position(115.0)
    # 冻结点取的是判冻结那一拍的上报值，与死值本身的差值不超过一个抖动带宽。
    assert est == pytest.approx(5.21, abs=mod.REPORTED_ADVANCE_FLOOR_SECONDS), (
        f"暂停期间位置本来就该冻着：{est}")

    clock.now = 116.0
    ctrl._on_playback_ready(_pb(0.21 + JITTER_MS[1], updated_at=clock.now))
    assert ctrl._tracker.position_frozen is True, "恢复后的抖动仍是同一个死值"
    assert ctrl._tracker.uses_reported_position is False
    # 恢复播放从暂停那一刻的位置继续（5.21），不是把暂停的 11 秒算成播放时间。
    assert ctrl._tracker.position(116.0) == pytest.approx(
        5.21, abs=mod.REPORTED_ADVANCE_FLOOR_SECONDS), "恢复后从暂停位置接着走"

    clock.now = 117.0
    ctrl._on_playback_ready(_pb(0.21 + JITTER_MS[2], updated_at=clock.now))
    assert ctrl._tracker.position_frozen is True
    assert ctrl._tracker.position(117.0) == pytest.approx(
        6.21, abs=mod.REPORTED_ADVANCE_FLOOR_SECONDS), "本地时钟接着走"

    # 播放器真的继续推进（1x）→ 真值立刻回来，冻结判定不许粘住。
    clock.now = 118.0
    ctrl._on_playback_ready(_pb(7.21, updated_at=clock.now))
    assert ctrl._tracker.position_frozen is False
    assert ctrl._tracker.uses_reported_position is True
    assert ctrl.align_available() is False


@pytest.mark.parametrize("seek_to", [5.0, 70.0])
def test_seek_while_playing_is_not_a_freeze(monkeypatch, seek_to):
    """播放中拖进度条（回退 / 前跳）：窗口内净移动远超 50 ms ⇒ 活，不是冻结。"""
    win, ctrl, clock = _loaded(monkeypatch, base=40.0)
    clock.now = 101.0
    ctrl._on_playback_ready(_pb(40.5, updated_at=clock.now))

    clock.now = 102.0
    ctrl._on_playback_ready(_pb(seek_to, updated_at=clock.now))
    assert ctrl._tracker.position_frozen is False
    assert ctrl._tracker.uses_reported_position is True
    assert win.alerts == [], win.alerts

    # 拖完继续 1x 推进：不许因为"刚才跳变过"而判冻结。
    for step in range(3, 8):
        clock.now = 100.0 + step
        ctrl._on_playback_ready(
            _pb(seek_to + (step - 2), updated_at=clock.now)
        )
        assert ctrl._tracker.position_frozen is False, f"第 {step} 拍被误判冻结"
    assert ctrl._tracker.uses_reported_position is True


def test_track_change_drops_the_jitter_freeze(monkeypatch):
    """抖动冻结之后切歌：新曲目的基准与信任状态必须重建，不许带着上一首的冻结。"""
    win, ctrl, clock = _loaded(monkeypatch)
    _jitter_beats(ctrl, clock, base=0.21, steps=4)
    assert ctrl._tracker.position_frozen is True

    clock.now = 110.0
    ctrl._on_playback_ready(Playback(
        track=Track(title=OTHER_KEY[0], artist=OTHER_KEY[1], playing=True),
        position=0.3,
        updated_at=clock.now,
    ))
    ctrl._on_lyrics_ready(OTHER_KEY, Lyrics(lines=LINES))

    assert ctrl._tracker.position_frozen is False, "上一首的冻结结论跟着切歌一起作废"
    assert ctrl._tracker.uses_reported_position is True
    assert ctrl.align_available() is False
    assert win.shown[-1] == ("我在唱《晴天》", "第0句"), win.shown[-1]


# ------------------------------------------------------- 阈值真值表（边界两格）


def test_advance_floor_and_window_are_pinned():
    """两个常量就是真值表的两条腿：3 秒窗口（既有纪律）+ 50 ms 推进下限。"""
    assert mod.FROZEN_POSITION_SECONDS == pytest.approx(3.0)
    assert mod.REPORTED_ADVANCE_FLOOR_SECONDS == pytest.approx(0.05)


def test_window_with_less_than_fifty_milliseconds_of_advance_is_frozen():
    """3 秒窗口里累计只推进 48 ms（1.6% 实时速率）：判冻结，改本地时钟。"""
    t = LyricTracker()
    t.lead = 0.0
    t.load(list(LINES), now=100.0, position=10.0, reported=True)

    position = 10.0
    for step in range(1, 6):                 # 100.5 … 102.5，每拍 +8 ms
        position += 0.008
        assert t.position(100.0 + 0.5 * step, reported=position) == pytest.approx(position)
        assert t.position_frozen is False, f"窗口还没满 3 秒就判了冻结（第 {step} 拍）"

    position += 0.008                       # 103.0：窗口满 3 秒，累计推进 48 ms
    t.position(103.0, reported=position)
    assert t.position_frozen is True
    assert t.uses_reported_position is False
    # 从"最后一次确实动了"的时刻接着走：10.0 + 3 秒 ≈ 13 秒（误差在一个抖动带宽内）。
    assert t.position(103.0) == pytest.approx(13.0, abs=mod.REPORTED_ADVANCE_FLOOR_SECONDS)


def test_window_with_fifty_milliseconds_of_advance_stays_alive():
    """同样慢的爬（每拍 +20 ms）：累计到 50 ms 就重开窗口，永远不判冻结。

    这条钉的是"判据是推进量，不是每拍的差值"：单看每一拍都只有 20 ms（比抖动带宽
    还小），但累计起来播放器确实在走，不许误判。
    """
    t = LyricTracker()
    t.lead = 0.0
    t.load(list(LINES), now=100.0, position=10.0, reported=True)

    position = 10.0
    for step in range(1, 11):                # 100.5 … 105.0，每拍 +20 ms
        position += 0.02
        t.position(100.0 + 0.5 * step, reported=position)
        assert t.position_frozen is False, f"第 {step} 拍被误判冻结"
    assert t.uses_reported_position is True


# ------------------------- 端到端：假 SMTC 会话走完整条生产链路（含外推）


@pytest.fixture
def frozen_now(monkeypatch):
    """把 SMTC 时间戳的"现在"钉住，并清掉"只警告一次"的去重表。"""
    monkeypatch.setattr(np_mod, "_utc_now", lambda: _NOW)
    monkeypatch.setattr(np_mod, "_frozen_logged", set())
    return _NOW


def test_restamped_jittering_session_is_frozen_end_to_end(monkeypatch, frozen_now):
    """端到端：播放器每拍重盖 ``LastUpdatedTime``（0.05 秒前），Position 抖毫秒级。

    采样层（``_read_async`` → ``_extrapolate`` → ``_drop_frozen_position``）看到的是
    **新鲜时间戳**，所以它照旧把 position 交出去（``position`` 不为 ``None``），
    冻结只能由 tracker 判——这正是旧实现漏掉的那一档。用例从 SMTC 字段一路走到
    气泡文案，断言用户真正看见的东西。
    """
    win, ctrl, clock = _controller(monkeypatch, now=100.0)
    first = dataclasses.replace(
        _read(monkeypatch, _Session(position=0.21, end=98.149,
                                    stamp=_stamp(0.05), app_id="QQMusic")),
        updated_at=clock.now,
    )
    assert first.position is not None, "时间戳新鲜：采样层不该把它判成冻结"
    ctrl._on_playback_ready(first)
    ctrl._on_lyrics_ready(KEY, Lyrics(lines=LINES))
    assert win.shown[-1] == ("我在唱《情歌》", "第0句"), win.shown[-1]

    for step in range(1, 31):
        clock.now = 100.0 + step
        playback = dataclasses.replace(
            _read(monkeypatch, _Session(
                position=0.21 + JITTER_MS[step % len(JITTER_MS)],
                end=98.149,
                stamp=_stamp(0.05),          # 每拍都重盖：时间戳永远"新鲜"
                app_id="QQMusic",
            )),
            updated_at=clock.now,
        )
        assert playback.position is not None, "采样层判不出这一档，必须原样交给 tracker"
        ctrl._on_playback_ready(playback)

    assert win.shown[-1] == ("我在唱《情歌》", "第6句"), win.shown[-1]
    assert ctrl._tracker.position_frozen is True
    assert ctrl.align_available() is True
    assert len(win.alerts) == 1, win.alerts

