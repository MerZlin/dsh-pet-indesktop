# -*- coding: utf-8 -*-
"""音乐识别**统一判定**的判定表回归（``pet/music/recognize.py``）。

为什么单独一个文件：这张表是「唱歌动画」与「歌词气泡」**唯一**的共同判据。本批
之前的形态是两条各自推导的链——``window_alerts.check_music_sing`` 读
``detect.is_music_playing()``（默认端点峰值 + 会话否决），``MusicLyricController``
读 SMTC 曲目的 ``playing``——于是系统静音 / 音量为 0 / 输出设备失效时，歌词每拍
照常换行而桌宠已经不唱；游戏在出声、播放器只是暂停时，桌宠唱着而歌词冻在上一句。
那是"没有单一真相"，不是某一处算错。

**改判定的第一步是改这张表里的用例**，不是去改两个消费者里的分支。每一行都是
``(音频证据, 会话证据) -> (状态, soft_paused)``，三档音频 × 四档会话 = 12 行全覆
盖（另有一条用例钉住"覆盖完整"，防有人加了档位却忘了补行）。

全部是纯函数用例：不碰 COM、不碰线程、不碰 Qt。
"""
from __future__ import annotations

import math

import pytest

from pet.music import recognize as R

# --------------------------------------------------------------- 判定表全文
#
# 三档音频证据（我方只有"默认端点总峰值"，不是逐进程 WASAPI 会话）：
#   audible     新鲜读数高于阈值           —— 系统里确实有声音在出
#   silent      新鲜读数在阈值以下         —— 静音 / 音量为 0 / 输出设备已换掉
#   unavailable 没有可用读数（组件缺失/探针没起/缓存过期）—— 不等于"没在放"
#
# 四档会话证据（系统媒体会话 + 否决表）：
#   playing     有被接受的会话自报在播
#   idle        有会话事实，但没有一个在播（全暂停 / 没有会话）
#   vetoed      有在播会话，但全部被否决（明确的视频 / 开关关时的浏览器）
#   unknown     没有会话事实（探针未就绪 / 非 Windows / 读失败）
#
# 行序即文档顺序：先"有声音"三行（判决的主路径与旧行为），再"静音"四行
# （本批新统一的四行，其中 silent+playing 是**行为改变**的那一行），最后
# "读不到"四行（不许据此判没在放）。
DECISION_TABLE = [
    # (audio, session, status, soft_paused, 一句话口径)
    (R.AUDIO_AUDIBLE, R.SESSION_PLAYING, R.STATUS_PLAYING, False,
     "有声音 + 有被接受的在播会话：主路径"),
    (R.AUDIO_AUDIBLE, R.SESSION_IDLE, R.STATUS_PLAYING, False,
     "有声音但没有在播会话：游戏 / 不上报 SMTC 的播放器，保持旧行为"),
    (R.AUDIO_AUDIBLE, R.SESSION_VETOED, R.STATUS_ABSENT, False,
     "有声音但在播会话全被否决（视频 / 关掉的浏览器）：不认"),
    (R.AUDIO_AUDIBLE, R.SESSION_UNKNOWN, R.STATUS_PLAYING, False,
     "有声音但没有会话事实：按音频判（旧行为）"),
    (R.AUDIO_SILENT, R.SESSION_PLAYING, R.STATUS_PAUSED, True,
     "会话说在播但没有声音（静音 / 音量 0 / 输出设备失效）：判暂停，带迟滞"),
    (R.AUDIO_SILENT, R.SESSION_IDLE, R.STATUS_ABSENT, False,
     "没有声音也没有在播会话：不在播"),
    (R.AUDIO_SILENT, R.SESSION_VETOED, R.STATUS_ABSENT, False,
     "没有声音，在播会话还被否决：不在播"),
    (R.AUDIO_SILENT, R.SESSION_UNKNOWN, R.STATUS_ABSENT, False,
     "没有声音也没有会话事实：不在播（旧行为）"),
    (R.AUDIO_UNAVAILABLE, R.SESSION_PLAYING, R.STATUS_PLAYING, False,
     "有被接受的在播会话、音频读数不可用：读不到 ≠ 没在放，按会话判"),
    (R.AUDIO_UNAVAILABLE, R.SESSION_IDLE, R.STATUS_ABSENT, False,
     "会话不在播、音频也读不到：不在播"),
    (R.AUDIO_UNAVAILABLE, R.SESSION_VETOED, R.STATUS_ABSENT, False,
     "在读播会话被否决：不在播"),
    (R.AUDIO_UNAVAILABLE, R.SESSION_UNKNOWN, R.STATUS_ABSENT, False,
     "什么证据都没有：不在播（不猜）"),
]

