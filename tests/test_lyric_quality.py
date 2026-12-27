# -*- coding: utf-8 -*-
"""歌词质量判据：三个源共用一道闸，拼音/罗马音版本不得盖过原文歌词。

背景（4.5.0 收口台账点名的「本版可修」缺陷，最早由 PR #326 的实机排查发现）：
``_fetch_from_lrclib`` 曾经**直接构造** ``Lyrics`` 返回，绕过了
``_as_lyrics()`` 那道质量闸——于是 lrclib 的答复既不判纯音乐占位文案、也不判
罗马化（拼音/罗马音）转写，还不把"解析出 0 行"当成没命中。而 lrclib 在
``_SOURCES`` 里排在网易云之前、QQ 音乐常慢过 1.2s 优先窗口，于是拼音版就这样
盖过了真正的中文歌词（PR 实测：修复前 3 次里 2 次拿到拼音版）。

本文件按五组钉死：

1. **同一道闸**：lrclib 与 QQ/网易云一样，纯音乐占位文案、空解析结果、罗马化
   判据全部生效（判据本体只有一份，就在 ``_as_lyrics`` 里）；
2. **中文歌词胜出**：lrclib 拼音版 vs 网易云中文版 → 选中文版，中文版晚到也一样；
3. **不是一删了之**：只有拼音版/罗马音时仍然要出词；
4. **既有降级顺序不变**：lrclib 明确没结果时照旧落到网易云；
5. **判据不误伤原文**：中文、英文、中英混排、德文 umlaut 都不许被判成转写。

全部用例不联网：只替换网络边界 ``_http_get_json``，产品代码全走真路径
（真 ``fetch_lyrics`` 并发/优先级、真 ``parse_lrc``、真质量闸）。
"""

from __future__ import annotations

import re

import pytest

from pet.music import lyric as music_lyric
from pet.music.lyric import LyricLine, Lyrics

# 测试自带的"CJK 判据"：不依赖产品代码的私有常量（改名/挪位置不该让用例变红）。
_CJK = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff]")

TITLE = "小情歌"
ARTIST = "苏打绿"

# lrclib 对中文歌常给一条全拼音（带声调）版本 —— PR #326 的实机样本形态。
PINYIN_LRC = "\n".join(
    [
        "[00:12.00]hǎo xiàng shén me dōu méi yǒu fā shēng",
        "[00:18.00]wǒ de shēng huó hái shì rú cǐ píng fán",
        "[00:24.00]shí jiān bǎ wǒ men dōu biàn le yàng",
        "[00:30.00]méi yǒu rén néng gòu huí dào cóng qián",
    ]
)

CHINESE_LRC = "\n".join(
    [
        "[00:12.00]好像什么都没有发生",
        "[00:18.00]我的生活还是如此平凡",
        "[00:24.00]时间把我们都变了样",
        "[00:30.00]没有人能够回到从前",
    ]
)

# 日文罗马音（macron 长音）——同一类转写。
ROMAJI_LRC = "\n".join(
    [
        "[00:10.00]tōkyō no sora wa haiiro de",
        "[00:16.00]boku wa hitori aruite iru",
        "[00:22.00]kimi no koe ga kikoeru",
        "[00:28.00]mō ichido aeru no nara",
    ]
)


# --------------------------------------------------------------- 假网络边界


