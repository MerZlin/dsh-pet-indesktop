"""语音服务：后端链、缓存、重试与凭据；**Qt-free、网络实现只在 net/**。

``SpeechService`` 是 ``HostPorts.speech`` 背后的实现的一半（另一半是
``petcore.ui.ports.CoreSpeechPort``，负责后台线程与共享音频通道）：

- :meth:`SpeechService.providers` / :meth:`preflight` / :meth:`effective_voice`
  **只看配置、凭据与 ``find_spec``，不联网**，可以在 GUI 线程直接调；
- :meth:`SpeechService.synthesize` 是阻塞的（调用方放后台线程）：先查缓存，
  未命中才调合成器，产物先写临时文件再原子换入缓存目录；
- 合成器可注入（``synthesizer(provider_id, request, out_path)``），测试因此
  完全不碰网络与音频设备；
- 失败收敛成 :class:`petcore.contracts.speech.SpeechError`，``reason`` 用稳定分类。

凭据（豆包 / MiMo 的 API Key）只进注入的 ``credentials``，owner 是
``speech.<provider>``；本模块不写 ``config.json``，也不回显 Key。
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable

from ..contracts.speech import (
    SPEECH_REASONS,
    SpeechError,
    SpeechProviderInfo,
    SpeechRequest,
    SpeechResult,
)
from .cache import SpeechCache

logger = logging.getLogger("petcore.speech")

DEFAULT_BACKEND = "edge"
DEFAULT_FALLBACK = "sapi"
#: 主音色最多试几次（失败后间隔 ``RETRY_DELAY_S`` 再来一次）
RETRY_ATTEMPTS = 2
#: 一次回退到默认音色时只试一次
FALLBACK_ATTEMPTS = 1
RETRY_DELAY_S = 1.5
#: edge-tts 未命中缓存时的最小请求间隔，降低高频说话触发微软风控的概率
EDGE_MIN_INTERVAL_S = 1.5
#: edge-tts 触发限流/风控后的指数退避冷却阶梯（秒）
EDGE_COOLDOWN_STEPS_S: tuple[float, ...] = (30.0, 60.0, 180.0, 300.0)
#: 非限流类连续合成失败达到该次数后也进入冷却保护（显式 rate_limit 第 1 次即冷却）
EDGE_FAILURE_THRESHOLD = 2
DEFAULT_CACHE_LIMIT = 200
CREDENTIAL_OWNER = "speech.{provider}"

Synthesizer = Callable[[str, SpeechRequest, Path], None]


def _short_lang(value: Any, default: str) -> str:
    """语言码：只留短 token（``zh`` / ``en`` / ``ja`` / ``all_zh``…），非法回默认。

    GPT-SoVITS 各版本支持的语言集合不一样，这里不做白名单——交给服务端按版本
    拒绝并给出可见错误，比在客户端把可用语言写死更稳。
    """
    text = str(value or "").strip().lower()
    if not text or len(text) > 12:
        return default
    return text if all(char.isalnum() or char == "_" for char in text) else default


class SpeechService:
    def __init__(
        self,
        root: Path,
        *,
        config: Any = None,
        credentials: Any = None,
        synthesizer: Synthesizer | None = None,
        edge_min_interval_s: float | None = None,
        clock: Callable[[], float] | None = None,
        sleep: Callable[[float], None] | None = None,
    ) -> None:
        self.root = Path(root)
        self.config = config
        self.credentials = credentials
        self._synthesizer = synthesizer
        self._cache = SpeechCache(self.root, limit=self.cache_limit())
        self._edge_min_interval_override = edge_min_interval_s
        self._clock: Callable[[], float] = clock or time.monotonic
        self._sleep: Callable[[float], None] = sleep or time.sleep
        self._edge_lock = threading.Lock()
        self._edge_last_call: float | None = None
        self._edge_cooldown_until: float = 0.0
        self._edge_cooldown_level: int = 0
        self._edge_cooldown_epoch: int = 0
        self._edge_consecutive_failures: int = 0

    # ------------------------------------------------------------ 配置
    def _cfg(self, key: str, default: Any) -> Any:
        getter = getattr(self.config, "get", None)
        if not callable(getter):
            return default
        try:
            value = getter(key, default)
        except Exception:  # noqa: BLE001 - 配置坏掉不该让语音不可用
            return default
        return default if value is None else value

    def backend(self) -> str:
        return self._clean_id(self._cfg("speech_backend", DEFAULT_BACKEND), DEFAULT_BACKEND)

    def fallback(self) -> str:
        text = str(self._cfg("speech_fallback", DEFAULT_FALLBACK) or "").strip().lower()
        return text

    def cache_limit(self) -> int:
        try:
            value = int(self._cfg("speech_cache_limit", DEFAULT_CACHE_LIMIT))
        except (TypeError, ValueError):
            value = DEFAULT_CACHE_LIMIT
        return max(10, min(2000, value))

    # ------------------------------------------------------------ 端口
    @property
    def cache(self) -> SpeechCache:
        return self._cache

    def cache_dir(self) -> Path:
        return self._cache.directory()

    def providers(self) -> tuple[SpeechProviderInfo, ...]:
        net_tts = self._net()
        infos: list[SpeechProviderInfo] = []
        for spec in net_tts.PROVIDER_SPECS.values():
            available, reason = net_tts.provider_available(spec.id)
            if available:
                available, reason = self._config_gate(spec.id)
            if available and spec.secret_fields:
                required = [
                    field for field in spec.secret_fields
                    if field not in spec.optional_secrets
                ]
                if not all(self._secret(spec.id, field) for field in required):
                    available, reason = False, "auth"
            infos.append(
                SpeechProviderInfo(
                    id=spec.id,
                    label=spec.label,
                    online=bool(spec.online),
                    fields=tuple(spec.fields),
                    available=bool(available),
                    reason=str(reason or ""),
                )
            )
        return tuple(infos)

    def preflight(self, provider: str = "") -> str:
        """解析本次要用的后端（离线）。显式 provider 无效/不可用时沿回退链走。"""
        net_tts = self._net()
        chain: list[str] = []
        explicit = self._clean_id(provider, "")
        if explicit:
            chain.append(explicit)
        chain.extend(self._chain())
        for candidate in chain:
            if candidate in net_tts.PROVIDER_SPECS and self._ready(candidate):
                return candidate
        for candidate in chain:
            if candidate in net_tts.PROVIDER_SPECS:
                return candidate
        return DEFAULT_BACKEND

    def effective_voice(self, provider: str = "") -> str:
        """``preflight`` 之后真正会用的音色（离线；已失效音色换成默认音色）。"""
        resolved = self.preflight(provider)
        return self._voice_for(resolved, "")

    # ------------------------------------------------------------ edge 节流与熔断
    def edge_cooldown_remaining(self) -> float:
        """返回 edge-tts 当前风控冷却剩余秒数（<=0 表示未在冷却）。"""
        with self._edge_lock:
            remaining = self._edge_cooldown_until - float(self._clock())
        return max(0.0, remaining)

    def _effective_edge_min_interval(self) -> float:
        if self._edge_min_interval_override is not None:
            return max(0.0, float(self._edge_min_interval_override))
        if self._synthesizer is not None:
            return 0.0
        return max(0.0, float(EDGE_MIN_INTERVAL_S))

    def _pace_edge(self) -> None:
        interval = self._effective_edge_min_interval()
        if interval <= 0.0:
            return
        with self._edge_lock:
            now = float(self._clock())
            if self._edge_last_call is None or (now - self._edge_last_call) >= interval:
                self._edge_last_call = now
                wait = 0.0
            else:
                next_slot = self._edge_last_call + interval
                self._edge_last_call = next_slot
                wait = max(0.0, next_slot - now)
        if wait > 0.0:
            self._sleep(wait)

    def _trip_edge_cooldown(self) -> float:
        steps = EDGE_COOLDOWN_STEPS_S or (30.0,)
        with self._edge_lock:
            index = min(self._edge_cooldown_level, len(steps) - 1)
            duration = max(0.0, float(steps[index]))
            self._edge_cooldown_level = min(self._edge_cooldown_level + 1, len(steps))
            self._edge_cooldown_until = float(self._clock()) + duration
            self._edge_cooldown_epoch += 1
        logger.warning("edge-tts rate-limited/throttled; cooling down for %.0fs", duration)
        return duration

    def _reset_edge_health(self, *, expected_epoch: int | None = None) -> None:
        with self._edge_lock:
            if expected_epoch is not None and self._edge_cooldown_epoch != expected_epoch:
                return
            self._edge_cooldown_until = 0.0
            self._edge_cooldown_level = 0
            self._edge_consecutive_failures = 0

    def _offline_fallback_provider(self, primary: str) -> str:
        """解析允许运行期自动回退的**本机离线**后端（绝不自动切到付费云端或远端 HTTP）。"""
        net_tts = self._net()
        fallback = self.fallback()
        if not fallback or fallback == primary:
            return ""
        spec = net_tts.PROVIDER_SPECS.get(fallback)
        if spec is None or bool(spec.online):
            return ""
        if fallback == "local":
            endpoint = str(self._local_settings().get("endpoint") or "").strip()
            if not net_tts.is_loopback_endpoint(endpoint):
                return ""
        return fallback if self._ready(fallback) else ""

    def _synthesize_with_provider(
        self,
        provider: str,
        request: SpeechRequest,
        *,
        single_attempt: bool = False,
        requested_voice: str = "",
        respect_edge_cooldown: bool = False,
    ) -> SpeechResult:
        text = str(request.text)
        net_tts = self._net()
        suffix = self._suffix_for(provider)
        voice = self._voice_for(provider, requested_voice)
        flavor = self._flavor(provider, voice, request)

        cached = self._cache.hit(provider, flavor, text, suffix=suffix)
        if cached is not None:
            return SpeechResult(
                path=cached,
                provider=provider,
                voice=voice,
                cached=True,
                text=text,
                volume=self._volume_value(request.volume),
            )

        default_voice = net_tts.DEFAULT_VOICES.get(provider, "")
        candidates = [voice]
        if not single_attempt and default_voice and default_voice != voice:
            candidates.append(default_voice)

        last = SpeechError("unavailable")
        for index, candidate in enumerate(candidates):
            # 缓存键必须按**实际使用的音色**算：兜底音色的产物写进首选音色的键，
            # 之后同一句台词会永远播默认音色，却报告成用户选的那个（审计 AUD-20）。
            candidate_flavor = self._flavor(provider, candidate, request)
            destination = self._cache.path(provider, candidate_flavor, text, suffix=suffix)
            if index:
                cached_fallback = self._cache.hit(
                    provider, candidate_flavor, text, suffix=suffix
                )
                if cached_fallback is not None:
                    return SpeechResult(
                        path=cached_fallback,
                        provider=provider,
                        voice=candidate,
                        cached=True,
                        text=text,
                        volume=self._volume_value(request.volume),
                    )
            tries = 1 if single_attempt else (RETRY_ATTEMPTS if index == 0 else FALLBACK_ATTEMPTS)
            for attempt in range(tries):
                if provider == "edge" and respect_edge_cooldown and self.edge_cooldown_remaining() > 0.0:
                    raise SpeechError("rate_limit", "edge-tts 限流冷却中，稍后自动恢复")
                if attempt:
                    self._sleep(RETRY_DELAY_S)
                    if provider == "edge" and respect_edge_cooldown and self.edge_cooldown_remaining() > 0.0:
                        raise SpeechError("rate_limit", "edge-tts 限流冷却中，稍后自动恢复")
                if provider == "edge":
                    self._pace_edge()
                attempt_request = replace(
                    request, provider=provider, voice=candidate, text=text
                )
                temp = self._cache.temp_path(destination)
                try:
                    self._call(provider, attempt_request, temp)
                    self._cache.replace(temp, destination)
                except SpeechError as exc:
                    last = exc
                except Exception as exc:  # noqa: BLE001 - 统一收敛成 reason
                    last = SpeechError(self._reason(exc), type(exc).__name__)
                else:
                    self._trim()
                    return SpeechResult(
                        path=destination,
                        provider=provider,
                        voice=candidate,
                        cached=False,
                        text=text,
                        volume=self._volume_value(request.volume),
                    )
                finally:
                    self._cache.discard(temp)
                if provider == "edge" and last.reason == "rate_limit":
                    # 明确命中微软限流：立即停止连撞重试与默认音色重试，避免加重风控。
                    raise last
        raise last

    # ------------------------------------------------------------ 合成
    def synthesize(self, request: SpeechRequest) -> SpeechResult:
        text = str(getattr(request, "text", "") or "")
        if not text.strip():
            raise SpeechError("protocol", "没有要合成的文字")
        # 留空的语速/音量沿用语音页的全局值；显式传值优先（voice.chime 等）。
        request = replace(
            request,
            text=text,
            rate=self._rate_value(request.rate),
            volume=self._volume_value(request.volume),
        )

        explicit_provider = self._clean_id(request.provider, "")
        provider = self.preflight(request.provider)

        # 冷却期内仍优先命中主后端本地缓存：已有缓存直接播原音色，零联网。
        if provider == "edge" and not explicit_provider and self.edge_cooldown_remaining() > 0.0:
            net_tts = self._net()
            suffix = self._suffix_for(provider)
            voice = self._voice_for(provider, request.voice)
            default_voice = net_tts.DEFAULT_VOICES.get(provider, "")
            cache_voices = [voice]
            if default_voice and default_voice != voice:
                cache_voices.append(default_voice)
            for candidate in cache_voices:
                cached = self._cache.hit(
                    provider, self._flavor(provider, candidate, request), text, suffix=suffix
                )
                if cached is not None:
                    return SpeechResult(
                        path=cached,
                        provider=provider,
                        voice=candidate,
                        cached=True,
                        text=text,
                        volume=self._volume_value(request.volume),
                    )
            fallback = self._offline_fallback_provider(provider)
            if fallback:
                return self._synthesize_with_provider(
                    fallback,
                    replace(request, provider=fallback, voice=""),
                    single_attempt=True,
                    requested_voice="",
                )
            raise SpeechError("rate_limit", "edge-tts 限流冷却中，稍后自动恢复")

        with self._edge_lock:
            start_epoch = self._edge_cooldown_epoch
        try:
            result = self._synthesize_with_provider(
                provider,
                request,
                requested_voice=request.voice,
                respect_edge_cooldown=not explicit_provider,
            )
        except SpeechError as last:
            if provider == "edge":
                if last.reason == "rate_limit":
                    if self.edge_cooldown_remaining() <= 0.0:
                        self._trip_edge_cooldown()
                    if not explicit_provider:
                        fallback = self._offline_fallback_provider(provider)
                        if fallback:
                            try:
                                return self._synthesize_with_provider(
                                    fallback,
                                    replace(request, provider=fallback, voice=""),
                                    single_attempt=True,
                                    requested_voice="",
                                )
                            except SpeechError:
                                pass
                else:
                    should_trip = False
                    with self._edge_lock:
                        self._edge_consecutive_failures += 1
                        if self._edge_consecutive_failures >= max(1, int(EDGE_FAILURE_THRESHOLD)):
                            should_trip = True
                    if should_trip:
                        self._trip_edge_cooldown()
            raise last

        if provider == "edge" and not result.cached:
            self._reset_edge_health(expected_epoch=start_epoch)
        return result

    # ------------------------------------------------------------ 凭据
    def set_secret(self, provider: str, field: str, value: str) -> None:
        spec = self._spec(provider)
        if spec is None or field not in spec.secret_fields:
            raise ValueError(f"unknown speech secret: {provider}.{field}")
        if self.credentials is None:
            raise SpeechError("unavailable", "凭据存储不可用")
        owner = CREDENTIAL_OWNER.format(provider=spec.id)
        try:
            self.credentials.set(owner, str(field), str(value or ""))
        except Exception as exc:  # noqa: BLE001 - 钥匙串坏了也不能抛给界面
            raise SpeechError("unavailable", "凭据存储不可用") from exc

    def secret_status(self, provider: str) -> dict[str, bool]:
        spec = self._spec(provider)
        if spec is None:
            return {}
        return {field: bool(self._secret(spec.id, field)) for field in spec.secret_fields}

    # ------------------------------------------------------------ 内部
    def _net(self):
        from ..net import tts as net_tts

        return net_tts

    def _spec(self, provider: str):
        net_tts = self._net()
        return net_tts.PROVIDER_SPECS.get(str(provider or "").strip().lower())

    @staticmethod
    def _clean_id(value: Any, default: str) -> str:
        text = str(value or "").strip().lower()
        return text or default

    def _chain(self) -> tuple[str, ...]:
        chain = [self.backend()]
        fallback = self.fallback()
        if fallback and fallback not in chain:
            chain.append(fallback)
        return tuple(chain)

    def _ready(self, provider: str) -> bool:
        net_tts = self._net()
        available, _reason = net_tts.provider_available(provider)
        if not available:
            return False
        available, _reason = self._config_gate(provider)
        if not available:
            return False
        spec = net_tts.PROVIDER_SPECS.get(provider)
        for field in getattr(spec, "secret_fields", ()):
            if field in getattr(spec, "optional_secrets", ()):
                continue
            if not self._secret(provider, field):
                return False
        return True

    def _secret(self, provider: str, field: str) -> str:
        if self.credentials is None or not field:
            return ""
        owner = CREDENTIAL_OWNER.format(provider=provider)
        try:
            value = self.credentials.get(owner, str(field))
        except Exception:  # noqa: BLE001 - 读不到就按没配
            return ""
        return str(value or "")

    def _configured_voice(self, provider: str) -> str:
        key = {
            "doubao": "speech_doubao_voice",
            "mimo": "speech_mimo_voice",
            "local": "speech_local_voice",
            "sapi": "speech_sapi_voice",
        }.get(provider, "speech_voice")
        return str(self._cfg(key, "") or "").strip()[:64]

    def _voice_for(self, provider: str, requested: str) -> str:
        net_tts = self._net()
        default = str(net_tts.DEFAULT_VOICES.get(provider, "") or "")
        voice = str(requested or "").strip()[:64] or self._configured_voice(provider)
        if provider == "edge" and voice:
            # 微软会下架音色；配置里存着的老名字直接换成默认音色（离线判断）。
            if voice not in net_tts.edge_known_voices():
                return default
        return voice or default

    def _flavor(self, provider: str, voice: str, request: SpeechRequest) -> str:
        try:
            rate = float(request.rate)
        except (TypeError, ValueError):
            rate = 1.0
        try:
            pitch = float(request.pitch)
        except (TypeError, ValueError):
            pitch = 0.0
        try:
            volume = float(request.volume)
        except (TypeError, ValueError):
            volume = 1.0
        flavor = f"{provider}|{voice}|{rate:.3f}|{pitch:.3f}|{volume:.3f}"
        if provider == "local":
            # 本地服务的地址/协议/路径/模型/格式都会改变声音；GPT-SoVITS 还要按
            # 参考音频与提示文本区分——换了参考音频却不换键，会把上一个音色的
            # 音频当命中（与兜底音色缓存键同一类审计）。
            local = self._local_settings()
            flavor = "|".join(
                (
                    flavor,
                    str(local["endpoint"]),
                    str(local["protocol"]),
                    str(local["path"]),
                    str(local["model"]),
                    str(local["format"]),
                    str(local["ref_audio"]),
                    str(local["prompt_text"]),
                    str(local["prompt_lang"]),
                    str(local["text_lang"]),
                )
            )
        return flavor

    def _local_settings(self) -> dict[str, Any]:
        net_tts = self._net()
        protocol = str(self._cfg("speech_local_protocol", "openai") or "").strip().lower()
        if protocol not in net_tts.LOCAL_PROTOCOLS:
            protocol = "openai"
        audio_format = str(self._cfg("speech_local_format", "mp3") or "").strip().lower()
        if audio_format not in {"mp3", "wav"}:
            audio_format = "mp3"
        if protocol == "gpt_sovits":
            # api_v2 只产出 wav；缓存后缀必须跟真实产物一致。
            audio_format = "wav"
        route = str(self._cfg("speech_local_path", "") or "").strip()[:120]
        if route and not route.startswith("/"):
            route = "/" + route
        try:
            timeout = float(self._cfg("speech_local_timeout", 30.0) or 30.0)
        except (TypeError, ValueError):
            timeout = 30.0
        return {
            "endpoint": str(self._cfg("speech_local_endpoint", "") or "").strip().rstrip("/"),
            "protocol": protocol,
            "path": route,
            "model": str(self._cfg("speech_local_model", "") or "").strip()[:64],
            "voice": str(self._cfg("speech_local_voice", "") or "").strip()[:64],
            "format": audio_format,
            "timeout": max(5.0, min(120.0, timeout)),
            "ref_audio": str(self._cfg("speech_local_ref_audio", "") or "").strip()[:512],
            "prompt_text": str(self._cfg("speech_local_prompt_text", "") or "").strip()[:500],
            "prompt_lang": _short_lang(self._cfg("speech_local_prompt_lang", "zh"), "zh"),
            "text_lang": _short_lang(self._cfg("speech_local_text_lang", "zh"), "zh"),
        }

    def _config_gate(self, provider: str) -> tuple[bool, str]:
        if provider == "local":
            local = self._local_settings()
            if not local["endpoint"]:
                return False, "config"
            if local["protocol"] == "gpt_sovits" and not local["ref_audio"]:
                return False, "config"
        return True, ""

    def _rate_value(self, value: Any) -> float:
        number = self._cfg("speech_rate", 1.0) if value is None else value
        try:
            number = float(number)
        except (TypeError, ValueError):
            number = 1.0
        return max(0.5, min(2.0, number))

    def _volume_value(self, value: Any) -> float:
        number = self._cfg("speech_volume", 1.0) if value is None else value
        try:
            number = float(number)
        except (TypeError, ValueError):
            number = 1.0
        return max(0.0, min(1.0, number))

    def _suffix_for(self, provider: str) -> str:
        if provider == "local":
            return str(self._local_settings()["format"])
        spec = self._net().PROVIDER_SPECS.get(provider)
        return spec.suffix if spec is not None else "mp3"

    def _call(self, provider: str, request: SpeechRequest, out_path: Path) -> None:
        synthesizer = self._synthesizer
        if synthesizer is not None:
            synthesizer(provider, request, out_path)
            return
        self._default_synthesizer(provider, request, out_path)

    def _default_synthesizer(
        self, provider: str, request: SpeechRequest, out_path: Path
    ) -> None:
        if provider == "sapi":
            from ..platform.sapi import sapi_synthesize

            sapi_synthesize(
                request.text,
                voice=request.voice,
                rate=request.rate,
                volume=request.volume,
                out_path=out_path,
            )
            return
        from ..net import tts as net_tts

        net_tts.synthesize(
            provider,
            request,
            out_path,
            api_key=self._secret(provider, "api_key"),
            local=self._local_settings() if provider == "local" else None,
        )

    def _trim(self) -> None:
        limit = self.cache_limit()
        self._cache.limit = limit
        if self._cache.count() > limit:
            self._cache.trim(limit)

    @staticmethod
    def _reason(exc: BaseException) -> str:
        from ..net.errors import NetworkError

        if isinstance(exc, SpeechError):
            return exc.reason
        if isinstance(exc, NetworkError):
            return exc.reason if exc.reason in SPEECH_REASONS else "network"
        if isinstance(exc, (TimeoutError,)):
            return "timeout"
        if isinstance(exc, (FileNotFoundError, PermissionError, ImportError)):
            return "unavailable"
        if isinstance(exc, (ValueError, TypeError)):
            return "protocol"
        if isinstance(exc, OSError):
            return "unavailable"
        return "unavailable"
