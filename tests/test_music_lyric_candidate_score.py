# -*- coding: utf-8 -*-
"""歌词**候选打分**：标题 / 歌手 / 专辑 / 时长加权、缺失字段重归一、阈值。

背景：两个搜索型歌词源（QQ / 网易云）此前都是"取第一个歌手名命中"——
``_name_matches(singers, artist)`` 一旦为真就立刻拿这个候选去取词，**标题根本
没有参与比较**。于是三类实机可见的误配：

1. 同一歌手的**另一首**歌排在搜索结果前面 → 拿走那首歌的歌词（唱的不是放的歌）；
2. 同名翻唱排在原唱前面、而它的歌手字段里**提到了原唱**（"某某（原唱：周杰伦）"、
   "某某/周杰伦"这类写法）→ 子串命中 → 拿翻唱的歌词（时长/专辑都不同）；
3. 反过来，字段贫瘠但标题与歌手全对的老接口形态（没有专辑/时长）本该胜出，
   却因为排在后面永远轮不到。

修法是把"命中即取"换成**打分**：四个字段各自给 [0,1] 相似度，缺失字段不参与
归一（重归一，不按 0 分惩罚），总分低于阈值就按"这个源没命中"处理；歌手不
命中的候选仍然直接不合格（既有命中口径是候选资格，不是加分项）。

本文件按"红→绿"组织：前四条在修复前**必红**（选错候选 / 该源本应没命中却
返回了别的歌的歌词），后三条是判据守门（重归一、时长、既有命中不被削弱）。

全部用例不联网：只替换网络边界 ``_http_get_json``，产品代码走真路径
（真 ``_fetch_from_qq`` / ``_fetch_from_netease`` / 真 ``parse_lrc``）。
"""

from __future__ import annotations

from pet.music import lyric as music_lyric

# --------------------------------------------------------------- 假网络边界

QQ_SEARCH = "client_search_cp"
QQ_LYRIC = "fcg_query_lyric_new"
NETEASE_SEARCH = "cloudsearch"
NETEASE_LYRIC = "song/lyric"


def _patch_http(monkeypatch, *, routes: dict[str, object]) -> list[str]:
    """按 URL 子串路由的假 ``_http_get_json``；返回按序收到的 URL 列表。

    ``routes`` 的键是**命中该子串时返回什么**；歌词明细按 ``songmid=<id>`` /
    ``song/lyric?id=<id>`` 精确路由，这样"最终用了哪个候选"能被直接断言。
    """
    seen: list[str] = []

    def _get(url, **kwargs):
        seen.append(url)
        for needle, payload in routes.items():
            if needle in url:
                return payload
        raise AssertionError(f"未预期的请求：{url}")

    monkeypatch.setattr(music_lyric, "_http_get_json", _get)
    # 缓存会短路取词（也避免测试写用户数据目录）。
    monkeypatch.setattr(music_lyric, "_read_cache", lambda *a, **k: None)
    monkeypatch.setattr(music_lyric, "_write_cache", lambda *a, **k: None)
    return seen


def _qq_search(candidates: list[dict]) -> dict:
    return {"data": {"song": {"list": candidates}}}


def _qq_lyrics(by_mid: dict[str, str]) -> dict[str, object]:
    """``songmid → 歌词正文`` 的路由表。"""
    return {f"songmid={mid}": {"lyric": body} for mid, body in by_mid.items()}


def _netease_search(candidates: list[dict]) -> dict:
    return {"result": {"songs": candidates}}


def _netease_lyrics(by_id: dict[int, str]) -> dict[str, object]:
    return {f"song/lyric?id={song_id}": {"lrc": {"lyric": body}}
            for song_id, body in by_id.items()}


def _texts(lyrics) -> list[str]:
    return [line.text for line in lyrics.lines]


# ------------------------------------------- ① 标题权重：同歌手的另一首歌


