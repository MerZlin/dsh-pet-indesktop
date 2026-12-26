# -*- coding: utf-8 -*-
"""「一条真相」接线回归：唱歌动画与歌词气泡读**同一次判定**。

``pet/music/recognize.py`` 的判定表由 ``tests/test_music_recognize.py`` 逐行钉住；
本文件钉的是**接线**——两个消费者真的读它，而且读的是同一份事实：

1. 唱歌链：``window_alerts.check_music_sing`` → ``detect.is_music_playing()``
   → ``recognize.decide().playing``；
2. 歌词链：``MusicLyricController._on_playback_ready`` → ``detect.decide()``
   → ``Decision.silent``（有正面证据的静音才许冻结）。

为什么这些用例不能省：判定表再对，只要有一个消费者还自己推一遍，两处就又会给出
相反结论——那正是本批要修的缺陷形态（系统静音时歌词照滚、桌宠不唱）。

全部离线：不联网（取词线程打桩）、不碰真实音频设备（只替换 ``_get_meter`` 这个
OS 边界）、不启动任何播放器。
"""
from __future__ import annotations

import sys
import time

import pytest
from PySide6.QtCore import QObject

from pet.music import detect as music_detect
from pet.music import lyric_controller as mod
from pet.music import now_playing
from pet.music import recognize as music_recognize
from pet.music.lyric import LyricLine

LINES = [
    LyricLine(0.0, "A"),
    LyricLine(5.0, "B"),
    LyricLine(10.0, "C"),
    LyricLine(15.0, "D"),
]


# ----------------------------------------------------------------- 替身


class _Clock:
    def __init__(self, now: float = 100.0) -> None:
        self.now = now

    def monotonic(self) -> float:
        return self.now


class _SongWindow(QObject):
    """最小窗口替身：控制器只用到这几个 seam（必须是 QObject——它当 parent）。"""

    _alert_current = None
    _sticky_bubble_active = False
    _speech_bubble = None

    def __init__(self) -> None:
        super().__init__()
        self.cfg: dict = {}
        self.shown: list[tuple[str, str]] = []

    def show_bubble(self, text, duration_ms=3200, subtitle=None, **kw):
        self.shown.append((subtitle or "", text))

    def hold_bubble(self, seconds=0.0):
        pass

    def isVisible(self):
        return True

    @property
    def last_text(self) -> str:
        return self.shown[-1][1] if self.shown else ""


class _Meter:
    def __init__(self, value: float) -> None:
        self._value = value

    def GetPeakValue(self) -> float:
        return self._value


def _prime_peak(monkeypatch, value: float) -> None:
    """喂一拍峰值缓存（探针跑过一轮的等价姿势；主线程不碰 COM）。"""
    music_detect.reset_peak_probe()
    monkeypatch.setattr(music_detect, "_get_meter", lambda: _Meter(value))
    music_detect.refresh_peak_once()


def _stub_session(monkeypatch, state: str) -> None:
    monkeypatch.setattr(
        music_detect,
        "session_evidence",
        lambda allow_browser=None: (state, "测试替身：会话证据已钉死。"),
    )


@pytest.fixture(autouse=True)
def _clean_probe():
    music_detect.reset_peak_probe()
    yield
    music_detect.reset_peak_probe()


def _playback(position=None, *, playing=True, title="夜曲", artist="周杰伦"):
    return now_playing.Playback(
        track=now_playing.Track(title=title, artist=artist, playing=playing),
        position=position,
        updated_at=0.0,
    )


def _controller(monkeypatch, *, now: float = 100.0):
    """控制器 + 已装载歌词 + 假时钟（取词线程打桩，保持离线）。"""
    clock = _Clock(now)
    monkeypatch.setattr(mod, "time", clock)
    win = _SongWindow()
    ctrl = mod.MusicLyricController(win)
    monkeypatch.setattr(ctrl, "_fetch_worker", lambda *a, **k: None)
    ctrl._current_key = ("夜曲", "周杰伦")
    ctrl._primed = True
    ctrl._title_line = "我在唱《夜曲》"
    ctrl._tracker.lead = 0.0
    ctrl._tracker.load(list(LINES), now=now, position=0.0)
    return win, ctrl, clock


# --------------------------------------------------- 矛盾实例 1：静音在放


@pytest.mark.skipif(sys.platform != "win32", reason="输出音频峰值读取仅 Windows")
def test_silent_output_with_playing_session_stops_singing(monkeypatch):
    """会话说在播、系统没有声音：唱歌不许继续（修复前的唱歌侧本来就不唱）。"""
    _prime_peak(monkeypatch, 0.0)
    _stub_session(monkeypatch, music_recognize.SESSION_PLAYING)

    decision = music_detect.decide()
    assert decision.audio == music_recognize.AUDIO_SILENT
    assert decision.status == music_recognize.STATUS_PAUSED
    assert decision.soft_paused is True, "峰值判暂停必须带迟滞标记"
    assert music_detect.is_music_playing() is False


@pytest.mark.skipif(sys.platform != "win32", reason="输出音频峰值读取仅 Windows")
def test_silent_output_with_playing_session_freezes_lyrics(monkeypatch):
    """同一份事实下歌词也不许换行——这是本批统一掉的**真实矛盾**。

    修复前：峰值说没声音 → 桌宠不唱；SMTC 曲目说在播 → 歌词每拍照滚。用户看到
    "桌宠不唱、歌词还在换"。
    """
    _prime_peak(monkeypatch, 0.0)
    _stub_session(monkeypatch, music_recognize.SESSION_PLAYING)
    win, ctrl, clock = _controller(monkeypatch)

    assert music_detect.is_music_playing() is False, "前提：唱歌侧已经判不在唱"

    ctrl._on_playback_ready(_playback(1.0))
    assert win.last_text == "A", win.shown
    # 第一拍静音还在迟滞窗口内（SOFT_PAUSE_CONFIRM_TICKS=2 拍才采信）
    clock.now += 1.0
    ctrl._on_playback_ready(_playback(6.0))
    assert win.last_text == "A", f"第二拍静音必须冻结歌词，不许滚到 B：{win.shown}"

    # 第三拍仍然没声音：继续冻结（不是"拍一下又走"）
    clock.now += 1.0
    ctrl._on_playback_ready(_playback(11.0))
    assert win.last_text == "A", win.shown


