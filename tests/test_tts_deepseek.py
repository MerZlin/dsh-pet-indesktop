# -*- coding: utf-8 -*-
"""DeepSeek TTS provider 的硬约束（h0-W10-BACKEND ③）。

三条都来自真实端点实测（`evidence/45/H0-DEEPSEEK-APP-API-PROBE-2026-11-16.md` §2.4），
不是推测，所以它们进测试而不是进注释：

① **WAV 头里的长度是占位符**（``frames = 0x7FFFFFFF``，约 24.8 小时），响应也**没有**
   ``Content-Length``（chunked）。真实时长只能按**实收字节**算；用标准 ``wave`` 解析会得到
   一个荒谬的时长。落盘时必须重写一份真长度的头，否则下游播放器/进度条读的是那个占位值。
② **同一输入输出不确定**（三次同一句，sha256 全不同）。缓存键只能由
   ``text+voice+format+filter`` 决定，不能拿输出字节判命中。
③ **不支持变速、不支持断点续传**。所以 plan 里不许出现语速参数，请求里不许出现 Range，
   分段只能用「按计费字符切块 + 顺序拼接」。

另外两条从限额推出来的约束：单请求 ≤10000 **计费字符**（中文 1 字 = 2 字符），
实测 24 汉字≈2.1s ⇒ 10000 计费字符最坏约 420s，所以必须切块（本实现 2000/块）。

先红后绿：本文件先写，第一轮因 ``pet.tts.deepseek`` 不存在而整组红（见
``evidence/45/w10/red-python.txt``）。
"""

from __future__ import annotations

import io
import struct
import wave
from pathlib import Path

import pytest

from pet.tts import base as tts_base
from pet.tts import deepseek


# ---------------------------------------------------------------- 夹具


