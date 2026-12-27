# -*- coding: utf-8 -*-
"""edge-tts provider：微软在线音色，免 Key，默认作为后备后端。

依赖 ``edge_tts``（可选依赖）：模块顶层**只做 find_spec 探测**，真正的 import 推迟到
``synth()``——首次 import 实测 ~1.4s 且常驻内存，而语音报时默认关闭，顶层 import
等于让每个用户白付这笔钱。

**两条实机踩过的坑**（2026-09-22 排查 edge 合成失败时定位）：

1. 微软会**下架音色**。老清单里 31 款有 10 款已经查不到（晓涵/晓辰/晓梦/晓墨/晓秋/
   晓睿/晓双/晓萱/晓颜/晓悠），配上它们只会得到 ``NoAudioReceived``——用户看到的是
   「声音没了」，不是「音色不存在」。对策：``preflight()`` 把音色分成**可用 / 已知
   不可用 / 未知**三态（见该方法文档）——「已知不可用」换默认音色并给出说明，
   「未知」保留用户设定（issue #450：ja-JP 这类清单外但真实可用的音色曾被当成已下架
   静默换成晓晓）；``synth()`` 里再兜一次底。
2. **连发请求会偶发** ``NoAudioReceived``（实测 en-US 那批间隔 6 秒重试全部成功，
   连发则整批失败）。对策：``synth()`` 内置重试 + 间隔，且主音色反复失败时退到默认音色。

在线音色表通过 ``refresh_voice_list()`` 拉取并缓存（TTL ``VOICE_LIST_TTL_S``）；
**它只允许在后台合成线程里调用**——``preflight()`` 跑在 GUI 线程，只看缓存/内置清单。
缓存过期（超过 TTL）之后那份表**不再拥有判据权**：``live_voice_list()`` 一律返回
``None``（未知），否则半天前的快照会把微软**刚上线**的音色判成已下架。

失败诊断跟合成本体一起落在这里（``pet/tts_diagnostics``）：对用户只给分类后的人话，
细节进日志，且**两边都不回显签名 URL、令牌与代理凭据**——provider 是本后端唯一的
合成入口，异常文本也就只在这里能被拦住。
"""

from __future__ import annotations

import asyncio
import importlib.util
import logging
import threading
import time
from pathlib import Path

from ..tts_diagnostics import describe_failure, missing_dependency_hint
from .base import TtsField, TtsProvider, TtsUnavailable, register

logger = logging.getLogger(__name__)

DEFAULT_VOICE = "zh-CN-XiaoxiaoNeural"
DEFAULT_RATE = 0  # 语速偏移（%），范围约 -100 ~ +100
DEFAULT_PITCH = 0  # 音调偏移（Hz），范围约 -50 ~ +50
AVAILABILITY_CODE = "edge-tts-missing"
#: 缺依赖时给用户看的话：**单一来源**是 ``pet/tts_diagnostics``（它认得打包版——
#: 打包版用户没地方 pip install，该说「更新或重装」）。导入期取值即可：冻结与否
#: 是进程启动就定下的属性（``sys.frozen``），不会在运行期变。
MISSING_MESSAGE = missing_dependency_hint()

#: 合成失败时的重试次数与间隔（避开连发限流；实测间隔重试能救回偶发的 NoAudioReceived）
EDGE_RETRY_TIMES = 2
EDGE_RETRY_DELAY_S = 1.5
#: 在线音色表缓存时长。它同时是**两件事**的时限，不是只有一件：①多久去重拉一次
#: （``refresh_voice_list()`` 复用缓存）；②**多久之后这份表不再拥有判据权**
#: （``live_voice_list()`` 过期即算未知）。两条判据共用同一个常数，否则会出现
#: 「缓存还热、判据已过期」或反之，而那正是 issue #450 第二半的形态。
VOICE_LIST_TTL_S = 6 * 3600


class _EmptyAudio(RuntimeError):
    """服务端「成功」但没给音频（0 字节产物）——按失败处理，不能留下空缓存。"""


