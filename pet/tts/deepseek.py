# -*- coding: utf-8 -*-
"""DeepSeek 语音合成（``POST /v1/tools/tts``）—— 与 doubao / edge / mimo / sapi **并列**的一个后端。

**它为什么只加一个文件**：``pet/tts/base.py`` 定了接入契约（声明 ``fields``、实现
``plan()`` / ``synth()``），注册表由 ``pet/tts/__init__.py`` 的 import 驱动，消费方
（``pet/voice/chime.py`` / ``chime_service.py`` / ``self_talk.py``）只问注册表要 id、
labels、字段与合成计划——所以这里**不需要改任何消费方一行**。设置页的后端下拉会自动多
一项，用户在「语音报时 → 合成后端」里选 ``DeepSeek 语音`` 即启用；不选它就等于不存在
（默认仍是 edge，免费且免 Key）。

**三条实测事实写进了实现，不是注释**（``evidence/45/H0-DEEPSEEK-APP-API-PROBE-2026-11-16.md`` §2.4）：

1. **WAV 头里的长度是占位符**（``frames = 0x7FFFFFFF`` ≈ 24.8 小时），响应也没有
   ``Content-Length``（chunked）。标准 ``wave`` 解析器读出来是 24.8 小时音频，真实时长只能
   按**实收字节**算（``(bytes-44)/(24000*2)``，与 ASR 的 ``duration_ms`` 交叉核过，差 <120ms）。
   所以落盘时**重写一份真长度头**（:func:`wav_with_real_length`）——否则下游播放器与进度条
   读的是那个占位值。
2. **同一输入输出不确定**：同一句三次合成，sha256 全不同。缓存键只能由
   ``text+voice+format+filter`` 决定（见 :meth:`DeepseekTtsProvider.flavor`），拿输出字节判
   命中会永远不命中。
3. **没有变速、没有断点续传**：所以 ``plan()`` 里没有语速参数，请求体只有端点认的四个字段，
   长文本按**计费字符**切块后顺序拼接（不做时间戳对齐）。

限额（实测）：单请求 ≤10000 **计费字符**（中文 1 字 = 2 字符）、body ≤64 KiB、账号同时 ≤50；
400（参数）/401（凭据）不重试，408/429/5xx 退避重试（本实现最多 ``MAX_ATTEMPTS`` 次）。
"""

from __future__ import annotations

import json
import struct
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

from .base import TtsField, TtsProvider, TtsUnavailable, register

PROVIDER_ID = "deepseek"
#: 展示名与既有后端同一口径：括号里写「选它要付什么代价」。
LABEL = "DeepSeek 语音（需 API Key，按字符计费）"
ENDPOINT = "https://api.deepseek.com/v1/tools/tts"
SECRET_REF = "tts/deepseek_api_key"
AVAILABILITY_CODE = "deepseek_tts_key_missing"
MISSING_MESSAGE = (
    "DeepSeek 语音合成的 API Key 没配：填你 DeepSeek 账户的那把 key（只存系统钥匙串，"
    "不写进配置文件），与聊天用的 provider key 是同一把。"
)
#: 服务端拒绝 / 传输失败：**不是**「没配 Key」，两者不能用同一个码，否则降级文案会把
#: 「音色名写错了」说成「缺 Key」，排查方向直接带偏（与 doubao 的分法一致）。
API_ERROR_CODE = "deepseek_tts_api_error"
#: 响应被提前掐断 / 音频结构不成立。没有 Content-Length 可依，只能靠音频结构自校验。
TRUNCATED_CODE = "deepseek_tts_truncated"

SAMPLE_RATE = 24000
CHANNELS = 1
SAMPLE_WIDTH = 2                     # 16bit
#: 单请求计费字符上限（服务端 10000）。留一半余量：实测 24 汉字(48 计费字符)≈2.1s，
#: 10000 计费字符的理论最坏 ≈420s，切块越小越不容易撞到传输超时。
MAX_BILLED_PER_REQUEST = 2000
#: 退避重试上限（408/429/5xx 才重试；400/401 是请求与凭据问题，重试没有意义）。
MAX_ATTEMPTS = 3
TIMEOUT_S = 120