def test_qq_does_not_take_another_song_by_the_same_artist(monkeypatch):
    """同一歌手、标题完全不同的一首歌排在前面：不许拿它的歌词。

    修复前：``_fetch_from_qq`` 只比歌手，标题一次都没比较 → 拿走「告白气球」
    的歌词来配正在播的「稻香」。
    """
    _patch_http(monkeypatch, routes={
        QQ_SEARCH: _qq_search([
            {"songmid": "wrong", "songname": "告白气球",
             "singer": [{"name": "周杰伦"}], "albumname": "周杰伦的床边故事",
             "interval": 215},
            {"songmid": "right", "songname": "稻香",
             "singer": [{"name": "周杰伦"}], "albumname": "魔杰座", "interval": 223},
        ]),
        **_qq_lyrics({"wrong": "[00:01.00]告白气球正文", "right": "[00:01.00]稻香正文"}),
    })

    lyrics = music_lyric._fetch_from_qq("稻香", "周杰伦")

    assert lyrics is not None, "第二个候选标题/歌手都对，必须命中"
    assert _texts(lyrics) == ["稻香正文"], "拿到的是别的歌的歌词"


# ------------------------------------- ② 同名翻唱：歌手字段里"提到了"原唱


def test_qq_same_title_cover_mentioning_the_original_loses(monkeypatch):
    """同名翻唱排在原唱前面，且歌手字段写成「某某（原唱：周杰伦）」。

    修复前：``_name_matches`` 是子串包含 → 翻唱的歌手字段里出现了"周杰伦"
    就算命中 → 直接取走翻唱那份（专辑、时长都跟正在播的那首对不上）。
    """
    _patch_http(monkeypatch, routes={
        QQ_SEARCH: _qq_search([
            {"songmid": "cover", "songname": "夜曲",
             "singer": [{"name": "某某某（原唱：周杰伦）"}],
             "albumname": "翻唱合集", "interval": 240},
            {"songmid": "orig", "songname": "夜曲",
             "singer": [{"name": "周杰伦"}], "albumname": "十一月的萧邦",
             "interval": 228},
        ]),
        **_qq_lyrics({"cover": "[00:01.00]翻唱版正文", "orig": "[00:01.00]原唱正文"}),
    })

    lyrics = music_lyric._fetch_from_qq("夜曲", "周杰伦")

    assert lyrics is not None
    assert _texts(lyrics) == ["原唱正文"], "原唱候选还在后面，不该退回翻唱那份"


def test_netease_same_title_cover_mentioning_the_original_loses(monkeypatch):
    """网易云同一个缺陷（字段名 ``ar`` / ``al`` / ``dt`` 那一路）。"""
    _patch_http(monkeypatch, routes={
        NETEASE_SEARCH: _netease_search([
            {"id": 11, "name": "夜曲", "ar": [{"name": "某某某/周杰伦"}],
             "al": {"name": "翻唱合集"}, "dt": 240_000},
            {"id": 22, "name": "夜曲", "ar": [{"name": "周杰伦"}],
             "al": {"name": "十一月的萧邦"}, "dt": 228_000},
        ]),
        **_netease_lyrics({11: "[00:01.00]翻唱版正文", 22: "[00:01.00]原唱正文"}),
    })

    lyrics = music_lyric._fetch_from_netease("夜曲", "周杰伦")

    assert lyrics is not None
    assert _texts(lyrics) == ["原唱正文"]


# --------------------------------------------- ③ 缺失字段重归一（不按 0 分罚）


def test_candidate_without_album_and_duration_is_not_penalised(monkeypatch):
    """字段贫瘠但标题/歌手全对的候选必须赢过"提到原唱"的字段丰富候选。

    重归一口径：候选缺专辑/时长时不参与分母（按 0 分惩罚就会把它判成
    "不完整"而输给一份只是碰巧字段齐全的翻唱）。
    """
    _patch_http(monkeypatch, routes={
        QQ_SEARCH: _qq_search([
            {"songmid": "mention", "songname": "稻香",
             "singer": [{"name": "某某（原唱：周杰伦）"}],
             "albumname": "翻唱合集", "interval": 223},
            # 老接口形态：只有歌名与歌手，没有专辑/时长。
            {"songmid": "poor", "songname": "稻香",
             "singer": [{"name": "周杰伦"}]},
        ]),
        **_qq_lyrics({"mention": "[00:01.00]翻唱正文", "poor": "[00:01.00]原唱正文"}),
    })

    lyrics = music_lyric._fetch_from_qq("稻香", "周杰伦")

    assert lyrics is not None
    assert _texts(lyrics) == ["原唱正文"], "缺失字段被当成 0 分了"


