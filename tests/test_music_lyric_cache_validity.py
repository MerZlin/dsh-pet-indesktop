# -*- coding: utf-8 -*-
"""歌词缓存的**交付有效性**：正文不是这次请求的那首歌，就不许交出去（#460）。

报告者（#460）贴出 49 条缓存条目，其中有"正在放《下雨天》、气泡里是《我回来了》"
这一类：缓存键是对的（``title+artist``），正文是同歌手另一首的。修复前有两处
缺一不可的窟窿：

1. **写侧只记请求、不记出处**。``_write_cache`` 落盘的 ``title``/``artist`` 是
   **请求值**，所以回读就算比这两个字段也永远"一致"——"同歌手另一首"这个形态
   在条目里根本不可观测，只能靠**源自己回报**的曲名/歌手当证据。
2. **读侧只看版本号**。``_read_cache`` 只判 ``v == _CACHE_VERSION``，正文逐字
   不校验：一次错误命中落盘之后就永久复用。

v3 版本号把 v4.4.0（写 ``v=2``）那批错缓存整体判成 miss，所以**报告的症状对
升级用户已经闭合**——这条用本文件前两条用例钉住（预测绿，反例是"作废之后不重取"
与本该照常命中的条目）。剩下的是第 2 条：本判据落地后写出的条目带出处
（``source_title`` / ``source_artist``），回读把它当"又来了一条候选"交给**新鲜
查询那个函数**（``_rank_candidates``，同一套阈值、同一套歌手资格）再判一次；
判不下来就按 miss 交回 ``fetch_lyrics`` 重取。

本文件的红→绿分工（RED 用 ``.scratch/harness-audit-fix-20261127-171434/
issue460-457/lyric.py.orig`` 复原旧实现即可复现，见文件末"复现 RED"）：

- 绿（回归，``#460`` 已闭合的那一半）：v2 旧条目 miss → 真去重取并覆盖；
  正确条目不被牵连、两条文件都留着；纯音乐 / 罗马化条目照常命中。
- 红→绿（本次守卫）：读侧——盘上条目写着"出自同歌手另一首 / 另一个歌手"时
  **不许交付**（旧实现把错正文当命中交出去）；写侧——落盘的出处必须是**源回报**
  的曲名/歌手，不是请求值。
- 绿的容差反例：``稻香 (Live)`` 这类同曲不同版本照常命中（判据自带 0.85），
  别把"同曲不同版本"当成错配；没有出处的条目也不许判死。

**已知边界**（刻意不做）：lrclib 的 ``/api/get`` 是一问一答、没有候选列表，本仓
也没有它返回体字段的实测记录，所以 lrclib 落盘的条目没有出处（不可复验，照常
命中）。它没有"同歌手另一首"这条错配路径，因此不受守卫保护也不构成缺口。

全部用例不联网、不 sleep：网络边界换成模块内替身，磁盘用 ``tmp_path``。
"""
from __future__ import annotations

import json
from pathlib import Path

from pet.music import lyric as music_lyric
from pet.music.lyric import Lyrics, LyricLine

REQ_TITLE = "下雨天"
REQ_ARTIST = "南拳妈妈"
#: 同一歌手的另一首（报告里"气泡里唱的不是放的歌"的那个形态）。
OTHER_TITLE = "我回来了"


# ------------------------------------------------------------------ 夹具/工具
def _pin_cache(monkeypatch, tmp_path: Path) -> Path:
    """缓存目录钉到 ``tmp_path``（不写用户数据目录，也不读它）。"""
    monkeypatch.setattr(music_lyric, "cache_dir", lambda: tmp_path)
    return tmp_path


def _only_entry(tmp_path: Path) -> Path:
    entries = sorted(tmp_path.glob("*.json"))
    assert len(entries) == 1, entries
    return entries[0]