# 中英文音色下拉列表（value=音色名，label=友好中文标签）。
# **2026-09-22 按微软在线音色表重建**：删掉已下线的 10 款，补上在线的新音色。
# 这份清单同时是「拿不到在线表」时的兜底校验集，所以宁可少列也不要留死音色。
VOICE_OPTIONS: tuple[tuple[str, str], ...] = (
    ("zh-CN-XiaoxiaoNeural", "晓晓（女 · 自然）"),
    ("zh-CN-XiaoyiNeural", "晓伊（女 · 活泼）"),
    ("zh-CN-YunjianNeural", "云健（男 · 浑厚）"),
    ("zh-CN-YunxiNeural", "云希（男 · 阳光）"),
    ("zh-CN-YunxiaNeural", "云夏（男 · 少年）"),
    ("zh-CN-YunyangNeural", "云扬（男 · 新闻播报）"),
    ("zh-CN-liaoning-XiaobeiNeural", "晓北（女 · 东北腔）"),
    ("zh-CN-shaanxi-XiaoniNeural", "晓妮（女 · 陕西腔）"),
    ("zh-TW-HsiaoChenNeural", "曉臻（女 · 台灣腔）"),
    ("zh-TW-HsiaoYuNeural", "曉雨（女 · 台灣腔）"),
    ("zh-TW-YunJheNeural", "雲哲（男 · 台灣腔）"),
    ("zh-HK-HiuGaaiNeural", "曉佳（女 · 粵語）"),
    ("zh-HK-HiuMaanNeural", "曉文（女 · 粵語）"),
    ("zh-HK-WanLungNeural", "雲龍（男 · 粵語）"),
    ("en-US-AriaNeural", "Aria（英文女声 · 自然）"),
    ("en-US-JennyNeural", "Jenny（英文女声 · 甜美）"),
    ("en-US-MichelleNeural", "Michelle（英文女声 · 温暖）"),
    ("en-US-AnaNeural", "Ana（英文女声 · 童声）"),
    ("en-US-AvaNeural", "Ava（英文女声 · 新一代）"),
    ("en-US-EmmaNeural", "Emma（英文女声 · 新一代）"),
    ("en-US-GuyNeural", "Guy（英文男声 · 沉稳）"),
    ("en-US-ChristopherNeural", "Christopher（英文男声 · 沉稳）"),
    ("en-US-EricNeural", "Eric（英文男声 · 年轻）"),
    ("en-US-RogerNeural", "Roger（英文男声 · 成熟）"),
    ("en-US-AndrewNeural", "Andrew（英文男声 · 新一代）"),
    ("en-US-BrianNeural", "Brian（英文男声 · 新一代）"),
    ("en-US-SteffanNeural", "Steffan（英文男声 · 沉稳）"),
    ("en-US-AvaMultilingualNeural", "Ava（多语言女声）"),
    ("en-US-EmmaMultilingualNeural", "Emma（多语言女声）"),
    ("en-US-AndrewMultilingualNeural", "Andrew（多语言男声）"),
    ("en-US-BrianMultilingualNeural", "Brian（多语言男声）"),
    ("en-GB-SoniaNeural", "Sonia（英音女声）"),
    ("en-GB-RyanNeural", "Ryan（英音男声）"),
    ("en-GB-LibbyNeural", "Libby（英音女声）"),
    ("en-GB-MaisieNeural", "Maisie（英音女童）"),
    ("en-GB-ThomasNeural", "Thomas（英音男声）"),
)


