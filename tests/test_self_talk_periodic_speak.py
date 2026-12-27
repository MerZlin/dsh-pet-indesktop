# -*- coding: utf-8 -*-
"""周期自言自语气泡朗读（issue #347）的聚焦回归。

背景：#176 交付时预缓存与点击朗读都已打通，**周期气泡那条链路只显示不朗读**
（用户实测一整段会话 11 条播放记录全是「点击自言自语」，周期气泡 0 条）。
本文件钉住「周期链路也把同一句送进音频通道」，以及四个让路判断。

**与点击朗读不叠音的三条结构依据**（不是靠时序运气）：

1. 朗读接线只挂在**周期定时器到点**这一个入口（``_on_self_talk_timeout`` /
   ``_SpriteSelfTalkHost._on_timeout``），点击链路（``show_click_self_talk``）
   走的不是这个函数，所以一次点击只由点击链路念一次；
2. 一拍只念一次：显示的文本由这一拍自己记的 ``_last_self_talk_text`` 给出，
   且进这一拍前先清空（否则「这一拍被挡、上一拍的句子」会被当成新显示念第二遍）；
3. 通道忙（含点击朗读正在播）直接放弃、**不排队**：周期气泡错过一句，好过
   排队堆三句；通道是进程级唯一的一条，所以物理上不可能叠音。

纪律：同步直调（信号 emit / handler 直调，不 sleep 赌时序）；假屏 + 真实
``PetSprite`` 复用既有测试件；全部 offscreen。
"""
from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

import tests.test_overlay_self_talk as base
from pet import quiet_mode
from pet.overlay_shell import _SpriteSelfTalkHost
from pet.voice import self_talk as self_talk_voice

app = QApplication.instance() or QApplication([])

SPOKEN = "自言自语台词"  # base._talk_values 钉死的那句


class _Channel:
    """音频通道替身：只暴露「是否空闲」这一个判据（``channel_idle``）。

    形状与 ``VoiceChimeService.channel_idle`` 一致——本文件只验证让路判断，
    真实合成/播放链路由 ``tests/test_voice_chime_service.py`` 覆盖。
    """

    def __init__(self, idle: bool) -> None:
        self._idle = bool(idle)

    @property
    def channel_idle(self) -> bool:
        return self._idle


def _make(tmp_path, *, periodic=True, **over):
    """周期朗读用例的壳 + 计数替身（朗读落点 = ``on_self_talk_speak``）。"""
    values = base._talk_values(**over)
    if periodic:
        values["self_talk_periodic_speak"] = True
    shell, config = base._make_shell(tmp_path, values)
    spoken: list[str] = []
    shell.on_self_talk_speak = spoken.append
    return shell, config, spoken


def _tick(shell) -> None:
    """真实信号 → 周期定时器到点这一拍（同步，无 sleep）。"""
    shell._self_talk_timer.timeout.emit()


# --------------------------------------------------------- 1. 周期链路把同一句念出来
def test_periodic_tick_speaks_the_displayed_text(tmp_path):
    """开关开 → 周期气泡出文本，并把这**同一句**交给音频通道一次。"""
    shell, _config, spoken = _make(tmp_path)
    try:
        shell.overlay.show()
        _tick(shell)

        assert shell._speech_bubble._raw_text == SPOKEN   # 看到的
        assert spoken == [SPOKEN]                        # 听到的 == 看到的，且只一次
    finally:
        base._cleanup(shell)


def test_periodic_tick_silent_when_switch_is_absent(tmp_path):
    """默认（配置里没有这个键）= 关：气泡照出，一声不响。"""
    shell, config, spoken = _make(tmp_path, periodic=False)
    try:
        shell.overlay.show()
        _tick(shell)

        assert config.get("self_talk_periodic_speak", False) is False
        assert spoken == []
        assert shell._speech_bubble._raw_text == SPOKEN   # 只有声音没了，气泡语义不变
    finally:
        base._cleanup(shell)


def test_periodic_tick_silent_when_switch_is_false(tmp_path):
    """显式 False 与缺键同口径（不能被"配置里存在"误当成开）。"""
    shell, _config, spoken = _make(tmp_path, periodic=False,
                                  self_talk_periodic_speak=False)
    try:
        shell.overlay.show()
        _tick(shell)
        assert spoken == []
    finally:
        base._cleanup(shell)


# --------------------------------------------------------- 2. 通道忙 / 点击朗读在播 → 让路
def test_periodic_tick_yields_when_channel_is_busy(tmp_path):
    """通道忙（报时 / 节日 / 回复朗读在念）→ 放弃本次，且不排队补播。"""
    shell, _config, spoken = _make(tmp_path)
    busy = {"on": True}
    shell.on_audio_channel = lambda: _Channel(not busy["on"])
    try:
        shell.overlay.show()
        _tick(shell)
        _tick(shell)

        assert spoken == []          # 忙的两拍都没念
        busy["on"] = False
        _tick(shell)
        # 空出来的第一拍念**这一拍**的句子，只有一次：前两拍没有被排队补播
        assert spoken == [SPOKEN]
    finally:
        base._cleanup(shell)