def _rewrite_entry(path: Path, **changes) -> None:
    data = json.loads(path.read_text(encoding="utf-8"))
    data.update(changes)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def _hand_write_entry(
    title: str,
    artist: str,
    body: list[str],
    *,
    source_title: str | None = None,
    source_artist: str | None = None,
) -> Path:
    """按**盘上格式**直接写一条缓存条目（不经写侧，专钉读侧判据）。

    读侧判据必须能被一条"就长在盘上"的记录验证：否则写侧一改，读侧用例会跟着
    一起绿/一起红，说不清是谁在守约定。
    """
    payload = {
        "v": music_lyric._CACHE_VERSION,
        "title": title,
        "artist": artist,
        "fetched_at": 0.0,
        "instrumental": False,
        "romanized": False,
        "lines": [[float(index), text] for index, text in enumerate(body, 1)],
    }
    if source_title is not None:
        payload["source_title"] = source_title
    if source_artist is not None:
        payload["source_artist"] = source_artist
    path = music_lyric._cache_path(title, artist)
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return path


def _body(lyrics: Lyrics | None) -> list[str]:
    return [] if lyrics is None else [line.text for line in lyrics.lines]


# --------------------------------------- 1. v2 旧条目：已闭合的那一半（绿）
def test_old_version_entry_with_another_songs_body_is_not_served(monkeypatch, tmp_path):
    """v4.4.0 落盘的是 ``v=2``：那批错缓存在当前构建里必须整体读不中。

    这是"报告症状对升级用户已闭合"的机器证据，也是对分诊报告里"旧错缓存可能
    继续展示"一句的修正——不是每条旧错缓存都要靠正文复验才拦得住。
    """
    _pin_cache(monkeypatch, tmp_path)
    entry = _hand_write_entry(REQ_TITLE, REQ_ARTIST, ["我回来了的第一句"])
    _rewrite_entry(entry, v=2)

    assert music_lyric._read_cache(REQ_TITLE, REQ_ARTIST) is None


def test_old_version_entry_makes_fetch_lyrics_refetch_and_rewrite(monkeypatch, tmp_path):
    """版本判成 miss 之后必须**真的去取**，并把正文写回同一个键。"""
    _pin_cache(monkeypatch, tmp_path)
    _rewrite_entry(_hand_write_entry(REQ_TITLE, REQ_ARTIST, ["我回来了的第一句"]), v=2)

    calls: list[tuple[str, str]] = []

    def _source(title, artist, **kwargs):
        calls.append((title, artist))
        return Lyrics(lines=(LyricLine(1.0, "下雨天的第一句"),))

    monkeypatch.setattr(music_lyric, "_SOURCES", (("qq", _source),))

    got = music_lyric.fetch_lyrics(REQ_TITLE, REQ_ARTIST, use_cache=True)

    assert calls == [(REQ_TITLE, REQ_ARTIST)], "版本 miss 必须重新取词"
    assert _body(got) == ["下雨天的第一句"]
    assert _body(music_lyric._read_cache(REQ_TITLE, REQ_ARTIST)) == ["下雨天的第一句"], (
        "重取的结果必须覆盖掉那条旧条目")


def test_correct_entry_is_not_deleted_by_a_neighbouring_version_miss(monkeypatch, tmp_path):
    """一条作废不许牵连另一条：正确条目仍读得出，两条文件都还在。"""
    _pin_cache(monkeypatch, tmp_path)
    good = _hand_write_entry(REQ_TITLE, REQ_ARTIST, ["下雨天的第一句"])
    stale = _hand_write_entry(OTHER_TITLE, REQ_ARTIST, ["我回来了的第一句"])
    _rewrite_entry(stale, v=2)

    assert music_lyric._read_cache(OTHER_TITLE, REQ_ARTIST) is None
    assert _body(music_lyric._read_cache(REQ_TITLE, REQ_ARTIST)) == ["下雨天的第一句"]
    assert good.is_file(), "版本 miss 不是删除动作：正确条目必须原样留着"
    assert stale.is_file(), "读不中也不许顺手删（排查现场要留着）"


# ------------------------------- 2. 反例：判据不许把正常条目一起判死（绿）
def test_instrumental_entry_still_hits(monkeypatch, tmp_path):
    """纯音乐条目的正文是空的：只认 lines 会让它每次都重打三个源。"""
    _pin_cache(monkeypatch, tmp_path)
    music_lyric._write_cache(REQ_TITLE, REQ_ARTIST, Lyrics(instrumental=True))

    got = music_lyric._read_cache(REQ_TITLE, REQ_ARTIST)

    assert got is not None and got.instrumental is True and got.lines == ()