# ------------------------------------------------------------ ④ 阈值：宁缺勿错


def test_qq_returns_none_when_every_candidate_is_below_threshold(monkeypatch):
    """搜得到、歌手也对，但标题差太远 → 按"这个源没命中"，不拿别的歌顶替。

    修复前这条返回的是「告白气球」的歌词（只因为歌手命中了）。
    """
    seen = _patch_http(monkeypatch, routes={
        QQ_SEARCH: _qq_search([
            {"songmid": "wrong", "songname": "告白气球",
             "singer": [{"name": "周杰伦"}], "albumname": "周杰伦的床边故事",
             "interval": 215},
        ]),
        **_qq_lyrics({"wrong": "[00:01.00]告白气球正文"}),
    })

    assert music_lyric._fetch_from_qq("稻香", "周杰伦") is None
    assert not any(QQ_LYRIC in url for url in seen), "低于阈值就不该再去取明细"


def test_below_threshold_is_logged(caplog, monkeypatch):
    """全候选低于阈值必须留痕（"字段改名让本源静默死掉"的既有教训）。"""
    _patch_http(monkeypatch, routes={
        NETEASE_SEARCH: _netease_search([
            {"id": 11, "name": "告白气球", "ar": [{"name": "周杰伦"}],
             "al": {"name": "周杰伦的床边故事"}, "dt": 215_000},
        ]),
    })

    with caplog.at_level("WARNING", logger=music_lyric.log.name):
        assert music_lyric._fetch_from_netease("稻香", "周杰伦") is None

    assert "候选" in caplog.text, caplog.text


# ------------------------------------------- ⑤ 既有命中不被削弱（非回归守门）


def test_artist_only_candidate_still_matches(monkeypatch):
    """只有歌手字段的候选（今天也是命中）必须继续命中。"""
    _patch_http(monkeypatch, routes={
        QQ_SEARCH: _qq_search([
            {"songmid": "m", "singer": [{"name": "周杰伦"}]},
        ]),
        **_qq_lyrics({"m": "[00:01.00]正文"}),
    })

    lyrics = music_lyric._fetch_from_qq("稻香", "周杰伦")

    assert lyrics is not None and _texts(lyrics) == ["正文"]


def test_multi_artist_separator_variant_still_matches(monkeypatch):
    """多歌手分隔符写法的既有命中（FLOW、GRANRODEO × FLOW/GRANRODEO）照旧。"""
    _patch_http(monkeypatch, routes={
        QQ_SEARCH: _qq_search([
            {"songmid": "m", "singer": [{"name": "FLOW/GRANRODEO"}]},
        ]),
        **_qq_lyrics({"m": "[00:01.00]正文"}),
    })

    lyrics = music_lyric._fetch_from_qq("某曲", "FLOW、GRANRODEO")

    assert lyrics is not None and _texts(lyrics) == ["正文"]


# ------------------------------------- ⑥ 时长参与：同名同歌手靠时长分辨版本


def test_duration_breaks_a_tie_between_same_title_same_artist_cuts(monkeypatch):
    """标题与歌手完全一样的两条候选（同名不同版本）只能靠时长分辨。

    正在播的是 311 秒那条，候选里 251 秒那条排在前面 → 必须选 311 的。

    红→绿：修复前 ``_fetch_from_qq`` 不接 ``duration``（TypeError），而且就算
    接上了也是"取第一个歌手命中"——照样拿走 251 秒那条的歌词。
    """
    _patch_http(monkeypatch, routes={
        QQ_SEARCH: _qq_search([
            {"songmid": "short", "songname": "夜曲", "singer": [{"name": "周杰伦"}],
             "albumname": "十一月的萧邦", "interval": 251},
            {"songmid": "live", "songname": "夜曲", "singer": [{"name": "周杰伦"}],
             "albumname": "十一月的萧邦", "interval": 311},
        ]),
        **_qq_lyrics({"short": "[00:01.00]短版正文", "live": "[00:01.00]长版正文"}),
    })

    lyrics = music_lyric._fetch_from_qq("夜曲", "周杰伦", duration=311.0)

    assert lyrics is not None
    assert _texts(lyrics) == ["长版正文"]