def service_wav(payload: bytes, *, rate: int = deepseek.SAMPLE_RATE) -> bytes:
    """按服务端的真实形状造一个 WAV：**头里的长度是占位符**，没有真实长度。"""
    channels, bits = 1, 16
    byte_rate = rate * channels * bits // 8
    return (
        b"RIFF"
        + struct.pack("<I", 0xFFFFFFF0)                    # 占位
        + b"WAVEfmt "
        + struct.pack("<IHHIIHH", 16, 1, channels, rate, byte_rate, channels * bits // 8, bits)
        + b"data"
        + struct.pack("<I", 0x7FFFFFFF)                     # 占位（实测 0x7FFFFFFF）
        + payload
    )


def one_second_pcm() -> bytes:
    """1 秒 24 kHz/16bit/单声道 = 48000 字节（24000 帧 × 2 字节）。"""
    return b"\x00\x01" * deepseek.SAMPLE_RATE


class _Response:
    def __init__(self, payload: bytes, status: int = 200) -> None:
        self._payload = payload
        self.status = status
        self.headers = {}

    def read(self, *_args) -> bytes:
        return self._payload

    def getheader(self, _name):
        return None

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False


# ---------------------------------------------------------------- ① WAV 头的占位符


def test_declared_frames_are_a_placeholder_and_the_real_duration_comes_from_bytes() -> None:
    raw = service_wav(one_second_pcm())

    # 用标准解析器读出来是 24.8 小时——这就是那个坑，钉在这里防止有人改回去。
    with wave.open(io.BytesIO(raw)) as handle:
        declared = handle.getnframes()
    assert declared > 1_000_000, "夹具没有复现占位头，这条测试就没有意义"

    duration = deepseek.wav_duration_ms(raw)
    assert abs(duration - 1000) < 5, f"真实时长要按实收字节算，得到 {duration} ms"

    # 落盘的那一份必须带**真长度**的头，否则下游播放器读到的是占位值。
    fixed = deepseek.wav_with_real_length(raw)
    with wave.open(io.BytesIO(fixed)) as handle:
        assert handle.getnframes() == len(deepseek.wav_payload(raw)) // 2
        assert abs(handle.getnframes() / handle.getframerate() * 1000 - duration) < 5


def test_a_data_payload_that_ends_mid_sample_is_reported_as_truncated() -> None:
    # 没有 Content-Length 可依，截断只能靠音频结构自校验：16bit 单声道的数据必须是偶数长度。
    truncated = service_wav(one_second_pcm() + b"\x00")
    with pytest.raises(deepseek.TtsUnavailable) as caught:
        deepseek.wav_payload(truncated)
    assert caught.value.code == deepseek.TRUNCATED_CODE


def test_a_body_that_is_not_a_wav_is_a_failure_not_silence() -> None:
    with pytest.raises(deepseek.TtsUnavailable) as caught:
        deepseek.wav_payload(b'{"error":{"message":"invalid voice_id"}}')
    assert caught.value.code == deepseek.API_ERROR_CODE


# ---------------------------------------------------------------- ③ 无变速、无续传


def test_the_plan_has_no_speed_control_and_the_request_asks_for_none() -> None:
    plan = deepseek.PROVIDER.plan({"voice": "tide", "api_key": "k"})
    assert plan["ext"] == "wav"
    assert not any(key in plan for key in ("speed", "rate", "pitch", "tempo")), (
        "实测端点不支持变速；plan 里出现语速参数就是假装它能调"
    )
    body = deepseek.tts_request_body("你好", plan)
    assert set(body) == {"text", "voice_id", "format", "filter_markdown"}, (
        f"请求体只能是端点认的四个字段，实际 {sorted(body)}"
    )
    assert body["format"] == "wav"
    assert body["voice_id"] == "tide"
    assert "range" not in json_dumps_lower(body), "端点不支持断点续传，请求里不许有 Range"


def json_dumps_lower(value) -> str:
    import json

    return json.dumps(value, ensure_ascii=False).lower()


# ---------------------------------------------------------------- 计费字符与切块


@pytest.mark.parametrize(
    "text, expected",
    [
        ("abc", 3),
        ("你好", 4),          # 中文 1 字 = 2 计费字符
        ("你好 abc", 8),   # 2+2+1+1+1+1
        ("", 0),
    ],
)
def test_billed_characters_count_chinese_as_two(text: str, expected: int) -> None:
    assert deepseek.billed_chars(text) == expected


def test_long_text_is_split_under_the_billed_limit_and_keeps_every_character() -> None:
    text = "上海今天多云。" * 400          # 2800 汉字 = 5600 计费字符
    assert deepseek.billed_chars(text) > deepseek.MAX_BILLED_PER_REQUEST
    chunks = deepseek.split_for_billing(text)
    assert len(chunks) >= 3, f"应当切成多块，实际 {len(chunks)}"
    assert "".join(chunks) == text, "切块不许丢字、不许改写"
    assert all(deepseek.billed_chars(chunk) <= deepseek.MAX_BILLED_PER_REQUEST for chunk in chunks)
    assert all(chunk.strip() for chunk in chunks), "不许切出空块（空 text 会被端点 400）"


def test_a_single_character_over_the_limit_is_not_dropped() -> None:
    # 极端边界：下限是 1 字符，但绝不能出现「切完什么都不剩」。
    chunks = deepseek.split_for_billing("字", limit=2)
    assert chunks == ["字"]


# ---------------------------------------------------------------- provider 合同


def test_provider_contract_basics() -> None:
    provider = deepseek.PROVIDER
    assert provider.id == "deepseek"
    assert provider is tts_base.get("deepseek"), "必须注册进既有注册表（消费方一行不用改）"
    assert provider.is_fallback is False, (
        "它是用户显式选的一个后端，不是别人失败后的自动后备（后备链由用户选）"
    )
    assert provider.availability({"api_key": ""}) == deepseek.AVAILABILITY_CODE
    assert provider.availability({"api_key": "k"}) == ""
    values = {"voice": "stella", "api_key": "secret-key"}
    assert provider.flavor(values) == "deepseek|stella|wav"
    assert "secret-key" not in provider.flavor(values), "凭据绝不许进缓存键（flavor）"
    plan = provider.plan(values)
    assert plan["voice_id"] == "stella"
    assert "secret-key" in plan["api_key"], "密钥只在内存里的 plan 中，由服务层注入"


def test_the_registry_still_lists_every_existing_backend() -> None:
    # 新增一个后端不许挤掉任何人：四个既有 id 全在。
    ids = tts_base.provider_ids()
    for existing in ("edge", "mimo", "sapi", "doubao"):
        assert existing in ids, f"{existing} 被新后端挤掉了：{ids}"
    assert ids.index("deepseek") == len(ids) - 1 or "deepseek" in ids


# ---------------------------------------------------------------- synth 的真实行为


def test_synth_joins_the_pieces_and_writes_a_header_with_the_real_length(
    monkeypatch, tmp_path
) -> None:
    calls: list[dict] = []

    def fake_post(text: str, plan: dict, key: str) -> bytes:
        calls.append({"text": text, "plan": dict(plan), "key": key})
        return service_wav(one_second_pcm())

    monkeypatch.setattr(deepseek, "_post_tts", fake_post)
    out = tmp_path / "out.wav"
    deepseek.PROVIDER.synth("上海今天多云", {"api_key": "k", "voice_id": "stella"}, out)

    assert out.exists() and out.stat().st_size > 44
    assert calls and calls[0]["key"] == "k"
    with wave.open(str(out)) as handle:
        # 一句短文本 = 一块 = 1 秒；头里是**真**长度（不是 0x7FFFFFFF 那个占位）
        assert handle.getnframes() == deepseek.SAMPLE_RATE
        assert handle.getframerate() == deepseek.SAMPLE_RATE
        assert handle.getnchannels() == 1
        assert handle.getsampwidth() == 2
        assert handle.getnframes() == len(deepseek.wav_payload(out.read_bytes())) // 2


def test_every_chunk_is_its_own_request_and_the_pieces_are_concatenated(monkeypatch, tmp_path) -> None:
    texts: list[str] = []

    def fake_post(text: str, plan: dict, key: str) -> bytes:
        texts.append(text)
        return service_wav(b"\x00\x00" * 240)   # 10 ms

    monkeypatch.setattr(deepseek, "_post_tts", fake_post)
    out = tmp_path / "long.wav"
    text = "上海今天多云。" * 400
    deepseek.PROVIDER.synth(text, {"api_key": "k", "voice_id": "stella"}, out)
    assert "".join(texts) == text
    assert len(texts) == len(deepseek.split_for_billing(text))
    assert all(deepseek.billed_chars(item) <= deepseek.MAX_BILLED_PER_REQUEST for item in texts)
    with wave.open(str(out)) as handle:
        assert handle.getnframes() == len(texts) * 240


def test_a_missing_key_still_reports_the_key_code(tmp_path) -> None:
    with pytest.raises(deepseek.TtsUnavailable) as caught:
        deepseek.PROVIDER.synth("你好", {"api_key": "", "voice_id": "stella"}, tmp_path / "x.wav")
    assert caught.value.code == deepseek.AVAILABILITY_CODE


def test_a_server_rejection_is_not_reported_as_a_missing_key(monkeypatch, tmp_path) -> None:
    def fake_post(text: str, plan: dict, key: str) -> bytes:
        raise deepseek.TtsUnavailable(deepseek.API_ERROR_CODE, "400 Invalid voice_id 'nobody'")

    monkeypatch.setattr(deepseek, "_post_tts", fake_post)
    with pytest.raises(deepseek.TtsUnavailable) as caught:
        deepseek.PROVIDER.synth("你好", {"api_key": "k", "voice_id": "stella"}, tmp_path / "x.wav")
    assert caught.value.code == deepseek.API_ERROR_CODE


def test_a_transport_failure_is_not_labelled_as_a_missing_key(monkeypatch, tmp_path) -> None:
    def fake_post(text: str, plan: dict, key: str) -> bytes:
        raise deepseek.TtsUnavailable(deepseek.API_ERROR_CODE, "connection reset")

    monkeypatch.setattr(deepseek, "_post_tts", fake_post)
    with pytest.raises(deepseek.TtsUnavailable) as caught:
        deepseek.PROVIDER.synth("你好", {"api_key": "k", "voice_id": "stella"}, tmp_path / "x.wav")
    assert caught.value.code != deepseek.AVAILABILITY_CODE


# ---------------------------------------------------------------- ② 输出不确定


def test_the_cache_key_never_contains_the_output_bytes_or_the_key() -> None:
    provider = deepseek.PROVIDER
    values = {"voice": "stella", "api_key": "secret-key"}
    flavor = provider.flavor(values)
    assert flavor == "deepseek|stella|wav"
    # 实测同一输入三次输出字节全不同 ⇒ 拿输出字节当缓存键的那套实现必然永远不命中。
    assert "sha" not in flavor.lower() and "secret" not in flavor


def test_http_error_codes_are_mapped_the_way_the_probe_measured(monkeypatch) -> None:
    import urllib.error

    def raising(status: int):
        def fake_urlopen(request, timeout=None):  # noqa: ARG001
            raise urllib.error.HTTPError(
                deepseek.ENDPOINT, status, "boom", {}, io.BytesIO(b'{"error":{"message":"x"}}')
            )

        return fake_urlopen

    # 400 是请求构造问题：不重试，直接可见失败。
    monkeypatch.setattr(deepseek.urllib.request, "urlopen", raising(400))
    with pytest.raises(deepseek.TtsUnavailable) as caught:
        deepseek._post_tts("你好", {"voice_id": "stella"}, "k")
    assert caught.value.code == deepseek.API_ERROR_CODE
    assert "400" in str(caught.value)


def test_a_429_is_retried_a_bounded_number_of_times(monkeypatch) -> None:
    import urllib.error

    attempts: list[int] = []

    def fake_urlopen(request, timeout=None):  # noqa: ARG001
        attempts.append(1)
        if len(attempts) < 2:
            raise urllib.error.HTTPError(
                deepseek.ENDPOINT, 429, "slow down", {}, io.BytesIO(b"{}")
            )
        return _Response(service_wav(one_second_pcm()))

    monkeypatch.setattr(deepseek.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(deepseek.time, "sleep", lambda _seconds: None)
    audio = deepseek._post_tts("你好", {"voice_id": "stella"}, "k")
    assert audio.startswith(b"RIFF")
    assert len(attempts) == 2, "429 应当退避后重试一次"

    attempts.clear()

    def always_429(request, timeout=None):  # noqa: ARG001
        attempts.append(1)
        raise urllib.error.HTTPError(deepseek.ENDPOINT, 429, "slow down", {}, io.BytesIO(b"{}"))

    monkeypatch.setattr(deepseek.urllib.request, "urlopen", always_429)
    with pytest.raises(deepseek.TtsUnavailable):
        deepseek._post_tts("你好", {"voice_id": "stella"}, "k")
    assert len(attempts) <= deepseek.MAX_ATTEMPTS, "重试必须有上限"