def test_romanized_entry_still_hits_and_keeps_its_flag(monkeypatch, tmp_path):
    """罗马化标记必须跟着缓存走，否则拼音版会被当成原文压住中文歌词。"""
    _pin_cache(monkeypatch, tmp_path)
    music_lyric._write_cache(
        REQ_TITLE, REQ_ARTIST,
        Lyrics(lines=(LyricLine(1.0, "xia yu tian"),), romanized=True),
    )

    got = music_lyric._read_cache(REQ_TITLE, REQ_ARTIST)

    assert got is not None and got.romanized is True


def test_entry_without_provenance_is_still_served(monkeypatch, tmp_path):
    """没有出处的条目照常命中：不可复验不等于不可信（不许再作废一次旧缓存）。"""
    _pin_cache(monkeypatch, tmp_path)
    _hand_write_entry(REQ_TITLE, REQ_ARTIST, ["下雨天的第一句"])

    assert _body(music_lyric._read_cache(REQ_TITLE, REQ_ARTIST)) == ["下雨天的第一句"]


def test_live_version_of_the_same_song_still_hits(monkeypatch, tmp_path):
    """同曲不同版本（``(Live)`` 之类）是同一首歌，不许判成错配。"""
    _pin_cache(monkeypatch, tmp_path)
    _hand_write_entry(
        REQ_TITLE, REQ_ARTIST, ["下雨天的第一句"],
        source_title=f"{REQ_TITLE} (Live)", source_artist=REQ_ARTIST,
    )

    assert _body(music_lyric._read_cache(REQ_TITLE, REQ_ARTIST)) == ["下雨天的第一句"]


# --------------------------------- 3. 写侧：出处必须来自源，不是请求（红→绿）
def test_written_entry_records_which_song_the_source_returned(monkeypatch, tmp_path):
    """落盘的出处是**源回报**的曲名/歌手——回读才可能发现"同歌手另一首"。"""
    _pin_cache(monkeypatch, tmp_path)
    music_lyric._write_cache(
        REQ_TITLE, REQ_ARTIST,
        Lyrics(
            lines=(LyricLine(1.0, "我回来了的第一句"),),
            source_title=OTHER_TITLE,
            source_artist=REQ_ARTIST,
        ),
    )

    data = json.loads(_only_entry(tmp_path).read_text(encoding="utf-8"))
    assert data["source_title"] == OTHER_TITLE
    assert data["source_artist"] == REQ_ARTIST
    assert data["title"] == REQ_TITLE, "请求值字段的口径不变（键仍按它算）"


def test_qq_records_the_winning_candidates_own_title(monkeypatch):
    """QQ 的出处 = 胜出候选自称的曲名——**不是**请求值（否则这个证据永远为真）。"""
    def _get(url, **kwargs):
        if "client_search_cp" in url:
            return {"data": {"song": {"list": [{
                "songmid": "m1",
                "songname": "稻香 (Live)",
                "singer": [{"name": "周杰伦"}],
                "albumname": "魔杰座",
                "interval": 223,
            }]}}}
        assert "songmid=m1" in url, url
        return {"lyric": "[00:01.00]正文"}

    monkeypatch.setattr(music_lyric, "_http_get_json", _get)

    lyrics = music_lyric._fetch_from_qq("稻香", "周杰伦")

    assert _body(lyrics) == ["正文"]
    assert lyrics.source_title == "稻香 (Live)"
    assert lyrics.source_artist == "周杰伦"


def test_netease_records_the_winning_candidates_own_title(monkeypatch):
    """网易云同口径（它是最后兜底，错配一样会被落盘永久复用）。"""
    def _get(url, **kwargs):
        if "cloudsearch" in url:
            return {"result": {"songs": [{
                "id": 7,
                "name": "稻香 (Live)",
                "ar": [{"name": "周杰伦"}],
                "al": {"name": "魔杰座"},
                "dt": 223000,
            }]}}
        assert "id=7" in url, url
        return {"lrc": {"lyric": "[00:01.00]正文"}}

    monkeypatch.setattr(music_lyric, "_http_get_json", _get)

    lyrics = music_lyric._fetch_from_netease("稻香", "周杰伦")

    assert _body(lyrics) == ["正文"]
    assert lyrics.source_title == "稻香 (Live)"
    assert lyrics.source_artist == "周杰伦"


