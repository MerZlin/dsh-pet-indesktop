# -*- coding: utf-8 -*-
"""edge-tts provider 的健壮性回归（2026-09-22 实机排查后补）。

事故背景：用户报「edge 语音合成失败」。实机查下来是两件事叠加：

1. 微软**下架了音色**——老清单 31 款里有 10 款（晓涵/晓辰/晓梦/晓墨/晓秋/晓睿/晓双/
   晓萱/晓颜/晓悠）已不在在线音色表里，配上它们只会得到 ``NoAudioReceived``，用户
   看到的是「声音没了」；她配置里用的正是晓涵。
2. **连发请求会偶发** ``NoAudioReceived``（同一批 en-US 音色间隔 6 秒重试全部成功，
   连发则整批失败），于是缓存里堆了一串 0 字节 mp3。

本文件锁住四条对策：内置清单不再含已知下线音色、preflight 换音色并说明、synth 重试、
synth 主音色失败退默认音色。全部用例不打网络（edge_tts 用替身）。
"""

from __future__ import annotations

import asyncio
import logging
import sys
import time
import types
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pet.tts import edge as edge_mod  # noqa: E402

#: 2026-09-22 实测已从微软在线音色表消失的 10 款（我方老清单里的）
KNOWN_DEAD_VOICES = (
    "zh-CN-XiaochenNeural",
    "zh-CN-XiaohanNeural",
    "zh-CN-XiaomengNeural",
    "zh-CN-XiaomoNeural",
    "zh-CN-XiaoqiuNeural",
    "zh-CN-XiaoruiNeural",
    "zh-CN-XiaoshuangNeural",
    "zh-CN-XiaoxuanNeural",
    "zh-CN-XiaoyanNeural",
    "zh-CN-XiaoyouNeural",
)


@pytest.fixture(autouse=True)
def _clean_voice_cache():
    edge_mod.reset_voice_cache()
    yield
    edge_mod.reset_voice_cache()


class _FakeCommunicate:
    """edge_tts.Communicate 替身：按脚本决定第几次成功、产出多长。"""

    calls: list[tuple[str, str]] = []
    #: 每次调用后的结局：'ok' 写字节；'empty' 写 0 字节；'raise' 抛 NoAudioReceived
    plan: list[str] = ["ok"]
    payload = b"MP3-BYTES"

    def __init__(self, text, voice, rate=None, pitch=None, proxy=None):
        self.voice = voice

    async def save(self, path):
        index = len(_FakeCommunicate.calls)
        _FakeCommunicate.calls.append((self.voice, str(path)))
        outcome = _FakeCommunicate.plan[min(index, len(_FakeCommunicate.plan) - 1)]
        if outcome == "raise":
            raise RuntimeError("NoAudioReceived: No audio was received.")
        if outcome == "empty":
            Path(path).write_bytes(b"")
            return
        Path(path).write_bytes(_FakeCommunicate.payload)


def _install_fake_edge_tts(monkeypatch, *, live_voices=None):
    """装一个假的 edge_tts 模块（不联网），并让 provider 认为它可用。"""
    module = types.ModuleType("edge_tts")

    async def list_voices(proxy=None):
        return [{"ShortName": name} for name in (live_voices or [])]

    module.list_voices = list_voices
    module.Communicate = _FakeCommunicate
    monkeypatch.setitem(sys.modules, "edge_tts", module)
    monkeypatch.setattr(edge_mod, "_EDGE_TTS_AVAILABLE", True)
    monkeypatch.setattr(edge_mod, "EDGE_RETRY_DELAY_S", 0.0)  # 测试别真睡
    _FakeCommunicate.calls = []
    _FakeCommunicate.plan = ["ok"]
    return module


# ============================================================ 清单与校验集


def test_bundled_voice_list_drops_dead_voices():
    """内置清单不得再包含已知下线音色（否则用户一选就是静音）。"""
    bundled = edge_mod.bundled_voices()
    still_there = [v for v in KNOWN_DEAD_VOICES if v in bundled]
    assert still_there == [], f"这些音色已下线，不该留在内置清单里：{still_there}"
    assert edge_mod.DEFAULT_VOICE in bundled, "默认音色必须在清单里"
    assert len(bundled) >= 20, "清单不该被削得太狠（在线仍有 36 款中英音色）"