#: 2026-09-22 实测已从微软在线音色表下线的音色（我们老清单里的）——只用于把
#: 「你配的那个音色已经没了」这件事说成人话（中文名），并可在设置页标出来。
DEPRECATED_VOICE_LABELS = {
    "zh-CN-XiaochenNeural": "晓辰",
    "zh-CN-XiaohanNeural": "晓涵",
    "zh-CN-XiaomengNeural": "晓梦",
    "zh-CN-XiaomoNeural": "晓墨",
    "zh-CN-XiaoqiuNeural": "晓秋",
    "zh-CN-XiaoruiNeural": "晓睿",
    "zh-CN-XiaoshuangNeural": "晓双",
    "zh-CN-XiaoxuanNeural": "晓萱",
    "zh-CN-XiaoyanNeural": "晓颜",
    "zh-CN-XiaoyouNeural": "晓悠",
}


def voice_label(value) -> str:
    """音色的中文名：内置清单 → 已下线映射 → 原样返回 id。用于给用户看的提示。"""
    voice = str(value or "").strip()
    for name, label in VOICE_OPTIONS:
        if name == voice:
            return label.split("（")[0]
    return DEPRECATED_VOICE_LABELS.get(voice, voice)


def clean_voice(value) -> str:
    """清洗音色名：仅保留可见字符，超长截断，空值回落默认。"""
    text = str(value or "").strip()
    return text[:64] if text else DEFAULT_VOICE


def clean_rate(value) -> int:
    """清洗语速偏移（%）：钳制到 [-100, 100]。"""
    try:
        number = int(value)
    except (TypeError, ValueError):
        return DEFAULT_RATE
    return max(-100, min(100, number))


def clean_pitch(value) -> int:
    """清洗音调偏移（Hz）：钳制到 [-50, 50]。"""
    try:
        number = int(value)
    except (TypeError, ValueError):
        return DEFAULT_PITCH
    return max(-50, min(50, number))


def edge_rate_arg(rate) -> str:
    """edge-tts rate 参数：如 +10% / -20% / +0%。"""
    value = clean_rate(rate)
    sign = "+" if value >= 0 else ""
    return f"{sign}{value}%"


def edge_pitch_arg(pitch) -> str:
    """edge-tts pitch 参数：如 +5Hz / -10Hz / +0Hz。"""
    value = clean_pitch(pitch)
    sign = "+" if value >= 0 else ""
    return f"{sign}{value}Hz"


def _probe() -> bool:
    """**不 import 本体**地探测 edge-tts 是否可用。"""
    try:
        return importlib.util.find_spec("edge_tts") is not None
    except (ImportError, ValueError):
        # 父包缺失 / sys.modules 里被置 None 等异常形态：一律按不可用处理。
        return False


def resolve_proxy() -> str | None:
    """edge-tts 要显式吃进去的系统代理。

    edge-tts 的合成与音色列表走 aiohttp 的 WSS/HTTPS，而 aiohttp 默认
    ``trust_env=False``——**不读环境变量里的代理**，所以直连被拦时不会自动走系统
    代理。这里从系统设置（Windows 注册表 / 环境变量，经 ``urllib.request.getproxies()``）
    取代理并显式传给 edge-tts；读不到就返回 ``None``（直连，保持原行为）。
    """
    try:
        import urllib.request

        proxies = urllib.request.getproxies()
    except Exception:  # noqa: BLE001 —— 代理探测失败不该阻断合成
        return None
    return proxies.get("https") or proxies.get("http") or None


# 惰性探测结果（模块顶层，但不 import 本体）。测试可 monkeypatch 本标志。
_EDGE_TTS_AVAILABLE = _probe()


def edge_tts_available() -> bool:
    return bool(_EDGE_TTS_AVAILABLE)


# ---------------------------------------------------------------- 在线音色表
_bundled_voices: frozenset[str] = frozenset(value for value, _label in VOICE_OPTIONS)
_live_voices: frozenset[str] | None = None
_live_fetched_at = 0.0
_voice_lock = threading.Lock()

#: 「代理尚未解析」的哨兵：``_save()`` 的参数默认值。显式传 ``None`` 的意思是
#: **已确认直连**，不能拿它当「没传」——否则每次重试都要再问一次系统代理。
_PROXY_UNRESOLVED = object()