VOICE_OPTIONS = (
    ("stella", "Stella（女声，默认）"),
    ("tide", "Tide（男声）"),
)
DEFAULT_VOICE = "stella"


# ------------------------------------------------------------------ 纯层：计费字数


def billed_chars(text: str) -> int:
    """计费字符数：**中文 1 字算 2**，字母/数字/空格/标点各 1（实测口径）。

    上限按这个数算，不按 ``len(text)``——按字符数算的客户端会以为 10000 个汉字没问题，
    实际 20000 计费字符，服务端直接 400。
    """
    total = 0
    for char in str(text or ""):
        total += 2 if _is_cjk(char) else 1
    return total


def _is_cjk(char: str) -> bool:
    return (
        "\u3040" <= char <= "\u30ff"      # 日文假名
        or "\u3400" <= char <= "\u4dbf"   # 扩展 A
        or "\u4e00" <= char <= "\u9fff"   # 基本区
        or "\uf900" <= char <= "\ufaff"   # 兼容区
        or "\uff00" <= char <= "\uffef"   # 全角标点/字符
    )


def split_for_billing(text: str, limit: int = MAX_BILLED_PER_REQUEST) -> list[str]:
    """按计费字符把文本切成若干块，顺序拼接回去与原文逐字相同。

    两条边界：**不切出空块**（空 text 会被端点 400）、**单个字符永不丢**（``limit`` 再怎么
    小也至少产出一块）。切点落在字符之间，不动原文任何字节。
    """
    source = str(text or "")
    cap = max(1, int(limit))
    chunks: list[str] = []
    current: list[str] = []
    used = 0
    for char in source:
        cost = 2 if _is_cjk(char) else 1
        if current and used + cost > cap:
            chunks.append("".join(current))
            current = []
            used = 0
        current.append(char)
        used += cost
    if current:
        chunks.append("".join(current))
    return chunks


# ------------------------------------------------------------------ 纯层：WAV


def wav_payload(raw: bytes) -> bytes:
    """取出 WAV 的 PCM 数据（**按实收字节**，不看头里声明的长度）。

    服务端的头是占位符（``frames = 0x7FFFFFFF``），所以这里：
    ``RIFF``/``WAVE`` 必须成立；找到 ``data`` 块头之后，**剩余全部字节**就是数据；
    数据必须是完整采样帧（16bit 单声道 ⇒ 偶数长度），否则这次响应被掐断了 —— 抛
    :data:`TRUNCATED_CODE`。这不是过度防御：没有 ``Content-Length`` 时，结构自校验是唯一
    能发现「合成中途失败」的办法。
    """
    if len(raw) < 12 or raw[:4] != b"RIFF" or raw[8:12] != b"WAVE":
        raise TtsUnavailable(
            API_ERROR_CODE,
            "DeepSeek 返回的不是 WAV（响应可能是一段错误 JSON，而不是音频）",
        )
    offset = 12
    while offset + 8 <= len(raw):
        chunk_id = raw[offset:offset + 4]
        (declared,) = struct.unpack("<I", raw[offset + 4:offset + 8])
        body_start = offset + 8
        if chunk_id == b"data":
            # 声明长度是占位值（0x7FFFFFFF），真实数据到文件末尾；两者不一致时以**实收
            # 字节**为准（真实时长由 wav_duration_ms 按实收字节给出）。
            payload = raw[body_start:]
            if not payload:
                raise TtsUnavailable(TRUNCATED_CODE, "DeepSeek 返回的 WAV 没有音频数据")
            if len(payload) % (CHANNELS * SAMPLE_WIDTH) != 0:
                raise TtsUnavailable(
                    TRUNCATED_CODE,
                    "DeepSeek 返回的音频在中途断了（数据长度不是完整采样帧），"
                    f"实收 {len(payload)} 字节、声明 {declared} 字节",
                )
            return payload
        body_start_next = body_start + declared
        if declared == 0 or body_start_next > len(raw):
            # 占位长度的块（fmt 之后就是 data 的常见情形）不能按声明长度跳：直接放弃结构
            # 行走，退化为「从 data 头之后取全部」。
            break
        offset = body_start_next
    raise TtsUnavailable(
        TRUNCATED_CODE, "DeepSeek 返回的 WAV 结构不成立（找不到 data 块）"
    )