def test_known_voices_prefers_live_cache_else_bundled(monkeypatch):
    """拿不到在线表时退回内置清单；拉到之后以在线表为准。"""
    assert edge_mod.known_voices() == edge_mod.bundled_voices()

    _install_fake_edge_tts(monkeypatch, live_voices=["zh-CN-XiaoxiaoNeural", "en-US-AriaNeural"])
    refreshed = edge_mod.refresh_voice_list(force=True)
    assert refreshed == frozenset({"zh-CN-XiaoxiaoNeural", "en-US-AriaNeural"})
    assert edge_mod.known_voices() == refreshed


def test_refresh_voice_list_failure_keeps_previous(monkeypatch):
    """在线表拉取失败不该让报时跟着失败：保留旧值并返回 None。"""
    _install_fake_edge_tts(monkeypatch, live_voices=["zh-CN-XiaoxiaoNeural"])

    async def boom():
        raise RuntimeError("网络不通")

    sys.modules["edge_tts"].list_voices = boom
    assert edge_mod.refresh_voice_list(force=True) is None
    assert edge_mod.known_voices() == edge_mod.bundled_voices(), "失败后仍用内置清单"


# ============================================================ preflight


def test_voice_label_prefers_bundled_then_deprecated_map():
    """提示里说人话：「晓涵」而不是 zh-CN-XiaohanNeural（随 provider 一起搬来）。"""
    assert edge_mod.voice_label("zh-CN-XiaoxiaoNeural") == "晓晓"
    assert edge_mod.voice_label("zh-CN-XiaohanNeural") == "晓涵"
    assert edge_mod.voice_label("some-unknown-voice") == "some-unknown-voice"


def test_preflight_swaps_removed_voice_and_explains(monkeypatch):
    """配置音色已下线：换默认音色并给出「换哪一个」的说明（GUI 线程不联网）。"""
    _install_fake_edge_tts(monkeypatch, live_voices=["zh-CN-XiaoxiaoNeural", "zh-CN-XiaoyiNeural"])

    values, note = edge_mod.PROVIDER.preflight({"voice": "zh-CN-XiaohanNeural", "rate": 0, "pitch": 29})

    assert values["voice"] == edge_mod.DEFAULT_VOICE
    assert values["pitch"] == 29, "只改音色，别的参数不动"
    assert "晓涵" in note and "晓晓" in note, "提示里要说人话（中文名），不是音色 id"
    assert "音色" in note and "设置" in note, "提示要告诉用户去哪里换"


def test_preflight_keeps_live_voice_and_silent_when_unavailable(monkeypatch):
    """在线音色原样返回；edge-tts 本身不可用时不改配置（免得误导）。"""
    _install_fake_edge_tts(monkeypatch, live_voices=["zh-CN-XiaoxiaoNeural"])
    values, note = edge_mod.PROVIDER.preflight({"voice": "zh-CN-XiaoxiaoNeural"})
    assert values["voice"] == "zh-CN-XiaoxiaoNeural" and note == ""

    monkeypatch.setattr(edge_mod, "_EDGE_TTS_AVAILABLE", False)
    values, note = edge_mod.PROVIDER.preflight({"voice": "zh-CN-XiaohanNeural"})
    assert values["voice"] == "zh-CN-XiaohanNeural" and note == ""


#: issue #450 报告者用的音色：微软在线表里确实有，但**不在我们内置的清单里**。
UNBUNDLED_LIVE_VOICE = "ja-JP-NanamiNeural"


def _age_live_table(monkeypatch, seconds_ago: float) -> None:
    """把在线表的取回时刻拨老（不联网、不睡觉：时钟就是那个常量本身）。"""
    monkeypatch.setattr(edge_mod, "_live_fetched_at", time.time() - seconds_ago)


def test_preflight_keeps_unknown_voice_when_live_list_absent(monkeypatch):
    """在线音色表还没取到、音色又不在内置清单里：**不许**改用户设定（issue #450）。

    「我们的小清单里没有」不等于「微软下架了」：开机首次报时发生在任何合成之前，
    那一刻在线表必然还没取到，内置清单是唯一的知识。旧实现把它当权威，静默改成
    晓晓，还给了错误归因——报告者的 ja-JP 音色就是这样失效的。
    """
    _install_fake_edge_tts(monkeypatch)  # 装了 edge-tts，但一次也没拉过在线表
    assert edge_mod.known_voices() == edge_mod.bundled_voices(), "前提：没有在线表"

    values, note = edge_mod.PROVIDER.preflight(
        {"voice": UNBUNDLED_LIVE_VOICE, "rate": 10, "pitch": 29}
    )

    assert values["voice"] == UNBUNDLED_LIVE_VOICE, "未知音色必须原样保留，不得静默换默认"
    assert values["rate"] == 10 and values["pitch"] == 29, "只判音色，别的参数不动"
    assert "下架" not in note and "已不在" not in note, (
        f"没有证据就不能说它被下架了：{note}"
    )
    assert "默认音色" in note, f"说明里要交代真失败了会兜底成什么：{note}"