AUDIO_STATES = (R.AUDIO_AUDIBLE, R.AUDIO_SILENT, R.AUDIO_UNAVAILABLE)
SESSION_STATES = (
    R.SESSION_PLAYING,
    R.SESSION_IDLE,
    R.SESSION_VETOED,
    R.SESSION_UNKNOWN,
)


def _facts(audio: str, session: str = R.SESSION_UNKNOWN, **over) -> R.Facts:
    """按"音频档位"造一份事实输入（峰值与可用性都由档位决定）。"""
    if audio == R.AUDIO_AUDIBLE:
        base = dict(peak=0.5, peak_available=True, peak_fresh=True)
    elif audio == R.AUDIO_SILENT:
        base = dict(peak=0.0, peak_available=True, peak_fresh=True)
    elif audio == R.AUDIO_UNAVAILABLE:
        base = dict(peak=None, peak_available=False, peak_fresh=False)
    else:  # pragma: no cover - 档位拼错直接炸，别静默放过
        raise AssertionError(f"未知音频档位：{audio}")
    base.update(over)
    return R.Facts(session=session, **base)


# ------------------------------------------------------------------ 判定表


@pytest.mark.parametrize("audio,session,status,soft,note", DECISION_TABLE)
def test_decision_table_row(audio, session, status, soft, note):
    """逐行判定：状态、soft_paused、以及"每条判定都有人话理由"三条一起钉。"""
    decision = R.decide(_facts(audio, session))

    assert decision.status == status, note
    assert decision.soft_paused is soft, note
    assert decision.reasons, f"每条判定都要有一句可诊断的理由：{note}"
    assert all(isinstance(line, str) and line.strip() for line in decision.reasons)


def test_table_covers_every_combination():
    """覆盖完整：三档音频 × 四档会话，一行不许漏（漏了就是"这张表说了算"的漏洞）。"""
    covered = {(row[0], row[1]) for row in DECISION_TABLE}
    expected = {(a, s) for a in AUDIO_STATES for s in SESSION_STATES}
    assert covered == expected


def test_module_table_matches_test_table():
    """产品里的表与这里逐格一致：改了实现不改用例（或反之）立刻红。"""
    expected = {(row[0], row[1]): (row[2], row[3]) for row in DECISION_TABLE}
    assert R.VERDICT_TABLE == expected


# ------------------------------------------------------- 三档音频证据的判据


def test_fresh_reading_below_threshold_is_silent():
    """阈值是"小于等于即静音"（与修复前 ``value <= MUSIC_PEAK_THRESHOLD`` 同口径）。"""
    assert R.Facts(peak=R.MUSIC_PEAK_THRESHOLD).audio_state() == R.AUDIO_SILENT
    assert R.Facts(peak=0.0).audio_state() == R.AUDIO_SILENT


def test_fresh_reading_above_threshold_is_audible():
    assert (
        R.Facts(peak=R.MUSIC_PEAK_THRESHOLD + 1e-6).audio_state() == R.AUDIO_AUDIBLE
    )


def test_stale_reading_is_unavailable_not_silent():
    """缓存过期按"读不到"处理：旧读数不许冒充"现在没声音"（会误停播放）。"""
    facts = R.Facts(peak=0.5, peak_fresh=False)
    assert facts.audio_state() == R.AUDIO_UNAVAILABLE


def test_missing_component_is_unavailable():
    """非 Windows / 缺 pycaw：这条证据整体不可用，与"读数为 0"是两回事。"""
    facts = R.Facts(peak=0.0, peak_available=False)
    assert facts.audio_state() == R.AUDIO_UNAVAILABLE


@pytest.mark.parametrize("bad", [math.nan, math.inf, -math.inf])
def test_non_finite_reading_is_unavailable(bad):
    """NaN/Inf 是脏读数：NaN 参与比较恒假，不挡住就会被当成"静音"。"""
    assert R.Facts(peak=bad).audio_state() == R.AUDIO_UNAVAILABLE


# --------------------------------------------------------- 会话证据的映射


