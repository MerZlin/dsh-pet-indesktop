# -*- coding: utf-8 -*-
"""播放器窗口标题源：9 个已登记播放器 + 统一标题解析 + 不可用原因（4.5 D2.1）。

修复前这一层只认 foobar2000 一个 exe，标题解析也只有 ``parse_foobar_title`` 一个
单播放器入口——扩表之后"剥掉播放器自带的尾巴"和"标题只剩程序名 = 没在播"必须
有统一落点，否则 ``AIMP`` / ``网易云音乐`` 这类空闲标题会被当成歌名一路搜到别人。

全部纯函数/替身用例：不启动播放器、不联网、不碰真实窗口。
"""
from __future__ import annotations

import sys

import pytest

from pet.music import foobar as foobar_playing
from pet.music import players as music_players
from pet.music import title as music_title

# --------------------------------------------------------------- 播放器表


def test_known_music_exes_covers_the_authoritative_nine():
    """识别表 = 四个可启动客户端 + 五个只识别的播放器；与作者线同一份口径。"""
    expected = {
        "cloudmusic.exe",
        "qqmusic.exe",
        "kugou.exe",
        "sodamusic.exe",
        "foobar2000.exe",
        "aimp.exe",
        "winamp.exe",
        "musicbee.exe",
        "itunes.exe",
    }
    assert foobar_playing.KNOWN_MUSIC_EXES == frozenset(expected)


def test_launchable_clients_are_derived_not_copied():
    """可启动的客户端必须来自 ``players.PLAYERS``（键表唯一真源，不许另抄）。

    **每个**注册播放器都要有归宿：要么进窗口标题源（``KNOWN_MUSIC_EXES``），要么在
    ``TITLE_OPAQUE_PLAYER_EXES`` 里**被点名**说明"它不走标题源"——两边都没有就是
    静默漏一个（加播放器时不用改这条用例，漏登记才红）。
    """
    opaque = foobar_playing.TITLE_OPAQUE_PLAYER_EXES
    assert opaque <= {exe.lower() for _n, exe, _d in music_players.PLAYERS.values()}, (
        f"TITLE_OPAQUE_PLAYER_EXES 里有注册表没有的 exe（拼错了？）：{sorted(opaque)}")
    assert not (opaque & foobar_playing.KNOWN_MUSIC_EXES), (
        f"同一个 exe 不能既进标题源又被摘掉：{sorted(opaque & foobar_playing.KNOWN_MUSIC_EXES)}")
    for _name, exe, _dirs in music_players.PLAYERS.values():
        assert exe.lower() in foobar_playing.KNOWN_MUSIC_EXES | opaque, (
            f"{exe} 既不在窗口标题源、也没在 TITLE_OPAQUE_PLAYER_EXES 里说明原因")


def test_video_players_are_deliberately_absent():
    """VLC / mpv / PotPlayer 只看视频为主：收进来会把看视频当成听歌。"""
    for exe in ("vlc.exe", "mpv.exe", "potplayermini64.exe", "potplayer.exe"):
        assert exe not in foobar_playing.KNOWN_MUSIC_EXES


# ------------------------------------------------------------- 标题解析


@pytest.mark.parametrize(
    "title,exe,expected",
    [
        # 播放器把程序名拼在标题尾部：必须剥掉，否则「AIMP」会被当成歌手去搜。
        ("周杰伦 - 晴天 - AIMP", "aimp.exe", ("周杰伦 - 晴天", "周杰伦 - 晴天")),
        ("周杰伦 - 晴天 - Winamp", "winamp.exe", ("周杰伦 - 晴天", "周杰伦 - 晴天")),
        ("晴天 - 周杰伦 - 网易云音乐", "cloudmusic.exe", ("晴天 - 周杰伦", "晴天 - 周杰伦")),
        # 表外 exe（foobar2000 / MusicBee / iTunes）不剥尾巴、不猜布局。
        ("周杰伦 - 晴天", "foobar2000.exe", ("周杰伦 - 晴天", "周杰伦 - 晴天")),
        ("周杰伦 - 晴天", "musicbee.exe", ("周杰伦 - 晴天", "周杰伦 - 晴天")),
        ("周杰伦 - 晴天", "unknown.exe", ("周杰伦 - 晴天", "周杰伦 - 晴天")),
    ],
)
def test_parse_window_title_strips_player_tail(title, exe, expected):
    """统一入口：先按 exe 剥尾巴，再交给同一个内容解析器（顺序不猜）。"""
    assert music_title.parse_window_title(title, exe) == expected