def test_preflight_keeps_unknown_voice_absent_from_live_list(monkeypatch):
    """在线表在手但是**空的**：等于没有可用知识，仍按未知处理，不换音色。

    空清单不是权威——``known_voices()`` 本来就在在线表取不到时退回内置清单
    （判据是 ``live_voice_list()`` 返回 ``None``，空集合算"没取到"）。preflight 必须用
    同一条判据，否则任何一次只拿到半截/空表的刷新都会把清单外的音色全判成已下架。
    """
    _install_fake_edge_tts(monkeypatch)
    monkeypatch.setattr(edge_mod, "_live_voices", frozenset())
    assert edge_mod.known_voices() == edge_mod.bundled_voices(), "前提：空表退回内置清单"

    values, note = edge_mod.PROVIDER.preflight({"voice": UNBUNDLED_LIVE_VOICE})

    assert values["voice"] == UNBUNDLED_LIVE_VOICE, "空表不能当作「确认下架」的依据"
    assert "下架" not in note and "已不在" not in note, f"不许给出下架归因：{note}"


def test_preflight_swaps_voice_missing_from_the_live_table(monkeypatch):
    """在线表**确实在手**且不含它：这才是「已知不可用」，照旧换默认音色并说明。

    这一条守住本批没有把"换音色"整条路径也一起放宽掉：真下线的音色（在线表在手
    却查不到它）仍然换成默认音色，用户不至于对着静音干等。
    """
    _install_fake_edge_tts(monkeypatch, live_voices=["zh-CN-XiaoxiaoNeural", "en-US-AriaNeural"])
    assert edge_mod.refresh_voice_list(force=True) == frozenset(
        {"zh-CN-XiaoxiaoNeural", "en-US-AriaNeural"}
    ), "前提：在线表在手"

    values, note = edge_mod.PROVIDER.preflight(
        {"voice": UNBUNDLED_LIVE_VOICE, "rate": 0, "pitch": 0}
    )

    assert values["voice"] == edge_mod.DEFAULT_VOICE
    assert "已不在微软在线音色表里" in note
    assert edge_mod.voice_label(edge_mod.DEFAULT_VOICE) in note, "说明要说改成哪一个（说人话）"


# ============================================================ 在线表过期：只算未知


def test_live_voice_list_goes_unknown_at_the_ttl_boundary():
    """TTL 是**判据权**的时限：表还在内存里，到点也不再算"知道"。

    判据只有一处（``live_voice_list()``），``known_voices()`` / ``refresh_voice_list()``
    / ``preflight()`` 全读它；``now`` 让用例直接注入时钟，不睡觉、不联网。
    """
    edge_mod._store_live_voices(frozenset({"zh-CN-XiaoxiaoNeural"}))  # autouse fixture 会清
    stamp = edge_mod._live_fetched_at
    ttl = edge_mod.VOICE_LIST_TTL_S

    assert edge_mod.live_voice_list(now=stamp) == frozenset({"zh-CN-XiaoxiaoNeural"})
    assert edge_mod.live_voice_list(now=stamp + ttl - 1) is not None, "TTL 内仍然有效"
    assert edge_mod.live_voice_list(now=stamp + ttl) is None, "到点即失效（>= 就是过期）"