# -------------------------------------- 4. 读侧守卫：不一致就不许交付（红→绿）
def test_entry_whose_recorded_title_is_another_song_is_not_delivered(monkeypatch, tmp_path):
    """#460 本体：键对、正文是**同歌手另一首**的条目，回读必须判 miss。

    RED（旧实现）：本用例读到的是 ``["我回来了的第一句"]``——错歌词被当成命中
    交出去，而且再也不会被覆盖。
    """
    _pin_cache(monkeypatch, tmp_path)
    _hand_write_entry(
        REQ_TITLE, REQ_ARTIST, ["我回来了的第一句"],
        source_title=OTHER_TITLE, source_artist=REQ_ARTIST,
    )

    assert music_lyric._read_cache(REQ_TITLE, REQ_ARTIST) is None, (
        f"缓存正文出自同歌手的《{OTHER_TITLE}》，不许交付给《{REQ_TITLE}》")


def test_entry_whose_recorded_artist_is_another_singer_is_not_delivered(monkeypatch, tmp_path):
    """歌手维度同样要复验（键里写着 A，正文出自 B → 一样是错的交付）。"""
    _pin_cache(monkeypatch, tmp_path)
    _hand_write_entry(
        REQ_TITLE, REQ_ARTIST, ["别人唱的同一首"],
        source_title=REQ_TITLE, source_artist="五月天",
    )

    assert music_lyric._read_cache(REQ_TITLE, REQ_ARTIST) is None


def test_fetch_lyrics_does_not_deliver_a_cached_body_from_another_song(monkeypatch, tmp_path):
    """交付层判据：``fetch_lyrics`` 不许把那条错正文交出去，必须重新取。"""
    _pin_cache(monkeypatch, tmp_path)
    _hand_write_entry(
        REQ_TITLE, REQ_ARTIST, ["我回来了的第一句"],
        source_title=OTHER_TITLE, source_artist=REQ_ARTIST,
    )

    calls: list[tuple[str, str]] = []

    def _source(title, artist, **kwargs):
        calls.append((title, artist))
        return Lyrics(
            lines=(LyricLine(1.0, "下雨天的第一句"),),
            source_title=REQ_TITLE,
            source_artist=REQ_ARTIST,
        )

    monkeypatch.setattr(music_lyric, "_SOURCES", (("qq", _source),))

    got = music_lyric.fetch_lyrics(REQ_TITLE, REQ_ARTIST, use_cache=True)

    assert calls == [(REQ_TITLE, REQ_ARTIST)], "错正文的条目按 miss 处理，必须重取"
    assert _body(got) == ["下雨天的第一句"]


# ------------------------------------------------------------------ 复现 RED
# 旧实现（读侧只判版本、写侧不记出处）在
# ``.scratch/harness-audit-fix-20261127-171434/issue460-457/lyric.py.orig``：
#
#     cp .scratch/harness-audit-fix-20261127-171434/issue460-457/lyric.py.orig \
#        pet/music/lyric.py
#     python -m pytest -q tests/test_music_lyric_cache_validity.py
#
# 预期 **6 红 / 7 绿**：
#   红 = 读侧 3 条**行为**红（错正文被当命中交出去：同歌手另一首 / 另一个歌手 /
#        交付层各一条）+ 写侧 3 条红（出处那套东西在旧实现里根本不存在：
#        ``Lyrics`` 没有这两个字段、``_fetch_from_*`` 不回报、条目里没有那两个键）。
#   绿 = v2 作废两条、正确条目不误删、纯音乐/罗马化照常命中、无出处照常命中、
#        同曲不同版本照常命中。
# 写侧那三条是**证明缺席**（TypeError/AttributeError），它们红的理由与读侧不同：
# 旧实现连"这条正文出自哪首歌"都没记下来，所以读侧再聪明也无从判断——两半必须
# 一起落地，这也是本文件把写侧单独钉住的原因。