def wav_duration_ms(raw: bytes) -> int:
    """真实时长（毫秒）：**按实收字节算**，绝不读头里的 ``frames``。

    公式来自实测：``(bytes-44)/(24000*2)`` 秒；这里直接用 PCM 长度，
    ``len(pcm) / (rate * channels * width) * 1000``。
    """
    payload = wav_payload(raw)
    frames = len(payload) // (CHANNELS * SAMPLE_WIDTH)
    return int(round(frames * 1000 / SAMPLE_RATE))


def wav_with_real_length(raw: bytes) -> bytes:
    """把占位头换成**真长度**的头（下游播放器/进度条读的是这个）。

    只重写头，不动一个 PCM 字节；输入已经是真长度头时输出与输入等价（幂等）。
    """
    payload = wav_payload(raw)
    return _wav_from_pcm(payload)


def _wav_from_pcm(payload: bytes) -> bytes:
    byte_rate = SAMPLE_RATE * CHANNELS * SAMPLE_WIDTH
    block_align = CHANNELS * SAMPLE_WIDTH
    return (
        b"RIFF"
        + struct.pack("<I", 36 + len(payload))
        + b"WAVEfmt "
        + struct.pack("<IHHIIHH", 16, 1, CHANNELS, SAMPLE_RATE, byte_rate, block_align,
                      SAMPLE_WIDTH * 8)
        + b"data"
        + struct.pack("<I", len(payload))
        + payload
    )


# ------------------------------------------------------------------ 请求


def tts_request_body(text: str, plan: dict) -> dict:
    """端点认的**四个**字段（多一个会被拒/被忽略，少一个不成立）。"""
    return {
        "text": str(text or ""),
        "voice_id": str(plan.get("voice_id") or DEFAULT_VOICE),
        "format": "wav",
        # Markdown 过滤：实测开启后同一段带 Markdown 的文本从 361KB 降到 227KB，
        # 也就是少念一堆 ``#``/``**``。
        "filter_markdown": True,
    }


def _post_tts(text: str, plan: dict, key: str) -> bytes:
    """一次合成请求 → 原始 WAV 字节。失败抛 :class:`TtsUnavailable`（码要分得开）。

    只有 408/429/5xx 退避重试；400（参数）/401/402（凭据/余额）/404 立即失败——
    这些重试一万次结果一样，而且会把「你 key 填错了」拖成一条超时。
    """
    body = json.dumps(tts_request_body(text, plan), ensure_ascii=False).encode("utf-8")
    last_error = ""
    for attempt in range(1, MAX_ATTEMPTS + 1):
        request = urllib.request.Request(
            ENDPOINT,
            data=body,
            method="POST",
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {key}",
                # 便于服务端/我们自己的日志对照，不含任何内容。
                "X-Request-Id": str(uuid.uuid4()),
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=TIMEOUT_S) as response:
                audio = response.read()
        except urllib.error.HTTPError as error:
            detail = _error_detail(error)
            last_error = f"HTTP {error.code}：{detail}".strip("：")
            if error.code in (408, 429) or error.code >= 500:
                if attempt < MAX_ATTEMPTS:
                    time.sleep(min(2 ** (attempt - 1), 4))
                    continue
                raise TtsUnavailable(API_ERROR_CODE, f"DeepSeek 语音合成失败（{last_error}）")
            raise TtsUnavailable(API_ERROR_CODE, f"DeepSeek 语音合成失败（{last_error}）")
        except (urllib.error.URLError, TimeoutError, OSError) as error:
            last_error = f"{type(error).__name__}: {error}"
            if attempt < MAX_ATTEMPTS:
                time.sleep(min(2 ** (attempt - 1), 4))
                continue
            raise TtsUnavailable(API_ERROR_CODE, f"DeepSeek 语音合成连不上（{last_error}）")
        if not audio:
            raise TtsUnavailable(TRUNCATED_CODE, "DeepSeek 语音合成返回空音频")
        return audio
    raise TtsUnavailable(API_ERROR_CODE, f"DeepSeek 语音合成失败（{last_error}）")