def test_expired_live_table_is_unknown_not_authoritative(monkeypatch):
    """6 小时前取到的那份表过期后只算未知：**不许**据此把音色判成已下架。

    微软往表里加新音色时，我们手上可能还是半天前那份；拿它判「不在表里 = 已下架」
    会把**刚上线**的音色静默换成默认音色，与 issue #450 把 ja-JP 判死是同一类错。
    同一条用例先钉"表新时它确实是权威"（真下架路径没被放宽），再钉"过期后不是"。
    """
    _install_fake_edge_tts(monkeypatch, live_voices=["zh-CN-XiaoxiaoNeural", "en-US-AriaNeural"])
    assert edge_mod.refresh_voice_list(force=True) is not None, "前提：在线表取到且新鲜"

    values, note = edge_mod.PROVIDER.preflight({"voice": UNBUNDLED_LIVE_VOICE})
    assert values["voice"] == edge_mod.DEFAULT_VOICE, "新鲜的表仍然是权威"
    assert "已不在微软在线音色表里" in note

    _age_live_table(monkeypatch, edge_mod.VOICE_LIST_TTL_S + 1)
    assert edge_mod.live_voice_list() is None, "过期表不算知识"
    assert edge_mod.known_voices() == edge_mod.bundled_voices(), "过期后退回内置清单"

    values, note = edge_mod.PROVIDER.preflight(
        {"voice": UNBUNDLED_LIVE_VOICE, "rate": 10, "pitch": 29}
    )
    assert values["voice"] == UNBUNDLED_LIVE_VOICE, "过期表不得把音色判成已下架"
    assert values["rate"] == 10 and values["pitch"] == 29, "只判音色，别的参数不动"
    assert "下架" not in note and "已不在" not in note, f"没有权威就不能给下架归因：{note}"
    assert "过期" in note, f"说明要交代真实原因（表过期），不是含糊一句「还没取到」：{note}"


def test_expired_live_table_is_refetched_instead_of_reused(monkeypatch):
    """「要不要重拉」与「能不能当权威」是同一条 TTL 判据，不许各算一套。"""
    calls: list[int] = []
    module = _install_fake_edge_tts(monkeypatch, live_voices=["zh-CN-XiaoxiaoNeural"])

    async def counting_list_voices(proxy=None):
        calls.append(1)
        return [{"ShortName": "zh-CN-XiaoxiaoNeural"}]

    module.list_voices = counting_list_voices

    assert edge_mod.refresh_voice_list() is not None
    assert len(calls) == 1, "首次必须真的拉一次"
    assert edge_mod.refresh_voice_list() is not None
    assert len(calls) == 1, "TTL 内复用缓存，不重复联网"

    _age_live_table(monkeypatch, edge_mod.VOICE_LIST_TTL_S + 1)
    assert edge_mod.refresh_voice_list() is not None, "过期后必须重拉"
    assert len(calls) == 2


def test_deprecated_voice_is_still_swapped_while_the_table_is_expired(monkeypatch):
    """下线名单是硬知识：在线表过期不影响它（#450 已绿的三态语义不许被本批放宽）。"""
    _install_fake_edge_tts(monkeypatch, live_voices=["zh-CN-XiaoxiaoNeural"])
    assert edge_mod.refresh_voice_list(force=True) is not None
    _age_live_table(monkeypatch, edge_mod.VOICE_LIST_TTL_S + 1)

    values, note = edge_mod.PROVIDER.preflight({"voice": "zh-CN-XiaohanNeural"})

    assert values["voice"] == edge_mod.DEFAULT_VOICE, "名单内音色必须换掉，与表新旧无关"
    assert "已不在微软在线音色表里" in note
    assert "晓涵" in note and "晓晓" in note, "提示仍要说人话"


# ============================================================ 单一真源：chime 只再导出


def test_chime_reexports_the_provider_voice_knowledge():
    """音色知识只有一份：``pet/voice/chime.py`` 的同名符号必须是 provider 的同一个对象。

    两份拷贝一旦漂移就会自相矛盾——提示里说「晓涵」、preflight 的判据却不认晓涵。
    用 ``is`` 而不是 ``==``：值相等但各自一份拷贝，正是这条要挡住的东西。
    """
    from pet.voice import chime

    assert chime.VOICE_OPTIONS is edge_mod.VOICE_OPTIONS
    assert chime.DEPRECATED_VOICE_LABELS is edge_mod.DEPRECATED_VOICE_LABELS
    assert chime.voice_label is edge_mod.voice_label
    assert chime.clean_voice is edge_mod.clean_voice
    assert chime.clean_rate is edge_mod.clean_rate
    assert chime.clean_pitch is edge_mod.clean_pitch
    assert chime.edge_rate_arg is edge_mod.edge_rate_arg
    assert chime.edge_pitch_arg is edge_mod.edge_pitch_arg
    assert chime.DEFAULT_VOICE == edge_mod.DEFAULT_VOICE
    assert chime.DEFAULT_RATE == edge_mod.DEFAULT_RATE
    assert chime.DEFAULT_PITCH == edge_mod.DEFAULT_PITCH


# ============================================================ synth 重试与兜底


