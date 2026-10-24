# -*- coding: utf-8 -*-
"""动作专属音效（issue #344）的**壳接线**：把 ActionSoundPlayer 挂到 overlay 壳。

**为什么单独一个模块**：``pet/overlay_shell.py`` 有硬行数预算（4.5.0 C 线，
``tests/test_architecture.py::test_c_line_structural_line_budgets``），动作音效的
"素材从哪来 / 占用判据读谁"这类**适配代码**属新增职责，应收在这里，而不是让骨架
文件长胖。壳侧只留两行接线：建播放器（:func:`install`）与起播转发
（:func:`clip_started`）。

职责边界：

- 纯判定与素材解析在 :mod:`pet.action_sound`（Qt-free、chat-free）；
- 本模块只做「壳的哪个对象回答哪个问题」的映射，且**每个判据都读既有对象**——
  语音通道、`_music_sing_active`、`SpriteSoundPlayer.last_play_at`、`quiet_mode`，
  一个都不新造。语音通道由宿主注入（``shell.on_audio_channel``，见
  :func:`speech_channel_busy`），因为壳只持有 ``QApplication``，拿不到 ``AppShell``
  的服务。
"""
from __future__ import annotations

import logging
import time

from . import catalog
from .action_sound import ActionSoundPlayer, load_sound_index

log = logging.getLogger("pet.action_sound_wiring")

#: 点击音保护窗（秒）：交互反馈刚响过时，动作音效让路（不许叠掉用户那一下）
CLICK_GUARD_S = 0.30


def _character(shell, sprite) -> str:
    """这只宠物当前的角色 id（读不到就按主角色）。"""
    try:
        cfg = shell._config if sprite is None else shell._sprite_config(sprite)
        return str(cfg.get("character") or catalog.DEFAULT_CHARACTER)
    except Exception:                       # noqa: BLE001 - 配置面异常按主角色
        return catalog.DEFAULT_CHARACTER


def index_for(shell, sprite=None):
    """某只宠物当前可用的动作音效索引（安装清单 > 包内同名/manifest > 自定义）。"""
    return load_sound_index(catalog.resolve_character_video_dir(_character(shell, sprite)),
                            getattr(shell._config, "dir", None))


def key_for(shell, sprite=None):
    """索引缓存键：角色 + 素材目录 + 自定义目录（换角色/换包自动重扫）。"""
    asset_dir = catalog.resolve_character_video_dir(_character(shell, sprite))
    return (_character(shell, sprite), str(asset_dir),
            str(getattr(shell._config, "dir", "")))


def speech_channel_busy(shell) -> bool:
    """语音报时/台词/回复朗读是否正在发声（语音优先，动作音效让路）。

    **通道由宿主注入**：``AppShell.start`` 把 ``VoiceAssembly.audio_channel`` 挂到
    壳的 ``on_audio_channel`` 上。overlay 壳自己只持有 ``QApplication``（``shell.app``
    **不是** ``AppShell``），早先按 ``shell.app.voice_chime_service`` 读的写法永远
    读不到对象，于是语音在念时动作音效照样放行——判据必须走这条注入的桥。

    **不许为了判忙去懒创建通道**（那会让没开语音的用户凭空多一个合成后端）：
    注入的读取只回答"已有的通道是哪个"；拿不到就当没占用。
    """
    provider = getattr(shell, "on_audio_channel", None)
    if not callable(provider):
        return False
    try:
        channel = provider()
    except Exception:                       # noqa: BLE001 - 读不到 = 不占用
        return False
    if channel is None:
        return False
    try:
        return not bool(channel.channel_idle)
    except Exception:                       # noqa: BLE001 - 读不到 = 不占用
        return False


def music_busy(shell) -> bool:
    """歌词/唱歌联动活跃（歌本身在放，桌宠不叠音）。"""
    return bool(getattr(shell, "_music_sing_active", False))


def click_sound_recent(shell) -> bool:
    """点击音刚响（交互反馈保护窗内）。"""
    played_at = getattr(getattr(shell, "_sound", None), "last_play_at", None)
    if played_at is None:
        return False
    return (time.monotonic() - float(played_at)) < CLICK_GUARD_S


def quiet_active(shell) -> bool:
    """免打扰（含全屏等效）：与点击音共用同一份 ``quiet_mode`` 判据。"""
    from . import quiet_mode

    default = quiet_mode.DEFAULT_QUIET_ALSO_ON_FULLSCREEN
    try:
        also = bool(shell._config.get("quiet_also_on_fullscreen", default))
    except Exception:                       # noqa: BLE001 - 配置异常按默认
        also = default
    return quiet_mode.shared_quiet_state().suppression_active(also_on_fullscreen=also)


def install(shell) -> ActionSoundPlayer:
    """建播放器并把四个占用判据接到壳的既有对象上（不新造任何状态源）。"""
    player = ActionSoundPlayer(
        config=shell._config,
        index_for=lambda sprite=None: index_for(shell, sprite),
        key_for=lambda sprite=None: key_for(shell, sprite))
    player.speech_busy = lambda: speech_channel_busy(shell)
    player.music_busy = lambda: music_busy(shell)
    player.click_busy = lambda: click_sound_recent(shell)
    player.quiet = lambda: quiet_active(shell)
    # 启动期预热：开关打开时才扫一遍素材，避免第一次动画起播时做目录扫描 +
    # 摘要校验（默认关的机器一次 stat 都不付）。
    player.warm(None)
    log.debug("动作音效已接线（默认关闭，素材随角色包/自定义目录）")
    return player


def clip_started(shell, sprite, name: str) -> None:
    """动画真的起播 → 问一句"这段该不该出声"（优先级全在 ``action_sound.decide``）。"""
    player = getattr(shell, "_action_sound", None)
    if player is None:
        return
    player.on_clip_started(sprite, name)