def test_album_breaks_a_tie_when_duration_is_missing(monkeypatch):
    """候选没有时长时，专辑就是唯一能分辨版本的那一维。"""
    _patch_http(monkeypatch, routes={
        QQ_SEARCH: _qq_search([
            {"songmid": "other", "songname": "夜曲", "singer": [{"name": "周杰伦"}],
             "albumname": "演唱会现场"},
            {"songmid": "studio", "songname": "夜曲", "singer": [{"name": "周杰伦"}],
             "albumname": "十一月的萧邦"},
        ]),
        **_qq_lyrics({"other": "[00:01.00]现场版正文", "studio": "[00:01.00]录音室正文"}),
    })

    lyrics = music_lyric._fetch_from_qq("夜曲", "周杰伦", album="十一月的萧邦")

    assert lyrics is not None
    assert _texts(lyrics) == ["录音室正文"]


def test_scoring_constants_are_finite_and_ordered():
    """打分口径的常量契约：权重为正且合计 1，阈值在 (0, 1] 内。

    为什么单独钉：行为用例靠具体样本说话，"权重被改成 0"或"阈值设成 0（什么都
    接受）"这类退化不会让它们变红——那正好等于退回"命中即取"。
    """
    weights = (
        music_lyric._TITLE_WEIGHT,
        music_lyric._ARTIST_WEIGHT,
        music_lyric._ALBUM_WEIGHT,
        music_lyric._DURATION_WEIGHT,
    )
    assert all(weight > 0 for weight in weights), weights
    assert abs(sum(weights) - 1.0) < 1e-6, weights
    assert 0.0 < music_lyric._MATCH_THRESHOLD <= 1.0, music_lyric._MATCH_THRESHOLD
    # 标题必须是权重最大的一维：只靠歌手命中的候选（0.35~0.44）必须过不了线。
    assert music_lyric._TITLE_WEIGHT > music_lyric._ARTIST_WEIGHT
    assert music_lyric._ARTIST_WEIGHT < music_lyric._MATCH_THRESHOLD


# ---------------------------------- ⑦ 接线：采样层的专辑/时长要真的进到取词


def _controller_window():
    """最小窗口替身：只提供 MusicLyricController 会用的 seam。"""
    from PySide6.QtCore import QObject

    class _Window(QObject):
        _alert_current = None
        _sticky_bubble_active = False
        _speech_bubble = None

        def __init__(self):
            super().__init__()
            self.cfg: dict = {}

        def show_bubble(self, text, duration_ms=3200, subtitle=None, **kw):
            pass

        def isVisible(self):
            return True

    return _Window()


def _playback(title: str, artist: str, *, album: str = "", duration: float = 0.0):
    from pet.music import now_playing

    return now_playing.Playback(
        track=now_playing.Track(
            title=title, artist=artist, album=album, duration=duration, playing=True,
        ),
        position=None,
        updated_at=0.0,
        app_id="cloudmusic.exe",
    )


def test_request_lyrics_passes_album_and_duration_to_the_worker(monkeypatch):
    """派发取词时必须把采样到的专辑/时长一起交给取词线程。

    少了这一段，``_ALBUM_WEIGHT`` / ``_DURATION_WEIGHT`` 就是死权重（永远
    "缺失字段"），打分退化成只比标题与歌手。
    """
    from pet.music.lyric_controller import MusicLyricController

    ctrl = MusicLyricController(_controller_window())
    calls: list = []
    monkeypatch.setattr(ctrl, "_fetch_worker", lambda *a, **k: calls.append((a, k)))

    dispatched = ctrl._request_lyrics(
        ("稻香", "周杰伦"), "稻香", "周杰伦",
        _playback("稻香", "周杰伦", album="魔杰座", duration=223.0),
        0.0,
    )

    assert dispatched is True
    assert calls, "应当派发一次取词"
    _args, kwargs = calls[0]
    assert kwargs["album"] == "魔杰座"
    assert kwargs["duration"] == 223.0