def _patch_http(monkeypatch, routes: dict[str, object]) -> list[str]:
    """按 URL 子串路由的假 ``_http_get_json``；返回按序收到的 URL 列表。

    值给 ``None`` 即模拟"这个源明确没有结果"（404 / 查无此曲都由
    ``_http_get_json`` 返回 ``None`` 表示），调用方按没命中处理。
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


def _lrclib(synced: str | None, *, instrumental: bool = False) -> dict:
    return {
        "syncedLyrics": synced,
        "plainLyrics": None,
        "instrumental": instrumental,
    }


def _qq_no_match() -> dict:
    return {"data": {"song": {"list": []}}}


def _netease_match(lyric: str) -> dict:
    """网易云两次请求共用的假答复（搜索 + 歌词）。"""
    return {
        "cloudsearch": {
            "result": {"songs": [{"id": 1, "name": TITLE, "ar": [{"name": ARTIST}]}]}
        },
        "song/lyric": {"lrc": {"lyric": lyric}},
    }


def _netease_no_match() -> dict:
    return {"cloudsearch": {"result": {"songs": []}}}


def _texts(lyrics: Lyrics) -> list[str]:
    return [line.text for line in lyrics.lines]


def _has_cjk(text: str) -> bool:
    return _CJK.search(text) is not None


# ------------------------------------------- ① 同一道闸：lrclib 不再绕过


def test_lrclib_placeholder_lyric_is_recognised_as_instrumental(monkeypatch):
    """lrclib 把纯音乐占位文案写进 syncedLyrics 时，必须和其它源一样判成纯音乐。

    修复前 lrclib 直接构造 ``Lyrics``，``_looks_instrumental`` 根本不会被调用，
    于是「纯音乐，请欣赏」被当成唯一一句歌词显示、并放起唱歌动画。
    """
    _patch_http(monkeypatch, {"lrclib.net/api/get": _lrclib("[00:00.00]纯音乐，请欣赏")})

    lyrics = music_lyric._fetch_from_lrclib(TITLE, ARTIST)

    assert lyrics is not None
    assert lyrics.instrumental is True, "lrclib 的占位文案绕过了纯音乐判据"
    assert lyrics.lines == ()


def test_lrclib_synced_body_without_timestamps_is_not_a_hit(monkeypatch):
    """解析出 0 行 = 这个源没命中，不能拿"空壳 Lyrics"占住 lrclib 的优先位。

    修复前返回 ``Lyrics(lines=())``——它 ``is not None``，会被 ``fetch_lyrics``
    记成"已命中"，于是即使排在后面的网易云拿到了真歌词也被这个空结果压住。
    """
    _patch_http(
        monkeypatch,
        {"lrclib.net/api/get": _lrclib("[ti:小情歌]\n[ar:苏打绿]")},
    )

    assert music_lyric._fetch_from_lrclib(TITLE, ARTIST) is None


def test_lrclib_instrumental_flag_still_wins_over_nothing(monkeypatch):
    """lrclib 的 ``instrumental=True`` 显式标记照旧是有效结果（别顺手删掉）。"""
    _patch_http(
        monkeypatch,
        {"lrclib.net/api/get": _lrclib(None, instrumental=True)},
    )

    lyrics = music_lyric._fetch_from_lrclib("ost", "composer")

    assert lyrics is not None and lyrics.instrumental is True


@pytest.mark.parametrize("source", ["qq", "lrclib", "netease"])
def test_romanized_judgement_applies_to_every_source(monkeypatch, source):
    """拼音判据是**共用**的：三个源拿同样的拼音文本，判定必须一致。

    三个源各自实现一份判据就会漂（本缺陷正是"lrclib 那份没写"）。
    """
    if source == "qq":
        routes = {
            "client_search_cp": {
                "data": {"song": {"list": [{"songmid": "m", "singer": [{"name": ARTIST}]}]}}
            },
            "fcg_query_lyric_new": {"lyric": PINYIN_LRC},
        }
        fetcher = music_lyric._fetch_from_qq
    elif source == "lrclib":
        routes = {"lrclib.net/api/get": _lrclib(PINYIN_LRC)}
        fetcher = music_lyric._fetch_from_lrclib
    else:
        routes = _netease_match(PINYIN_LRC)
        fetcher = music_lyric._fetch_from_netease
    _patch_http(monkeypatch, routes)

    lyrics = fetcher(TITLE, ARTIST)

    assert lyrics is not None, f"{source} 应该返回歌词"
    assert lyrics.romanized is True, f"{source} 的拼音版没有被判成罗马化"
    assert _texts(lyrics) == [line.split("]", 1)[1].strip() for line in PINYIN_LRC.splitlines()]


# --------------------------------- ② 拼音版不得盖过真正的中文歌词（本缺陷）


def test_pinyin_from_lrclib_loses_to_chinese_from_netease(monkeypatch):
    """同一首歌：lrclib 给拼音、网易云给中文 → 必须选中文。

    修复前：lrclib 优先级高于网易云，拼音版直接胜出（用户看到一整首拼音）。
    """
    routes = {
        "client_search_cp": _qq_no_match(),
        "lrclib.net/api/get": _lrclib(PINYIN_LRC),
        **_netease_match(CHINESE_LRC),
    }
    _patch_http(monkeypatch, routes)

    lyrics = music_lyric.fetch_lyrics(TITLE, ARTIST, use_cache=False)

    assert lyrics is not None, "两个源都有结果，不该返回 None"
    assert any(_has_cjk(text) for text in _texts(lyrics)), (
        f"选中的不是中文歌词：{_texts(lyrics)}"
    )
    assert "好像什么都没有发生" in _texts(lyrics)


def test_qq_chinese_still_beats_lrclib_pinyin(monkeypatch):
    """QQ 音乐给出中文歌词时同样胜出（判据与优先级无关，只看质量）。"""
    routes = {
        "client_search_cp": {
            "data": {"song": {"list": [{"songmid": "m", "singer": [{"name": ARTIST}]}]}}
        },
        "fcg_query_lyric_new": {"lyric": CHINESE_LRC},
        "lrclib.net/api/get": _lrclib(PINYIN_LRC),
        **_netease_match(CHINESE_LRC),
    }
    _patch_http(monkeypatch, routes)

    lyrics = music_lyric.fetch_lyrics(TITLE, ARTIST, use_cache=False)

    assert lyrics is not None
    assert "好像什么都没有发生" in _texts(lyrics)


def test_late_chinese_answer_still_wins_over_an_early_pinyin_answer(monkeypatch):
    """拼音版**先到**、中文版晚于优先窗口才到 → 仍要选中文。

    这条钉的是取词循环的另一半：拼音版曾经在 1.2s 优势窗口里先落地，本次取词
    就此收尾，稍后到位的中文歌词连候选都进不去。只改排序不够——转写也不能算
    "可以结束等待的成功结果"。
    """
    import time as _time

    real_lrclib = music_lyric._fetch_from_lrclib
    real_netease = music_lyric._fetch_from_netease

    def slow_netease(title, artist, **kwargs):
        _time.sleep(0.15)  # 比优先窗口（下面压到 0.05s）慢，但远在 deadline 内
        return real_netease(title, artist, **kwargs)

    monkeypatch.setattr(music_lyric, "_PRIORITY_GRACE", 0.05)
    monkeypatch.setattr(
        music_lyric, "_SOURCES", (("lrclib", real_lrclib), ("netease", slow_netease))
    )
    _patch_http(
        monkeypatch,
        {"lrclib.net/api/get": _lrclib(PINYIN_LRC), **_netease_match(CHINESE_LRC)},
    )

    lyrics = music_lyric.fetch_lyrics(TITLE, ARTIST, use_cache=False)

    assert lyrics is not None
    assert "好像什么都没有发生" in _texts(lyrics), f"选中的不是中文歌词：{_texts(lyrics)}"


# --------------------------------------- ③ 只有拼音版时仍要出词（不是一删了之）


def test_pinyin_only_still_yields_lyrics(monkeypatch):
    """所有源里只有拼音版：仍然要出词，只是不能优先于原文。"""
    routes = {
        "client_search_cp": _qq_no_match(),
        "lrclib.net/api/get": _lrclib(PINYIN_LRC),
        **_netease_no_match(),
    }
    _patch_http(monkeypatch, routes)

    lyrics = music_lyric.fetch_lyrics(TITLE, ARTIST, use_cache=False)

    assert lyrics is not None, "只有拼音版时把歌词整个删掉了"
    assert _texts(lyrics) == [line.split("]", 1)[1].strip() for line in PINYIN_LRC.splitlines()]
    assert lyrics.romanized is True


def test_romaji_only_still_yields_lyrics(monkeypatch):
    """日文罗马音同理（同一判据，同一兜底）。"""
    routes = {
        "client_search_cp": _qq_no_match(),
        "lrclib.net/api/get": _lrclib(ROMAJI_LRC),
        **_netease_no_match(),
    }
    _patch_http(monkeypatch, routes)

    lyrics = music_lyric.fetch_lyrics("夜に駆ける", "YOASOBI", use_cache=False)

    assert lyrics is not None and _texts(lyrics)[0].startswith("tōkyō")


# ---------------------------------------------- ④ 既有降级顺序不变（回归钉）


def test_lrclib_no_match_still_falls_through_to_netease(monkeypatch):
    """lrclib 明确没结果（404 / 查无此曲）时，照旧降级到网易云。"""
    routes = {
        "client_search_cp": _qq_no_match(),
        "lrclib.net/api/get": None,
        **_netease_match(CHINESE_LRC),
    }
    _patch_http(monkeypatch, routes)

    lyrics = music_lyric.fetch_lyrics(TITLE, ARTIST, use_cache=False)

    assert lyrics is not None
    assert "好像什么都没有发生" in _texts(lyrics)


# ------------------------------------------------- ⑤ 判据本体：不误伤原文


@pytest.mark.parametrize(
    ("label", "texts", "expected"),
    [
        (
            "拼音（带声调）",
            [
                "hǎo xiàng shén me dōu méi yǒu fā shēng",
                "wǒ de shēng huó hái shì rú cǐ píng fán",
                "shí jiān bǎ wǒ men dōu biàn le yàng",
            ],
            True,
        ),
        (
            "日文罗马音（macron）",
            [
                "tōkyō no sora wa haiiro de",
                "boku wa hitori aruite iru",
                "kimi no koe ga kikoeru",
            ],
            True,
        ),
        (
            "拼音（只有弱信号、多数行带调）",
            ["má fan ni le", "hén duō shì qing", "nà biān de rén"],
            True,
        ),
        (
            "中文原文",
            ["好像什么都没有发生", "我的生活还是如此平凡", "时间把我们都变了样"],
            False,
        ),
        (
            "英文歌词",
            [
                "Never gonna give you up",
                "Never gonna let you down",
                "Never gonna run around and desert you",
            ],
            False,
        ),
        (
            "中文原文夹英文副歌",
            [
                "好像什么都没有发生",
                "我的生活还是如此平凡",
                "and I will always love you",
            ],
            False,
        ),
        (
            "德文 umlaut（ü 不是声调符号）",
            [
                "Über allen Gipfeln ist Ruh",
                "In allen Wipfeln spürest du",
                "Kaum einen Hauch",
            ],
            False,
        ),
        (
            "只有弱信号的两行（样本太小，不判）",
            ["café de flore", "je t'aime déjà"],
            False,
        ),
        (
            "法语重音过半（已知取舍：判成转写）",
            ["Été déjà très chaud", "Où étais-tu ?", "Même à Paris"],
            True,
        ),
        ("强信号两行也判（hǎo / wǒ 只属于拼音）", ["hǎo xiàng", "wǒ de"], True),
        ("空歌词", [], False),
        ("只有间奏空行", ["", "   "], False),
    ],
)
def test_looks_romanized_truth_table(label, texts, expected):
    lines = [LyricLine(float(i), text) for i, text in enumerate(texts)]
    assert music_lyric._looks_romanized(lines) is expected, label


def test_english_lyrics_from_lrclib_are_not_demoted(monkeypatch):
    """英文歌词不是转写：lrclib 的英文答复必须照旧按优先级胜出。

    误判的代价是把英文原词降级给别的源（甚至换成中文翻译），所以这条是
    判据的"别改坏"围栏。
    """
    english = (
        "[00:01.00]Never gonna give you up\n"
        "[00:05.00]Never gonna let you down\n"
        "[00:09.00]Never gonna run around and desert you"
    )
    routes = {
        "client_search_cp": _qq_no_match(),
        "lrclib.net/api/get": _lrclib(english),
        **_netease_match(CHINESE_LRC),
    }
    _patch_http(monkeypatch, routes)

    lyrics = music_lyric.fetch_lyrics("Never Gonna Give You Up", "Rick Astley", use_cache=False)

    assert lyrics is not None and lyrics.romanized is False
    assert "Never gonna give you up" in _texts(lyrics)