def bundled_voices() -> frozenset[str]:
    """内置（随包发布）音色集合——拿不到在线表时的校验集。"""
    return _bundled_voices


def known_voices() -> frozenset[str]:
    """当前可用于「认识这个音色吗」判定的集合：**有效的**在线表在手就用它，否则退回内置表。

    它**只回答"熟不熟悉"**：不熟悉既不等于已下架，也不等于可用——那两件事由
    ``preflight()`` 结合 ``live_voice_list()`` / ``DEPRECATED_VOICE_LABELS`` 判。

    **不联网**，可以放心在 GUI 线程（preflight）里调。
    """
    live = live_voice_list()
    return live if live is not None else _bundled_voices


def live_voice_list(*, now: float | None = None) -> frozenset[str] | None:
    """**仍然有效**的在线音色表快照；``None`` = 手上没有可作判据的在线知识。

    ``None`` 的含义要读准：**不是"音色都下架了"，而是"这件事我说不了"**。三种情形都
    归到这里：①还没取到；②取到的是空集合（``refresh_voice_list()`` 本就不缓存空结果）；
    ③取到了、但已经放了超过 ``VOICE_LIST_TTL_S``。

    第 ③ 条是 issue #450 的第二半：微软往表里加新音色时，我们手上可能还是半天前那份，
    拿它判「不在表里 = 已下架」会把**刚上线**的音色静默换成默认音色——和当初把 ja-JP
    判死是同一类错。过期的表只算未知：``preflight()`` 因此保留用户设定，真失败由
    ``synth()`` 的先试后退兜底。这条路不会救回真下线的音色：它们在
    ``DEPRECATED_VOICE_LABELS`` 里，命中即换默认音色，与在线表新旧无关。

    这条判据只有这一个出处：``known_voices()`` 的退回内置、``refresh_voice_list()`` 的
    「要不要重拉」、``preflight()`` 的「在线表算不算权威」都读它。**不联网**，可以在
    GUI 线程（preflight）里调。``now`` 只给用例注入时钟，产品调用点一律省略。
    """
    clock = time.time() if now is None else float(now)
    with _voice_lock:
        live, fetched_at = _live_voices, _live_fetched_at
    if not live:
        return None
    if clock - fetched_at >= VOICE_LIST_TTL_S:
        return None
    return live


def _store_live_voices(voices) -> None:
    """记住一份在线音色表，连同它的取回时刻（**落表**的唯一写入点；清空见
    ``reset_voice_cache()``）。

    两个字段必须一起写：只写表不写时刻，下一次读取会把它当成年深日久的旧表而丢掉
    （issue #450 第二半判的就是"多久以前的表不算数"）。
    """
    global _live_voices, _live_fetched_at
    with _voice_lock:
        _live_voices = frozenset(voices)
        _live_fetched_at = time.time()


def refresh_voice_list(*, force: bool = False, timeout: float = 10.0) -> frozenset[str] | None:
    """拉一次微软在线音色表并缓存（**会联网**，只该在后台合成线程里调）。

    失败/超时返回 ``None`` 并保留旧缓存（联网失败不该让报时跟着失败）——那份旧缓存在
    ``VOICE_LIST_TTL_S`` 之后自然失效，不会再以"权威"的身份出现在 ``preflight()`` 里。
    """
    if not force:
        cached = live_voice_list()
        if cached is not None:
            return cached
    proxy = resolve_proxy()
    try:
        import edge_tts

        raw = asyncio.run(asyncio.wait_for(edge_tts.list_voices(proxy=proxy), timeout=timeout))
        voices = frozenset(str(item.get("ShortName") or "") for item in raw)
        voices = frozenset(name for name in voices if name)
    except Exception as exc:  # noqa: BLE001 —— 拉不到不是错误，用旧的就够
        # 只记脱敏行（类型/版本/HTTP 状态/走没走代理），不回显 URL、令牌与代理凭据。
        logger.debug("拉取在线音色表失败（沿用内置/旧表）：%s",
                     describe_failure(exc, proxy_used=bool(proxy))[1])
        return None
    if not voices:
        return None
    _store_live_voices(voices)
    return voices