def test_periodic_tick_yields_while_click_speech_is_playing(tmp_path):
    """点击朗读正在播 = 同一条通道忙 → 周期这一拍让路（互斥，不叠音）。"""
    shell, _config, spoken = _make(
        tmp_path, click_show_self_talk=True, self_talk_speak_enabled=True)
    playing = {"on": True}
    shell.on_audio_channel = lambda: _Channel(not playing["on"])
    try:
        shell.overlay.show()
        _tick(shell)

        assert spoken == []          # 点击朗读霸占通道期间，周期一声不响
        assert shell._speech_bubble._raw_text == SPOKEN
        playing["on"] = False
        _tick(shell)
        assert spoken == [SPOKEN]
    finally:
        base._cleanup(shell)


def test_click_speech_is_not_duplicated_by_the_periodic_wiring(tmp_path):
    """点击链路仍只念一次：周期接线没有在点击路径上多念一遍。"""
    shell, _config, spoken = _make(
        tmp_path, click_show_self_talk=True, self_talk_speak_enabled=True)
    try:
        shell.overlay.show()
        base._click_sprite(shell)

        assert shell._speech_bubble._raw_text == SPOKEN
        assert spoken == [SPOKEN]                 # 恰好一次（周期接线一个字都没多念）
        assert shell._self_talk_timer.interval() == 6000   # 点击后照旧 after_display 重排
    finally:
        base._cleanup(shell)


# --------------------------------------------------------- 3. 免打扰 / 静音 → 让路
def test_periodic_tick_yields_in_quiet_mode(tmp_path):
    """免打扰（含全屏等效）期间只丢声音：主动打扰型播报与报时/节日同口径。"""
    shell, _config, spoken = _make(tmp_path)
    quiet_mode.reset_shared_quiet_state()
    try:
        shell.overlay.show()
        quiet_mode.shared_quiet_state().start()
        assert quiet_mode.shared_quiet_state().manual_active() is True

        _tick(shell)

        assert spoken == []
        assert shell._speech_bubble._raw_text == SPOKEN   # 气泡照出，只是不出声
    finally:
        quiet_mode.reset_shared_quiet_state()
        base._cleanup(shell)


def test_periodic_tick_speaks_again_after_quiet_ends(tmp_path):
    """免打扰结束后的下一拍照常朗读（不是永久关闭）。"""
    shell, _config, spoken = _make(tmp_path)
    quiet_mode.reset_shared_quiet_state()
    try:
        shell.overlay.show()
        quiet_mode.shared_quiet_state().start()
        _tick(shell)
        assert spoken == []

        quiet_mode.shared_quiet_state().end_now()
        _tick(shell)
        assert spoken == [SPOKEN]
    finally:
        quiet_mode.reset_shared_quiet_state()
        base._cleanup(shell)


def test_periodic_tick_yields_when_voice_volume_is_zero(tmp_path):
    """语音音量 0（仓库既有口径「0 = 静音」）→ 不念：念了也听不见，还白占通道。"""
    shell, _config, spoken = _make(tmp_path, voice_chime_volume=0)
    try:
        shell.overlay.show()
        _tick(shell)
        assert spoken == []
        assert shell._speech_bubble._raw_text == SPOKEN
    finally:
        base._cleanup(shell)


# --------------------------------------------------------- 4. 不重复念（不念上一拍的句子）
def test_blocked_tick_does_not_repeat_the_previous_sentence(tmp_path):
    """这一拍没显示（审批气泡占用）→ 不许把上一拍那句再念一遍。"""
    shell, _config, spoken = _make(tmp_path)
    try:
        shell.overlay.show()
        _tick(shell)
        assert spoken == [SPOKEN]

        # 审批气泡占用：window_alerts 的 host 形守卫在这一拍直接返回，不显示新句子
        shell._sticky_bubble_active = True
        _tick(shell)
        assert spoken == [SPOKEN]        # 仍是 1 次：上一句没有被重复念
    finally:
        shell._sticky_bubble_active = False
        base._cleanup(shell)


# --------------------------------------------------------- 5. 子宠各自的周期链路
def test_sprite_self_talk_host_speaks_on_its_own_tick(tmp_path):
    """子宠宿主（``_SpriteSelfTalkHost``）的周期链路同样朗读，落点仍是那条通道。"""
    shell, _config, spoken = _make(tmp_path)
    host = _SpriteSelfTalkHost(shell, shell.sprite)
    try:
        shell.overlay.show()
        host._on_timeout()
        assert spoken == [SPOKEN]
    finally:
        host.close()
        base._cleanup(shell)


# --------------------------------------------------------- 6. 边界：空文本 / 桥拒收
def test_empty_text_is_not_sent_to_the_channel(tmp_path):
    """空文本（图片气泡 / 配图未命中且没有文本池）不进通道，也不抛。"""
    shell, _config, spoken = _make(tmp_path)
    try:
        assert self_talk_voice.speak_periodic_self_talk(shell, "") is False
        assert self_talk_voice.speak_periodic_self_talk(shell, "   ") is False
        assert self_talk_voice.speak_periodic_self_talk(shell, None) is False
        assert spoken == []
    finally:
        base._cleanup(shell)


def test_bridge_refusal_keeps_the_bubble(tmp_path):
    """桥明确拒收（语音模块未激活等）→ 只降级为「有气泡没声音」，气泡照出。"""
    shell, _config, _spoken = _make(tmp_path)
    shell.on_self_talk_speak = lambda _text: False   # AppShell.speak_self_talk 的拒收口径
    try:
        shell.overlay.show()
        _tick(shell)
        assert shell._speech_bubble._raw_text == SPOKEN
        assert self_talk_voice.speak_periodic_self_talk(shell, SPOKEN) is False
    finally:
        base._cleanup(shell)