def test_fetch_worker_forwards_album_and_duration_to_fetch_lyrics(monkeypatch):
    """取词线程把这两项继续交给 ``fetch_lyrics``（第二个接线点）。"""
    from pet.music.lyric_controller import MusicLyricController

    ctrl = MusicLyricController(_controller_window())
    seen: list = []
    monkeypatch.setattr(
        music_lyric, "fetch_lyrics",
        lambda *a, **k: seen.append((a, k)) or None,
    )

    ctrl._fetch_worker(
        ("稻香", "周杰伦"), "稻香", "周杰伦", album="魔杰座", duration=223.0,
    )

    _args, kwargs = seen[0]
    assert kwargs["album"] == "魔杰座"
    assert kwargs["duration"] == 223.0


def test_dirty_candidate_fields_do_not_crash_the_parser(monkeypatch):
    """真实接口的脏字段（字符串时长、``None`` 专辑、缺歌手列表）不许把解析打崩。

    打分只读"有的"字段，缺的一项按 ``None`` 排除在归一之外——所以这种老/脏形态
    仍然照旧命中，而不是变成一次异常（异常会被上层当成"这个源没结果"）。
    """
    _patch_http(monkeypatch, routes={
        QQ_SEARCH: _qq_search([
            {"songmid": "m", "songname": "稻香",
             "singer": [{"name": "周杰伦"}],
             "albumname": None, "interval": "223"},
        ]),
        **_qq_lyrics({"m": "[00:01.00]正文"}),
    })

    lyrics = music_lyric._fetch_from_qq("稻香", "周杰伦")

    assert lyrics is not None and _texts(lyrics) == ["正文"]
    assert music_lyric._seconds("223") == 223.0
    assert music_lyric._seconds("not-a-number") == 0.0
    assert music_lyric._seconds(None) == 0.0


def test_album_and_duration_never_enter_the_cache_key(monkeypatch):
    """候选打分的两维**只用于查询**，不进缓存键（缓存口径与 v3 一字不变）。

    进键的后果有两个都很贵：老缓存全部失效（v3 白升），以及同一首歌因为采样
    到的专辑/时长精度不同而分裂成多份缓存。
    """
    read_args: list = []
    write_args: list = []
    monkeypatch.setattr(music_lyric, "_read_cache", lambda *a, **k: read_args.append(a))
    monkeypatch.setattr(music_lyric, "_write_cache", lambda *a, **k: write_args.append(a))
    # ``_SOURCES`` 是 import 期定下的元组，换函数属性换不掉它——直接换表，
    # 用例才真的不联网（换成模块函数不生效，会真发请求）。
    monkeypatch.setattr(
        music_lyric, "_SOURCES",
        (
            ("qq", lambda *a, **k: music_lyric.Lyrics(
                lines=(music_lyric.LyricLine(1.0, "正文"),))),
            ("lrclib", lambda *a, **k: None),
            ("netease", lambda *a, **k: None),
        ),
    )

    music_lyric.fetch_lyrics("稻香", "周杰伦", album="魔杰座", duration=223.0)

    # 其它测试残留的后台取词线程若恰好晚回，也会调模块上的 _write_cache：
    # 只核对本歌自己的缓存读写参数（album/duration 不得进本歌的键）。
    our_reads = [a for a in read_args if a[:2] == ("稻香", "周杰伦")]
    our_writes = [a for a in write_args if a[:2] == ("稻香", "周杰伦")]
    assert our_reads and our_writes
    assert our_reads[0][:2] == ("稻香", "周杰伦")
    assert our_writes[0][:2] == ("稻香", "周杰伦")
    assert music_lyric._CACHE_VERSION == 3, "缓存口径不许跟着候选打分一起动"


