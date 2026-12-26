# -*- coding: utf-8 -*-
"""窗口标题源 + 逐进程音频会话佐证：谁真的在出声才认谁（B1）。

窗口标题是**字符串**，它看不出播放状态——``foobar2000`` 开着没播时窗口还挂着上一首，
照它取词就是用户报过的"停止后仍显示上一首"。逐进程 WASAPI 会话是唯一能反驳它的
系统级证据：该进程的会话是不是 ``active``、有没有被静音。

三条口径必须同时成立（缺一条就是"要么误判、要么把歌词冻死"）：

1. **有直接证据才否认**：该 exe 的会话全被静音、或全部不是 ``active`` → 不认作在播；
2. **没有该 exe 的会话时不否认**：独占输出、蓝牙、虚拟声卡都会让会话看不见，而
   "看不见"不是"没在出声"。此时保持原有语义（按标题认定），理由写明——这正是
   "音频会话不可用不能误判静音并永久冻结歌词"那条反例；
3. **音频证据整体不可用（非 Windows / 缺 pycaw / 探针没跑 / 缓存过期）时行为一位
   不变**：降级只能是"少一份佐证"，不能变成"多一条否决"。

全部替身用例：不启动播放器、不碰真实窗口与音频设备。
"""
from __future__ import annotations

import sys

import pytest

from pet.music import audio_sessions as A
from pet.music import foobar as foobar_playing


def _session(pid=200, exe="foobar2000.exe", state="active", muted=False, peak=0.2):
    return A.AudioSession(pid=pid, exe=exe, state=state, muted=muted, peak=peak)


def _stub_pids_windows(monkeypatch, rows, windows):
    monkeypatch.setattr(foobar_playing, "player_pids", lambda **kw: tuple(rows))
    monkeypatch.setattr(foobar_playing, "_player_windows", lambda pids: list(windows))


@pytest.fixture(autouse=True)
def _playable_window(monkeypatch):
    _stub_pids_windows(
        monkeypatch,
        [(200, "foobar2000.exe")],
        [(200, "周杰伦 - 晴天")],
    )


# ------------------------------------------------------------ 佐证的三条口径


@pytest.mark.skipif(sys.platform != "win32", reason="播放器窗口标题与音频会话源仅 Windows")
def test_active_unmuted_player_is_accepted(monkeypatch):
    """会话 active、没静音：照常给曲目（这条是主路径，必须与改动前一致）。"""
    found = foobar_playing.read_track_with_source(
        "", audio=(_session(),), audio_available=True
    )
    assert found.found is True
    assert found.pair() == ("周杰伦 - 晴天", "周杰伦 - 晴天")


@pytest.mark.skipif(sys.platform != "win32", reason="播放器窗口标题与音频会话源仅 Windows")
def test_muted_player_is_not_accepted(monkeypatch):
    """播放器自己被静音：会话仍挂 active、端点总峰值也可能不为 0（别的东西在响），
    只有 ``mute`` 这一维能作证"它没在出声"。"""
    found = foobar_playing.read_track_with_source(
        "", audio=(_session(muted=True),), audio_available=True
    )
    assert found.found is False
    assert "静音" in found.reason


@pytest.mark.skipif(sys.platform != "win32", reason="播放器窗口标题与音频会话源仅 Windows")
def test_inactive_session_is_not_accepted(monkeypatch):
    """停止播放后会话常留在 inactive：这一格正是"停止后仍显示上一首"的根因。"""
    found = foobar_playing.read_track_with_source(
        "", audio=(_session(state="inactive"),), audio_available=True
    )
    assert found.found is False
    assert "active" in found.reason


def test_expired_session_is_not_accepted(monkeypatch):
    found = foobar_playing.read_track_with_source(
        "", audio=(_session(state="expired"),), audio_available=True
    )
    assert found.found is False


@pytest.mark.skipif(sys.platform != "win32", reason="播放器窗口标题与音频会话源仅 Windows")
def test_player_without_any_audio_session_is_still_accepted(monkeypatch):
    """该 exe 不在会话表**不构成否认**：独占输出 / 蓝牙 / 虚拟声卡都会让会话看不见，
    而"看不见"不是"没在出声"（否则一次独占就永久没歌词）。"""
    found = foobar_playing.read_track_with_source(
        "", audio=(_session(pid=9, exe="chrome.exe"),), audio_available=True
    )
    assert found.found is True


@pytest.mark.skipif(sys.platform != "win32", reason="播放器窗口标题与音频会话源仅 Windows")
def test_empty_audio_rows_do_not_deny_and_do_not_start_anything(monkeypatch):
    """"枚举成功但一条会话都没有"同样不构成对该进程的否认。"""
    found = foobar_playing.read_track_with_source("", audio=(), audio_available=True)
    assert found.found is True