def test_synth_retries_then_succeeds(monkeypatch, tmp_path):
    """连发被偶发拒绝：重试后成功（这是 0 字节 mp3 的直接对策）。"""
    _install_fake_edge_tts(monkeypatch, live_voices=["zh-CN-XiaoxiaoNeural"])
    _FakeCommunicate.plan = ["raise", "ok"]
    out = tmp_path / "chime.mp3"

    edge_mod.PROVIDER.synth("现在是上午九点整。", {"voice": "zh-CN-XiaoxiaoNeural",
                                                 "rate": "+0%", "pitch": "+0Hz"}, out)

    assert len(_FakeCommunicate.calls) == 2, "第一次失败后必须重试"
    assert out.read_bytes() == _FakeCommunicate.payload


def test_synth_falls_back_to_default_voice(monkeypatch, tmp_path):
    """主音色怎么试都不行：退到默认音色，产出的音频照常可用。"""
    _install_fake_edge_tts(monkeypatch, live_voices=["zh-CN-XiaoxiaoNeural", "zh-CN-XiaoyiNeural"])
    # 前两次（主音色）失败，之后（默认音色）成功
    _FakeCommunicate.plan = ["raise", "raise", "ok"]
    out = tmp_path / "chime.mp3"

    edge_mod.PROVIDER.synth("现在是上午九点整。", {"voice": "zh-CN-XiaoyiNeural",
                                                 "rate": "+0%", "pitch": "+0Hz"}, out)

    voices = [voice for voice, _path in _FakeCommunicate.calls]
    assert voices[:2] == ["zh-CN-XiaoyiNeural", "zh-CN-XiaoyiNeural"]
    assert voices[-1] == edge_mod.DEFAULT_VOICE, "最后必须退到默认音色"
    assert out.stat().st_size > 0


def test_synth_treats_empty_file_as_failure(monkeypatch, tmp_path):
    """服务端「成功」但没给音频（0 字节）也要算失败，不能留下空缓存。"""
    _install_fake_edge_tts(monkeypatch, live_voices=["zh-CN-XiaoxiaoNeural"])
    _FakeCommunicate.plan = ["empty"]
    out = tmp_path / "chime.mp3"

    with pytest.raises(RuntimeError, match="合成失败"):
        edge_mod.PROVIDER.synth("现在是上午九点整。",
                                {"voice": "zh-CN-XiaoxiaoNeural", "rate": "+0%", "pitch": "+0Hz"}, out)

    assert not out.exists(), "失败产物必须清掉"


# ============================================================ 失败诊断（脱敏）


class _CredentialedFailure(Exception):
    """真实形态的失败：aiohttp 的异常文本里就带着签名 URL 与代理凭据。"""

    status = 403


@pytest.mark.parametrize(
    "error,expected",
    [
        (type("NoAudioReceived", (Exception,), {})("PRIVATE_TOKEN"), "未返回音频"),
        (_CredentialedFailure(
            "wss://host/?token=PRIVATE_TOKEN http://user:PRIVATE_PASSWORD@proxy"), "403"),
    ],
    ids=["no-audio", "http-403"],
)
def test_synth_failure_is_classified_and_credential_free(
    monkeypatch, tmp_path, caplog, error, expected
):
    """失败诊断（287 的口径搬进 provider）：用户可见的错误串只给分类后的人话，
    细节进日志且只记脱敏行——**异常原文里的签名 URL、令牌与代理凭据两边都不许出现**。

    同时守住「失败产物必须清掉」：合成是先建文件再写，半截文件留在缓存目录会被
    「文件非空即命中」判成已有缓存，播出来是一声静音且再也不重合成。
    """
    module = _install_fake_edge_tts(monkeypatch, live_voices=[edge_mod.DEFAULT_VOICE])
    monkeypatch.setattr("urllib.request.getproxies", dict)  # 直连（route=direct）

    class FailingCommunicate:
        def __init__(self, text, voice, **kwargs):
            pass

        async def save(self, path):
            Path(path).write_bytes(b"\x00half")  # 半截产物
            raise error

    module.Communicate = FailingCommunicate
    caplog.set_level(logging.DEBUG)
    out = tmp_path / "chime.mp3"

    with pytest.raises(RuntimeError) as excinfo:
        edge_mod.PROVIDER.synth("现在是上午九点整。",
                                {"voice": edge_mod.DEFAULT_VOICE,
                                 "rate": "+0%", "pitch": "+0Hz"}, out)

    message = str(excinfo.value)
    assert expected in message, f"用户看到的是分类结果，不是异常原文：{message}"
    assert "PRIVATE_TOKEN" not in message + caplog.text
    assert "PRIVATE_PASSWORD" not in message + caplog.text
    assert "version=" in caplog.text and "route=" in caplog.text, (
        f"日志要有可排查的脱敏细节（类型/版本/HTTP 状态/走没走代理）：{caplog.text}"
    )
    assert not out.exists(), "失败产物必须清掉"


