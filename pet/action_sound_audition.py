# -*- coding: utf-8 -*-
"""动作音效的**逐段试听**（issue #344b）：一行一段，播放/停止。

**为什么单独一个模块、而不是给 ``ActionSoundPlayer`` 加一个方法**：试听与"动画
起播时该不该出声"是两件事——前者是用户主动按下的诊断动作（开关关着也要能听），
后者是被动触发、带节流与冷却记账。把试听塞进播放器，就必须在播放器里再开一条
"不算账"的分支，而那条分支一旦写错，代价是用户听到"试听完桌宠就不响了"
（``CLIP_COOLDOWN_S`` 8 秒被试听那一口吃掉）。所以这里的构造面**没有 config、
没有 player**：它够不着持久状态，也够不着那本账——这是结构，不是自觉。

**播放出口只有一条**：``pet/click_sound.play_sound``（Windows 下 winmm 直放）。
本模块不建第二套播放器、不碰 QtMultimedia、不新增缓存目录；"停止"同理，走
``click_sound.stop_all``（同一条链自己的设备与音效对象）。

**试听不看开关**：``action_sound_enabled`` 默认关，用户正是要在打开之前先听一段，
所以这里不过 ``decide`` 的任何一道门（开关/免打扰/语音/歌词/点击保护窗）。这是
刻意的，不是漏判：试听是"我现在就要听这一声"，不是"环境音该不该响"。
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

log = logging.getLogger("pet.action_sound_audition")

#: 试听默认音量（与 ``action_sound_volume`` 的出厂值同档；实际由调用方注入配置值）
DEFAULT_VOLUME = 0.70


def _clamp(value) -> float:
    try:
        volume = float(value)
    except (TypeError, ValueError, OverflowError):
        return DEFAULT_VOLUME
    if volume != volume:                    # NaN
        return DEFAULT_VOLUME
    return max(0.0, min(1.0, volume))


def _default_play(path: Path, volume: float) -> bool:
    """默认出口：既有唯一音效通道（与动作音效/点击音效同一条，不新造播放器）。"""
    from . import click_sound

    return click_sound.play_sound(path, volume)


def _default_stop() -> bool:
    """默认停止：同一条链自己的 ``stop_all``（设备与音效对象都在那里面）。"""
    from . import click_sound

    return click_sound.stop_all()


@dataclass(frozen=True)
class AuditionOutcome:
    """一次试听的结论（``reason`` 是唯一判据，界面与日志都用它）。"""

    played: bool
    reason: str
    clip: str = ""
    volume: float = 0.0


class ActionSoundAudition:
    """逐段试听器：把一段的 wav 交给唯一播放出口，不含任何持久状态。

    ``volume`` 可以是数字，也可以是"读当前配置"的可调用对象——后者让界面在用户
    拖动音量条之后立刻按新音量试听，而不必让本模块认识 Config。
    """

    def __init__(
        self,
        *,
        play: Callable[[Path, float], bool] | None = None,
        stop: Callable[[], bool] | None = None,
        volume: float | Callable[[], float] = DEFAULT_VOLUME,
    ) -> None:
        self._play = play or _default_play
        self._stop = stop or _default_stop
        self._volume = volume
        #: 上一次试听的段名（界面用来把那一行切到「停止」，不落盘）
        self.current: str | None = None
        self.last: AuditionOutcome | None = None

    def volume(self) -> float:
        source = self._volume
        if callable(source):
            try:
                return _clamp(source())
            except Exception:               # noqa: BLE001 - 配置面异常按出厂音量
                log.debug("试听音量读取失败（按出厂值）", exc_info=True)
                return DEFAULT_VOLUME
        return _clamp(source)

    def play(self, clip, path) -> AuditionOutcome:
        """试听一段：文件不在就不惊动播放出口；出口拒了如实返回，不谎报已播。"""
        name = str(clip or "").strip()
        target = Path(path) if path is not None else None
        if target is None or not target.is_file():
            outcome = AuditionOutcome(False, "no-material", name, self.volume())
            self.last = outcome
            return outcome
        volume = self.volume()
        try:
            ok = bool(self._play(target, volume))
        except Exception:                   # noqa: BLE001 - 无音频设备：静默降级
            log.debug("试听播放失败（静默降级）: %s", target, exc_info=True)
            ok = False
        outcome = AuditionOutcome(ok, "play" if ok else "exit-refused", name, volume)
        self.last = outcome
        self.current = name if ok else None
        return outcome

    def stop(self) -> bool:
        """停止正在试听的声音（同一条链的 ``stop_all``；没有在试听也允许按）。"""
        self.current = None
        try:
            return bool(self._stop())
        except Exception:                   # noqa: BLE001 - 停止失败不该掀掉设置页
            log.debug("试听停止失败（静默降级）", exc_info=True)
            return False
