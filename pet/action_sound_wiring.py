# -*- coding: utf-8 -*-
"""动作专属音效（issue #344）的**宿主接线**：把 ActionSoundPlayer 挂到渲染宿主。

两个拓扑共用本模块，宿主不同、起播点不同、判据同一个：

- overlay（默认）：宿主是 ``OverlayShell``，起播点是 sprite 的 ``bind_clip``
  （经 ``BehaviorController.on_clip_started`` 转发）；
- legacy 单窗（含直播捕获模式，4.5.0 收口 D 表 #344a）：宿主是 ``PetWindow``，
  起播点是 ``_switch`` 里 ``movie.start()`` 确认接受之后的那一支。
  入口在 ``pet/services/window_wiring.py``（每窗创建/切角色共用那处接线）。

**为什么单独一个模块**：``pet/overlay_shell.py`` 有硬行数预算（4.5.0 C 线，
``tests/test_architecture.py::test_c_line_structural_line_budgets``），动作音效的
"素材从哪来 / 占用判据读谁"这类**适配代码**属新增职责，应收在这里，而不是让骨架
文件长胖。宿主侧只留两行接线：建播放器（:func:`install`）与起播转发
（:func:`clip_started`）。

职责边界：

- 纯判定与素材解析在 :mod:`pet.action_sound`（Qt-free、chat-free）；
- 本模块只做「宿主的哪个对象回答哪个问题」的映射，且**每个判据都读既有对象**——
  语音通道、`_music_sing_active`、反馈音时刻、`quiet_mode`，一个都不新造。语音
  通道由宿主注入（``host.on_audio_channel``，见 :func:`speech_channel_busy`），
  因为 overlay 壳只持有 ``QApplication``，拿不到 ``AppShell`` 的服务。
"""
from __future__ import annotations

import logging
import time

from . import catalog
from .action_sound import ActionSoundPlayer, load_sound_index

log = logging.getLogger("pet.action_sound_wiring")

#: 点击音保护窗（秒）：交互反馈刚响过时，动作音效让路（不许叠掉用户那一下）
CLICK_GUARD_S = 0.30


def _main_config(shell):
    """宿主的**主配置**（全局键与每宠键的那一份配置文件入口），两个拓扑同一个口径。

    壳（overlay）持 ``_config`` —— 主配置本体；legacy 的 ``PetWindow`` 只有 ``cfg``
    —— 那是 ``PetInstance.config``（``SlotRoutedConfig``），全局键经它路由到主配置，
    每宠键才落 slot 档案。早先本模块一律读 ``shell._config``，legacy 上就是
    ``AttributeError``：有的判据被裸 ``except`` 吃掉后**静默走默认值**（免打扰那条，
    见 :func:`quiet_active`），有的直接掀掉调用方（``install``）。

    顺序固定为 ``_config`` 优先：壳上两者都在且指向同一份主配置，先读哪个结果一样，
    这样 overlay 的取值逐位不变。
    """
    config = getattr(shell, "_config", None)
    if config is not None:
        return config
    return getattr(shell, "cfg", None)


def _character(shell, sprite) -> str:
    """这只宠物当前的角色 id（读不到就按主角色）。"""
    try:
        cfg = _main_config(shell) if sprite is None else shell._sprite_config(sprite)
        return str(cfg.get("character") or catalog.DEFAULT_CHARACTER)
    except Exception:                       # noqa: BLE001 - 配置面异常按主角色
        return catalog.DEFAULT_CHARACTER


def index_for(shell, sprite=None):
    """某只宠物当前可用的动作音效索引（安装清单 > 包内同名/manifest > 自定义）。"""
    return load_sound_index(catalog.resolve_character_video_dir(_character(shell, sprite)),
                            getattr(_main_config(shell), "dir", None))


def key_for(shell, sprite=None):
    """索引缓存键：角色 + 素材目录 + 自定义目录（换角色/换包自动重扫）。"""
    asset_dir = catalog.resolve_character_video_dir(_character(shell, sprite))
    return (_character(shell, sprite), str(asset_dir),
            str(getattr(_main_config(shell), "dir", "")))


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
    """点击音刚响（交互反馈保护窗内）。

    两个拓扑各读自己那条**既有的**"反馈音什么时候响过"的记录，不新造第二个
    计时器：overlay 读 ``SpriteSoundPlayer.last_play_at``（点击与碰撞共用一个
    播放器）；legacy ``PetWindow`` 没有播放器对象（点击音直接走
    ``click_sound.play_sound``），它自己在提交反馈音时盖
    ``last_feedback_sound_at``——两处都是"提交即记"，口径一致。
    """
    played_at = getattr(getattr(shell, "_sound", None), "last_play_at", None)
    if played_at is None:
        played_at = getattr(shell, "last_feedback_sound_at", None)
    if played_at is None:
        return False
    return (time.monotonic() - float(played_at)) < CLICK_GUARD_S


def quiet_active(shell) -> bool:
    """免打扰（含全屏等效）：与点击音、提醒气泡共用同一份判据和同一份配置面。

    ``quiet_also_on_fullscreen`` 是**全局**键（不在 ``pet_profiles.PER_PET_KEYS``），
    所以两个拓扑读到的都是主配置那一份：壳的 ``_config`` 就是主配置本体，legacy 的
    ``cfg``（``SlotRoutedConfig``）把非每宠键路由到同一份主配置——:func:`_main_config`
    只是把这条入口写成一个地方。

    取键与缺省值不再各写一份：直接走 ``window_alerts.quiet_suppressed``（全应用唯一的
    "配置键 → 判据参数"转发，与 ``window_alerts.quiet_blocked`` 同一条）。

    **不读 ``Config.persisted_get``**：那是"先落盘、后生效"的授权键（执行/写授权）
    专用的已提交快照，免打扰是运行期偏好，全仓读点（灵动岛、共享子系统、提醒门禁、
    执行器）一律走 ``get``。
    """
    from . import window_alerts

    return window_alerts.quiet_suppressed(_main_config(shell))


def install(shell) -> ActionSoundPlayer:
    """建播放器并把四个占用判据接到**宿主**的既有对象上（不新造任何状态源）。

    ``shell`` 是渲染宿主：overlay 是 ``OverlayShell``（带 ``_config``），legacy 是
    ``PetWindow``（只有 ``cfg``，见 :func:`_main_config`）。``sprite=None`` 表示
    "这个宿主只有一只宠物"——legacy 恒是这种形态，索引键因此是角色 + 素材目录。
    """
    player = ActionSoundPlayer(
        config=_main_config(shell),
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
    """动画真的起播 → 问一句"这段该不该出声"（优先级全在 ``action_sound.decide``）。

    overlay 传 sprite（每宠各有索引键）；legacy 传 ``None``（一窗一宠）。未接线时
    播放器不存在 ⇒ 直接返回（零调用，不是"接了无效"）。
    """
    player = getattr(shell, "_action_sound", None)
    if player is None:
        return
    player.on_clip_started(sprite, name)