def _error_detail(error: urllib.error.HTTPError) -> str:
    try:
        raw = error.read() or b""
    except Exception:  # noqa: BLE001 - 读不出 body 就只说状态码
        return ""
    try:
        payload = json.loads(raw.decode("utf-8", "replace"))
    except Exception:  # noqa: BLE001
        return raw.decode("utf-8", "replace")[:200]
    if isinstance(payload, dict):
        message = payload.get("error") or payload.get("message") or ""
        if isinstance(message, dict):
            message = message.get("message") or ""
        return str(message)[:200]
    return ""


# ------------------------------------------------------------------ provider


class DeepseekTtsProvider(TtsProvider):
    id = PROVIDER_ID
    label = LABEL
    #: 不作为别人的自动后备：它要用户自己填 key，拿它当后备等于偷偷花用户的钱。
    is_fallback = False
    availability_code = AVAILABILITY_CODE
    unavailable_message = MISSING_MESSAGE
    fields = (
        TtsField(
            "voice", "voice_chime_deepseek_voice", "音色",
            "Stella 女声 / Tide 男声",
            kind="select", default=DEFAULT_VOICE, options=VOICE_OPTIONS,
        ),
        TtsField(
            "api_key", "voice_chime_deepseek_api_key", "API Key",
            "与聊天同一把 DeepSeek Key",
            kind="secret", default="", secret_ref=SECRET_REF,
        ),
    )

    # ------------------------------------------------------------ 合同
    def plan(self, values: dict) -> dict:
        return {
            "provider": self.id,
            "api_key": str(values.get("api_key") or "").strip(),
            "voice_id": str(values.get("voice") or "").strip() or DEFAULT_VOICE,
            # 没有变速：端点不支持，plan 里就不放语速参数。
            "format": "wav",
            "ext": "wav",
        }

    def flavor(self, values: dict) -> str:
        """进缓存键的片段：**只放决定音频内容的输入**。

        输出字节不参与：实测同一输入三次 sha256 全不同，拿字节判命中会永远不命中；
        凭据也不参与（换 key 不该让已合成的句子失效）。
        """
        voice = str(values.get("voice") or "").strip() or DEFAULT_VOICE
        return f"{self.id}|{voice}|wav"

    def availability(self, values: dict) -> str:
        return "" if str(values.get("api_key") or "").strip() else AVAILABILITY_CODE

    # ------------------------------------------------------------ IO
    def synth(self, text: str, plan: dict, out_path) -> None:
        key = str(plan.get("api_key") or "").strip()
        if not key:
            raise TtsUnavailable(AVAILABILITY_CODE)
        source = str(text or "").strip()
        if not source:
            raise TtsUnavailable(API_ERROR_CODE, "要合成的话是空的")
        pieces: list[bytes] = []
        for chunk in split_for_billing(source):
            audio = _post_tts(chunk, plan, key)
            pieces.append(wav_payload(audio))
        payload = b"".join(pieces)
        if not payload:
            raise TtsUnavailable(TRUNCATED_CODE, "DeepSeek 语音合成没有产出任何音频数据")
        path = Path(out_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        # 写**真长度**的头：占位头会让播放器把 5 秒的音频当成 24.8 小时。
        path.write_bytes(_wav_from_pcm(payload))
        try:
            if not path.exists() or path.stat().st_size <= 44:
                raise TtsUnavailable(TRUNCATED_CODE, "DeepSeek 语音合成产物为空")
        except OSError as error:
            raise TtsUnavailable(API_ERROR_CODE, f"语音产物不可读：{error}") from error


PROVIDER = register(DeepseekTtsProvider())


__all__ = [
    "API_ERROR_CODE",
    "AVAILABILITY_CODE",
    "ENDPOINT",
    "LABEL",
    "MAX_ATTEMPTS",
    "MAX_BILLED_PER_REQUEST",
    "MISSING_MESSAGE",
    "PROVIDER",
    "PROVIDER_ID",
    "SAMPLE_RATE",
    "SECRET_REF",
    "TRUNCATED_CODE",
    "VOICE_OPTIONS",
    "DeepseekTtsProvider",
    "billed_chars",
    "split_for_billing",
    "tts_request_body",
    "wav_duration_ms",
    "wav_payload",
    "wav_with_real_length",
]