@pytest.mark.parametrize(
    "accepted,playing,expected",
    [
        (None, None, R.SESSION_UNKNOWN),
        (True, True, R.SESSION_PLAYING),
        (True, False, R.SESSION_IDLE),
        (False, True, R.SESSION_VETOED),
        (False, False, R.SESSION_VETOED),
    ],
)
def test_session_state_mapping(accepted, playing, expected):
    """``song_session_accepted`` 的三态 + "有没有在播"一起推出四档会话证据。

    ``accepted=True`` 有两层含义（"有被接受的在播会话"与"根本没有在播会话，
    否决规则放行"），所以必须再看 ``playing`` 才分得清 —— 这正是旧判定把
    "游戏在出声"与"歌在放"混在一起的地方。
    """
    assert R.session_state(accepted, playing) == expected


def test_unknown_session_value_degrades_to_unknown():
    """脏值按"没有会话事实"处理（不在表里的档位不许抛、也不许猜）。"""
    decision = R.decide(R.Facts(peak=0.5, session="nonsense"))
    assert decision.session == R.SESSION_UNKNOWN
    assert decision.playing is True, "脏值退化成 unknown，仍按音频判（旧行为）"


# --------------------------------------------------------------- 派生的读法


def test_playing_paused_absent_properties():
    playing = R.decide(_facts(R.AUDIO_AUDIBLE, R.SESSION_PLAYING))
    paused = R.decide(_facts(R.AUDIO_SILENT, R.SESSION_PLAYING))
    absent = R.decide(_facts(R.AUDIO_SILENT, R.SESSION_IDLE))

    assert playing.playing is True and playing.paused is False
    assert paused.paused is True and paused.playing is False
    assert absent.absent is True and absent.playing is False


def test_silent_property_only_for_positive_silence_evidence():
    """``silent`` 是"有正面证据说明此刻没声音"，读不到不算 —— 歌词只用它冻结。

    为什么单独一个读法：歌词链路要的是"**知道**没在出声"（可以停），而不是
    "**没读到**"（停了就等于一次 COM 失败把歌词冻死）。
    """
    assert R.decide(_facts(R.AUDIO_SILENT, R.SESSION_PLAYING)).silent is True
    assert R.decide(_facts(R.AUDIO_SILENT, R.SESSION_IDLE)).silent is True
    assert R.decide(_facts(R.AUDIO_UNAVAILABLE, R.SESSION_PLAYING)).silent is False
    assert R.decide(_facts(R.AUDIO_AUDIBLE, R.SESSION_PLAYING)).silent is False


def test_soft_paused_is_only_the_peak_gate():
    """``soft_paused`` 只给"峰值判暂停"这一种：调用方据此按迟滞保留上一拍。"""
    soft_rows = [
        (row[0], row[1]) for row in DECISION_TABLE if row[3]
    ]
    assert soft_rows == [(R.AUDIO_SILENT, R.SESSION_PLAYING)]


# ------------------------------------------------------------------ 理由文本


def test_silent_with_playing_session_explains_why():
    """行为改变的那一行必须在理由里说清"为什么判暂停"（否则用户只看到"不唱了"）。"""
    decision = R.decide(_facts(R.AUDIO_SILENT, R.SESSION_PLAYING))
    text = "".join(decision.reasons)
    assert "没有声音" in text or "静音" in text


def test_unavailable_audio_with_playing_session_names_the_gap():
    """读不到音频时要写清"是这条证据不可用"，不能与"没在放"同义。"""
    facts = R.Facts(
        peak=None,
        peak_available=False,
        peak_fresh=False,
        peak_reason="当前系统不支持读取输出音量峰值（仅 Windows）。",
        session=R.SESSION_PLAYING,
        session_reason="有被接受的在播会话。",
    )
    text = "".join(R.decide(facts).reasons)
    assert "不支持读取输出音量峰值" in text, "不可用原因要原样透出（可诊断）"


def test_session_reason_is_forwarded_on_veto():
    facts = _facts(R.AUDIO_AUDIBLE, R.SESSION_VETOED)
    facts = R.Facts(
        peak=0.5,
        session=R.SESSION_VETOED,
        session_reason="在播会话全部被否决（视频 / 关闭时的浏览器）。",
    )
    decision = R.decide(facts)
    assert "否决" in "".join(decision.reasons)


def test_decide_is_pure_and_repeatable():
    """同输入同输出、无副作用（判定层零 I/O 的机器凭证）。"""
    facts = _facts(R.AUDIO_SILENT, R.SESSION_PLAYING)
    first = R.decide(facts)
    second = R.decide(facts)
    assert first == second
    assert facts == _facts(R.AUDIO_SILENT, R.SESSION_PLAYING), "输入不许被改"