def test_synth_refreshes_live_voice_list_in_background(monkeypatch, tmp_path):
    """合成线程顺手刷新在线音色表（GUI 线程不做这事）。"""
    calls: list[int] = []
    module = _install_fake_edge_tts(monkeypatch, live_voices=["zh-CN-XiaoxiaoNeural"])

    async def counting_list_voices(proxy=None):
        calls.append(1)
        return [{"ShortName": "zh-CN-XiaoxiaoNeural"}]

    module.list_voices = counting_list_voices
    out = tmp_path / "chime.mp3"
    edge_mod.PROVIDER.synth("现在是上午九点整。",
                            {"voice": "zh-CN-XiaoxiaoNeural", "rate": "+0%", "pitch": "+0Hz"}, out)

    assert calls == [1], "合成时应刷新一次在线音色表"
    assert asyncio.get_event_loop_policy() is not None  # 用例本身不依赖事件循环状态


# ============================================================ 服务层：提示只弹一次


def test_service_announces_voice_substitution_once(monkeypatch):
    """服务层把 preflight 的说明转达给用户，且同一进程内只弹一次。"""
    from pet.voice.chime import normalize_chime_config
    from pet.voice.chime_service import VoiceChimeService

    _install_fake_edge_tts(monkeypatch, live_voices=["zh-CN-XiaoxiaoNeural"])
    import pet.voice.chime_service as svc_mod

    monkeypatch.setattr(svc_mod, "_ANNOUNCED_NOTES", set())

    service = VoiceChimeService.__new__(VoiceChimeService)
    service._cfg = normalize_chime_config({
        "voice_chime_tts_backend": "edge",
        "voice_chime_voice": "zh-CN-XiaohanNeural",
    })
    service._secret_values = lambda: {}
    bubbles: list[str] = []
    service._bubble = lambda note: bubbles.append(note)

    first = service._usable_attempts()
    second = service._usable_attempts()

    assert first and first[0].values["voice"] == edge_mod.DEFAULT_VOICE, (
        "已下线的音色必须被换成默认音色（否则用户只会听到静音）"
    )
    assert first[0].plan["voice"] == edge_mod.DEFAULT_VOICE, "plan 也要跟着换"
    assert len(bubbles) == 1, "同一条提示每个进程只弹一次"
    assert "晓涵" in bubbles[0]
    assert second[0].values["voice"] == edge_mod.DEFAULT_VOICE


def test_service_hands_the_unbundled_voice_to_synthesis_when_live_list_absent(monkeypatch):
    """在线表还没取到时，真正交给合成的是**用户选的那把嗓子**（issue #450）。

    ``_usable_attempts()`` 的 values/plan 就是 ``_fire`` 与预合成实际传给 ``synth()``
    的东西，所以这条钉的是用户可见行为本身（而不是 preflight 的返回值）：静默换成
    晓晓的话，这里第一个断言就会红。也顺带钉住"只如实说一句、不限次数刷屏"。
    """
    import pet.voice.chime_service as svc_mod
    from pet.voice.chime import normalize_chime_config
    from pet.voice.chime_service import VoiceChimeService

    _install_fake_edge_tts(monkeypatch)  # 装了 edge-tts，但一次也没拉过在线表
    monkeypatch.setattr(svc_mod, "_ANNOUNCED_NOTES", set())

    service = VoiceChimeService.__new__(VoiceChimeService)
    service._cfg = normalize_chime_config({
        "voice_chime_tts_backend": "edge",
        "voice_chime_voice": UNBUNDLED_LIVE_VOICE,
    })
    service._secret_values = lambda: {}
    bubbles: list[str] = []
    service._bubble = lambda note: bubbles.append(note)

    attempts = service._usable_attempts()

    assert attempts, "edge 后端必须仍是可用的尝试"
    assert attempts[0].plan["voice"] == UNBUNDLED_LIVE_VOICE, (
        "交给合成的音色被换掉了：用户设定的 ja-JP 没走到 synth"
    )
    assert len(bubbles) == 1, "如实说一句「还没确认」，每个进程只弹一次"
    assert UNBUNDLED_LIVE_VOICE in bubbles[0]