@pytest.mark.parametrize(
    "title,exe",
    [
        # 只剩程序名 = 没在播歌。修复前只有 foobar2000 这一条判据。
        ("AIMP", "aimp.exe"),
        ("aimp v5.30", "aimp.exe"),
        ("Winamp", "winamp.exe"),
        ("网易云音乐", "cloudmusic.exe"),
        ("QQ音乐", "qqmusic.exe"),
        ("酷狗音乐", "kugou.exe"),
        ("汽水音乐", "sodamusic.exe"),
        ("foobar2000 v2.24.1", "foobar2000.exe"),
        ("   ", "aimp.exe"),
    ],
)
def test_parse_window_title_rejects_idle_titles(title, exe):
    """空闲标题一律判"没有曲目"：拿程序名去搜歌词是本模块最要避免的"搜到别人"。"""
    assert music_title.parse_window_title(title, exe) is None


def test_parse_window_title_keeps_song_named_like_the_player(monkeypatch):
    """歌名恰好叫「AIMP」时不许被剥掉半截（只剥完整的一段尾部字面量）。"""
    assert music_title.parse_window_title("AIMP - 某歌手", "aimp.exe") is not None


# --------------------------------------------- read_track_with_source 的归属


def _stub_pids_windows(monkeypatch, rows, windows):
    monkeypatch.setattr(foobar_playing, "player_pids", lambda **kw: tuple(rows))
    monkeypatch.setattr(foobar_playing, "_player_windows", lambda pids: list(windows))


@pytest.mark.skipif(sys.platform != "win32", reason="播放器窗口标题源仅 Windows")
def test_read_track_attributes_the_playing_player(monkeypatch):
    """多播放器同开时带上**真实 exe**：诊断能看到是哪台播放器给的曲目。"""
    _stub_pids_windows(
        monkeypatch,
        [(100, "aimp.exe"), (200, "foobar2000.exe")],
        [(100, "AIMP"), (200, "周杰伦 - 晴天")],
    )

    found = foobar_playing.read_track_with_source("")

    assert found.found is True
    assert found.exe == "foobar2000.exe"
    assert (found.title, found.artist) == ("周杰伦 - 晴天", "周杰伦 - 晴天")


@pytest.mark.skipif(sys.platform != "win32", reason="播放器窗口标题源仅 Windows")
def test_read_track_prefers_the_parseable_window(monkeypatch):
    """空闲窗口（只剩程序名）不参与竞争：能解析出曲目的那条胜出。"""
    _stub_pids_windows(
        monkeypatch,
        [(100, "aimp.exe")],
        [(100, "周杰伦 - 晴天 - AIMP"), (100, "AIMP")],
    )

    found = foobar_playing.read_track_with_source("")
    assert found.pair() == ("周杰伦 - 晴天", "周杰伦 - 晴天")


# --------------------------------------------------------- 不可用原因（人话）


def test_unavailable_reason_on_non_windows(monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    assert "仅 Windows" in foobar_playing.window_unavailable_reason()


@pytest.mark.skipif(sys.platform != "win32", reason="播放器窗口标题源仅 Windows")
def test_unavailable_reason_without_psutil(monkeypatch):
    monkeypatch.setitem(sys.modules, "psutil", None)
    assert "psutil" in foobar_playing.window_unavailable_reason()


@pytest.mark.skipif(sys.platform != "win32", reason="播放器窗口标题源仅 Windows")
def test_unavailable_reason_without_players(monkeypatch):
    monkeypatch.setattr(foobar_playing, "player_pids", lambda **kw: ())
    assert "没有检测到" in foobar_playing.window_unavailable_reason()


@pytest.mark.skipif(sys.platform != "win32", reason="播放器窗口标题源仅 Windows")
def test_unavailable_reason_when_titles_carry_no_track(monkeypatch):
    _stub_pids_windows(monkeypatch, [(100, "aimp.exe")], [(100, "AIMP")])
    found = foobar_playing.read_track_with_source("")
    assert found.found is False
    assert "没有可识别的曲目" in found.reason


def test_gap_reason_is_logged_once_per_reason(monkeypatch, caplog):
    """同一原因只记一条：这一层每秒一拍，刷屏的日志等于没有日志。"""
    monkeypatch.setattr(foobar_playing, "player_pids", lambda **kw: ())
    monkeypatch.setattr(foobar_playing, "_player_windows", lambda pids: [])
    foobar_playing.reset_pid_cache()

    with caplog.at_level("INFO", logger=foobar_playing.log.name):
        foobar_playing.read_track_with_source("")
        foobar_playing.read_track_with_source("")

    assert len([r for r in caplog.records if "窗口标题源" in r.getMessage()]) == 1