def test_audible_output_advances_lyrics(monkeypatch):
    """对照：有声音时歌词照常跟着上报位置走（不是把歌词整体冻住）。"""
    _prime_peak(monkeypatch, 0.5)
    _stub_session(monkeypatch, music_recognize.SESSION_PLAYING)
    win, ctrl, clock = _controller(monkeypatch)

    ctrl._on_playback_ready(_playback(1.0))
    assert win.last_text == "A", win.shown
    clock.now += 1.0
    ctrl._on_playback_ready(_playback(6.0))
    assert win.last_text == "B", win.shown


@pytest.mark.skipif(sys.platform != "win32", reason="输出音频峰值读取仅 Windows")
def test_silence_recovers_when_sound_returns(monkeypatch):
    """静音结束就接着走：冻结不是单向门（迟滞计数器要复位）。"""
    _prime_peak(monkeypatch, 0.0)
    _stub_session(monkeypatch, music_recognize.SESSION_PLAYING)
    win, ctrl, clock = _controller(monkeypatch)

    ctrl._on_playback_ready(_playback(1.0))
    clock.now += 1.0
    ctrl._on_playback_ready(_playback(6.0))
    assert win.last_text == "A", win.shown

    _prime_peak(monkeypatch, 0.5)  # 又有声音了
    clock.now += 1.0
    ctrl._on_playback_ready(_playback(11.0))
    assert win.last_text == "C", f"恢复出声后必须跟上当前位置：{win.shown}"


# --------------------------------------------- 矛盾实例 2：开着播放器没在播


def test_stopped_player_does_not_advance_lyrics_even_with_sound(monkeypatch):
    """曲目自己说暂停时，声音来自别处也不许推进歌词（会话说没有在播会话）。

    这一支是修复前就对的（``track.playing is False`` 已冻结），用例留在这里是
    **防回归**：统一判定后仍以"曲目暂停"为准，不许因为峰值高就往前滚。
    """
    _prime_peak(monkeypatch, 0.5)
    _stub_session(monkeypatch, music_recognize.SESSION_IDLE)
    win, ctrl, clock = _controller(monkeypatch)

    ctrl._on_playback_ready(_playback(1.0))
    assert win.last_text == "A", win.shown
    clock.now += 1.0
    ctrl._on_playback_ready(_playback(11.0, playing=False))
    assert win.last_text == "A", win.shown


# ----------------------------------------------------------- 接线本身的契约


@pytest.mark.skipif(sys.platform != "win32", reason="输出音频峰值读取仅 Windows")
@pytest.mark.parametrize(
    "peak,session,expected_playing",
    [
        (0.5, music_recognize.SESSION_PLAYING, True),
        (0.5, music_recognize.SESSION_IDLE, True),
        (0.5, music_recognize.SESSION_VETOED, False),
        (0.0, music_recognize.SESSION_PLAYING, False),
        (0.0, music_recognize.SESSION_IDLE, False),
    ],
)
def test_singing_gate_reads_the_single_decision(
    monkeypatch, peak, session, expected_playing
):
    """唱歌门的答案就是 ``decide().playing``（不是它自己再拼一遍规则）。"""
    _prime_peak(monkeypatch, peak)
    _stub_session(monkeypatch, session)

    decision = music_detect.decide()
    assert decision.playing is expected_playing
    assert music_detect.is_music_playing() is expected_playing
    assert music_detect.last_decision() == decision, "门与诊断面读的是同一次判定"


def test_lyrics_path_never_starts_the_peak_probe(monkeypatch):
    """歌词链路只借用已有证据：**不**因为开歌词就多一条常驻 COM 轮询。

    关掉唱歌动画的用户不该被歌词功能默默拉起一条 1Hz 的峰值采样线程。
    """
    music_detect.reset_peak_probe()
    monkeypatch.setattr(music_detect, "_get_meter", lambda: _Meter(0.5))
    _stub_session(monkeypatch, music_recognize.SESSION_PLAYING)
    win, ctrl, clock = _controller(monkeypatch)

    ctrl._on_playback_ready(_playback(1.0))
    clock.now += 1.0
    ctrl._on_playback_ready(_playback(6.0))

    assert music_detect._peak_thread is None, "歌词链路不许拉起峰值探针"
    # 没有音频证据 → 判定交回会话（在播），歌词照常推进：与修复前行为一致。
    decision = music_detect.decide(allow_start=False)
    assert decision.audio == music_recognize.AUDIO_UNAVAILABLE
    assert decision.playing is True
    assert win.last_text == "B", win.shown


def test_decision_layer_failure_keeps_lyrics_alive(monkeypatch):
    """判定层故障不许把歌词一起打死：fail-open 到"只看曲目状态"。"""
    monkeypatch.setattr(
        music_detect,
        "decide",
        lambda **kw: (_ for _ in ()).throw(RuntimeError("boom")),
    )
    win, ctrl, clock = _controller(monkeypatch)

    ctrl._on_playback_ready(_playback(1.0))
    clock.now += 1.0
    ctrl._on_playback_ready(_playback(6.0))
    assert win.last_text == "B", win.shown