def reset_voice_cache() -> None:
    """清掉在线音色表缓存（测试用）。"""
    global _live_voices, _live_fetched_at
    with _voice_lock:
        _live_voices = None
        _live_fetched_at = 0.0


def _discard(path) -> None:
    """删掉本次失败留下的产物。

    合成总是**先建文件再写**，半截/0 字节文件留在缓存目录会被后续「文件非空即命中」
    的判定当成已有缓存，播出来是一声静音且再也不重合成——所以每次失败都必须清掉。
    """
    try:
        Path(path).unlink(missing_ok=True)
    except OSError:
        pass


class EdgeTtsProvider(TtsProvider):
    id = "edge"
    label = "edge-tts（微软 · 免 Key）"
    is_fallback = True
    availability_code = AVAILABILITY_CODE
    unavailable_message = MISSING_MESSAGE
    fields = (
        TtsField(
            "voice", "voice_chime_voice", "音色",
            "微软在线音色，不用配 Key。",
            kind="select", default=DEFAULT_VOICE, options=VOICE_OPTIONS,
        ),
        TtsField(
            "rate", "voice_chime_rate", "语速",
            "0 正常，正数更快，负数更慢。",
            kind="number", default=DEFAULT_RATE, minimum=-100, maximum=100, suffix=" %",
        ),
        TtsField(
            "pitch", "voice_chime_pitch", "音调",
            "0 正常，正数更尖，负数更低。",
            kind="number", default=DEFAULT_PITCH, minimum=-50, maximum=50, suffix=" Hz",
        ),
    )

    def plan(self, values: dict) -> dict:
        return {
            "provider": self.id,
            "voice": clean_voice(values.get("voice")),
            "rate": edge_rate_arg(values.get("rate")),
            "pitch": edge_pitch_arg(values.get("pitch")),
            "ext": "mp3",
        }

    def flavor(self, values: dict) -> str:
        # 历史格式逐字节保持：老缓存升级后仍能命中。
        return (
            f"{clean_voice(values.get('voice'))}"
            f"|{edge_rate_arg(values.get('rate'))}|{edge_pitch_arg(values.get('pitch'))}"
        )

    def availability(self, values: dict) -> str:
        return "" if edge_tts_available() else AVAILABILITY_CODE

    def preflight(self, values: dict) -> tuple[dict, str]:
        """音色分三态：可用原样返回、已知不可用换默认、未知保留用户设定。

        「不在我们认识的那份清单里」**不等于**「微软下架了」（issue #450）：开机首次
        报时发生在任何合成之前，那一刻在线音色表必然还没取到，内置清单是唯一的知识。
        拿它当权威会把 ja-JP 这类清单外但真实可用的音色静默换成默认音色，还给出
        错误归因。所以判据分三档：

        - **可用**：``known_voices()`` 认识它（有效的在线表在手时以在线表为准，否则内置表）；
        - **已知不可用**：有效的在线表在手且不含它，或它在我们维护的
          ``DEPRECATED_VOICE_LABELS`` 里——换成默认音色并说明，与旧行为一致；
        - **未知**：以上都不是（典型：在线表还没取到、或手上那份已经过期，且音色也不在
          内置清单里）——保留用户的选择，只如实说"还没确认，真失败会兜底"。

        跑在 GUI 线程：只读缓存，**不联网**。真正的兜底在 ``synth()``（先试用户选的
        音色，失败再退默认音色）。
        """
        voice = clean_voice(values.get("voice"))
        if not edge_tts_available() or voice in known_voices():
            return values, ""
        # 「在线表在手」= 有效期内（``live_voice_list()`` 自己判过期）。过期只算未知，
        # 但下线名单是硬知识、与表的新旧无关，所以它单独成一条 or 分支。
        if live_voice_list() is not None or voice in DEPRECATED_VOICE_LABELS:
            note = (
                f"音色「{voice_label(voice)}」已不在微软在线音色表里（多半被下架了），"
                f"本次改用默认音色「{voice_label(DEFAULT_VOICE)}」；"
                "可在 设置 → 语音 → 语音报时 → 音色 里换一个可用的。"
            )
            return {**values, "voice": DEFAULT_VOICE}, note
        note = (
            f"暂时没能确认音色「{voice_label(voice)}」是否仍可用"
            f"（手上的微软在线音色表还没取到或已过期），"
            f"本次先按你的设定继续；万一合成失败会自动改用默认音色"
            f"「{voice_label(DEFAULT_VOICE)}」。"
        )
        return values, note

    def synth(self, text: str, plan: dict, out_path) -> None:
        # 惰性导入：只在真的要合成的后台线程里付这笔 import 成本。
        try:
            import edge_tts
        except Exception as exc:  # noqa: BLE001 —— 统一转成「不可用」信号
            raise TtsUnavailable(AVAILABILITY_CODE, f"edge-tts 不可导入：{exc}") from exc

        # 后台线程：有网就顺手刷新在线音色表（失败无所谓：旧表留着续命，但它一过期就
        # 只算未知，不会再拿半天前的快照判新音色「已下架」）
        refresh_voice_list()

        voice = clean_voice(plan.get("voice"))
        checked, _note = self.preflight({"voice": voice})
        voice = clean_voice(checked.get("voice"))

        # 代理只解析一次：既喂给 Communicate，也作为失败诊断里的 route 口径。
        proxy = resolve_proxy()
        proxy_used = bool(proxy)

        candidates = [voice]
        if voice != DEFAULT_VOICE:
            # 主音色反复失败（下架、限流、参数被拒）时退到默认音色再试一轮
            candidates.append(DEFAULT_VOICE)
        errors: list[str] = []
        for candidate in candidates:
            for attempt in range(1, EDGE_RETRY_TIMES + 1):
                try:
                    asyncio.run(self._save(edge_tts, text, candidate, plan, out_path, proxy))
                    if out_path.exists() and out_path.stat().st_size > 0:
                        if candidate != voice:
                            logger.warning(
                                "音色 %s 合成失败，已改用默认音色 %s", voice, candidate
                            )
                        return
                    raise _EmptyAudio("服务端未返回音频（空文件）")
                except _EmptyAudio as exc:
                    # 空音频也走同一套重试：偶发的「没给音频」多半是连发被拒。
                    errors.append(str(exc))
                    _discard(out_path)
                except Exception as exc:  # noqa: BLE001 —— 记下来，重试/换音色
                    # 对用户只说分类后的人话：异常文本里可能带签名 URL、令牌或代理
                    # 凭据，一律不进用户可见的错误串；细节进日志，且只记脱敏行。
                    message, diagnostic = describe_failure(exc, proxy_used=proxy_used)
                    errors.append(message)
                    logger.warning("edge-tts 合成失败（%s 第%d次）：%s",
                                   candidate, attempt, diagnostic)
                    _discard(out_path)
                if attempt < EDGE_RETRY_TIMES:
                    time.sleep(EDGE_RETRY_DELAY_S)  # 间隔重试：连发会被偶发拒绝
        raise RuntimeError("edge-tts 合成失败 → " + "；".join(errors[-4:]))

    @staticmethod
    async def _save(edge_tts, text: str, voice: str, plan: dict, out_path, proxy=_PROXY_UNRESOLVED) -> None:
        communicate = edge_tts.Communicate(
            text,
            voice,
            rate=plan.get("rate") or edge_rate_arg(DEFAULT_RATE),
            pitch=plan.get("pitch") or edge_pitch_arg(DEFAULT_PITCH),
            proxy=resolve_proxy() if proxy is _PROXY_UNRESOLVED else proxy,
        )
        await communicate.save(str(out_path))


PROVIDER = register(EdgeTtsProvider())