@pytest.mark.skipif(sys.platform != "win32", reason="播放器窗口标题与音频会话源仅 Windows")
def test_unavailable_audio_evidence_keeps_the_old_behaviour(monkeypatch):
    """音频证据不可用（非 Windows / 缺 pycaw / 缓存过期）：行为一位不变。"""
    found = foobar_playing.read_track_with_source("", audio=(), audio_available=False)
    assert found.found is True
    legacy = foobar_playing.read_track_with_source("")
    assert legacy.pair() == found.pair()


# ------------------------------------------------------- 多会话 / 多播放器


@pytest.mark.skipif(sys.platform != "win32", reason="播放器窗口标题与音频会话源仅 Windows")
def test_multiple_sessions_must_all_be_silent_to_deny(monkeypatch):
    """同一 exe 多个会话时只要有一条真的在出声就不否认（防主进程/服务进程误伤）。"""
    rows = (_session(pid=200, state="inactive"), _session(pid=201, state="active"))
    found = foobar_playing.read_track_with_source("", audio=rows, audio_available=True)
    assert found.found is True

    rows = (_session(pid=200, muted=True), _session(pid=201, muted=True))
    found = foobar_playing.read_track_with_source("", audio=rows, audio_available=True)
    assert found.found is False


@pytest.mark.skipif(sys.platform != "win32", reason="播放器窗口标题与音频会话源仅 Windows")
def test_another_player_can_still_supply_the_track(monkeypatch):
    """一台被否认、另一台在出声：曲目由在出声的那台给（不是整条链放弃）。"""
    _stub_pids_windows(
        monkeypatch,
        [(200, "foobar2000.exe"), (300, "aimp.exe")],
        [(200, "周杰伦 - 晴天"), (300, "陈奕迅 - 富士山下 - AIMP")],
    )
    rows = (
        _session(pid=200, state="inactive"),
        _session(pid=300, exe="aimp.exe", state="active"),
    )
    found = foobar_playing.read_track_with_source(
        "", audio=rows, audio_available=True
    )
    assert found.found is True
    assert found.exe == "aimp.exe"


@pytest.mark.skipif(sys.platform != "win32", reason="播放器窗口标题与音频会话源仅 Windows")
def test_denial_reason_names_the_process(monkeypatch):
    """被否认时理由必须点名是哪台播放器、为什么——否则用户只看到"没歌词了"。"""
    found = foobar_playing.read_track_with_source(
        "", audio=(_session(muted=True),), audio_available=True
    )
    assert "foobar2000.exe" in found.reason


# --------------------------------------------------------------- 兼容读法


@pytest.mark.skipif(sys.platform != "win32", reason="播放器窗口标题与音频会话源仅 Windows")
def test_read_track_compat_signature_unchanged():
    """``read_track(title_format)`` 是既有调用点的兼容读法，签名不许变。"""
    assert foobar_playing.read_track("") == ("周杰伦 - 晴天", "周杰伦 - 晴天")


# ------------------------------------------------- SMTC 窗口源如何拿到这份佐证


def test_window_source_receives_the_audio_evidence(monkeypatch):
    """链路：``now_playing._read_foobar_playback`` 把逐进程证据交给窗口标题源。

    少了这一步，佐证闸门（本文件上半部分）在产品里永远拿到空证据——测试全绿、
    行为没变，正是"看起来修好了"的那类假绿。
    """
    from pet.music import detect as music_detect
    from pet.music import now_playing

    seen: dict = {}

    def fake_read(title_format="", *, audio=(), audio_available=False):
        seen["audio"] = tuple(audio)
        seen["audio_available"] = audio_available
        return foobar_playing.WindowTrack(exe="foobar2000.exe", title="晴天")

    monkeypatch.setattr(foobar_playing, "read_track_with_source", fake_read)
    monkeypatch.setattr(
        music_detect, "audio_evidence", lambda allow_start=True: ((_session(),), True, "")
    )

    playback = now_playing._read_foobar_playback(True, "")

    assert playback is not None and playback.track.title == "晴天"
    assert seen["audio_available"] is True
    assert [row.exe for row in seen["audio"]] == ["foobar2000.exe"]


def test_window_source_degrades_when_audio_evidence_fails(monkeypatch):
    """取证本身抛异常时按"没有佐证"降级：不许把整条歌词源打死。"""
    from pet.music import detect as music_detect
    from pet.music import now_playing

    def boom(allow_start=True):
        raise RuntimeError("probe unavailable")

    monkeypatch.setattr(music_detect, "audio_evidence", boom)
    monkeypatch.setattr(
        foobar_playing,
        "read_track_with_source",
        lambda title_format="", *, audio=(), audio_available=False: foobar_playing.WindowTrack(
            exe="foobar2000.exe", title="晴天"
        ),
    )

    playback = now_playing._read_foobar_playback(True, "")
    assert playback is not None
