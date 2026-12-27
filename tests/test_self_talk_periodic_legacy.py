# -*- coding: utf-8 -*-
"""**legacy 拓扑**的周期自言自语朗读（issue #347 / #394）聚焦回归。

overlay 拓扑早已把周期气泡送进音频通道（``OverlayShell._on_self_talk_timeout`` /
``_SpriteSelfTalkHost._on_timeout`` → ``self_talk.on_periodic_self_talk``，回归在
``tests/test_self_talk_periodic_speak.py``）；legacy 拓扑的周期链路
（``PetWindow._on_self_talk_timeout`` → ``window_alerts.on_self_talk_timeout``）却
只显示不朗读——#347 用户实测一段会话 11 条播放记录全是「点击自言自语」，周期气泡
0 条；#394 用户 v4.4.0 上同样缺这一口。本文件钉住 legacy 这一侧。

契约（与 overlay 同一份语义，不新增开关、不改设置页）：

- 开关 ``self_talk_periodic_speak``（默认关、每宠键）开着才念，念的必须是**这一拍
  实际显示的那一句**；
- 关着 / 缺键 / 语音音量 0 / 免打扰 / 通道忙 → 只出气泡不朗读，且**不排队**补播；
- 点击链路（``show_click_self_talk``）一个字都不改：仍由 ``self_talk_speak_enabled``
  决定，打开周期朗读不会让点击多念一遍，也不会让点击跟着周期开关出声；
- 通道缺失（headless / 无语音模块）只降级为「有气泡没声音」，绝不打断气泡定时链。

纪律：同步直调（不发真定时器、不 sleep 赌时序）；真实 ``PetWindow`` 只用于端到端
那一组，其余用 host 形替身（显示侧照样走真实 ``window_alerts``）。全部 offscreen。
"""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QRect
from PySide6.QtWidgets import QApplication

from pet import quiet_mode, window_alerts

app = QApplication.instance() or QApplication([])

TEXT = "再陪你一会儿。"   # 台词池只放一句：抽样确定，断言才能对上「看到的就是听到的」


class _Cfg(dict):
    def click_talk_texts_for(self, character_id, click_name):
        return list(self.get("click_texts") or [])


class _Bubble:
    """气泡替身：只记「显示了什么」。"""

    def __init__(self) -> None:
        self.texts: list[str] = []
        self.images: list[str] = []
        self.interactive = None

    def set_interactive(self, flag) -> None:
        self.interactive = flag

    def show_text(self, text, anchor, duration_ms, pet_scale=None):
        self.texts.append(str(text))
        return True

    def show_image(self, path, anchor, duration_ms, pet_scale=None, image_scale=None):
        self.images.append(str(path))
        return True


class _LegacyHost:
    """``PetWindow`` 的 host 形替身（薄委托同构）。

    ``_show_random_self_talk`` 逐字对应 ``window.py::PetWindow._show_random_self_talk`` 的兼容委托——显示侧跑的是
    真实 ``window_alerts.show_random_self_talk``，正是 legacy 拓扑的落地方式；overlay
    的两只宿主各自覆写这个方法、不走这里。``_show_self_talk_text`` 只记账。
    """

    def __init__(self, *, periodic=None, texts=(TEXT,), images=(), speak=True,
                 image_chance=0, volume=None):
        values = {
            "character": "shenshen",
            "self_talk_image_chance": image_chance,
            "click_texts": [],
        }
        if periodic is not None:
            values["self_talk_periodic_speak"] = periodic
        if speak:
            values["self_talk_speak_enabled"] = True
        if volume is not None:
            values["voice_chime_volume"] = volume
        self.cfg = _Cfg(values)
        self._self_talk_enabled = True
        self._self_talk_texts = list(texts)
        self._self_talk_images = list(images)
        self._self_talk_duration_seconds = 6
        self._self_talk_image_scale = 1.0
        self._self_talk_min_interval = 6.0
        self._self_talk_max_interval = 6.0
        self._last_self_talk_text = None
        self._sticky_bubble_active = False
        self._alert_current = None
        self._bubble_busy_until = 0.0
        self._bubble_suppressed = False
        self.scale = 1.0
        self._speech_bubble = _Bubble()
        self.shown: list[str] = []
        self.spoken: list[str] = []
        self.scheduled: list[bool] = []
        self.on_self_talk_speak = self.spoken.append

    # ---- PetWindow 的薄委托（``window.py::PetWindow._show_random_self_talk`` 同构）----
    def _show_random_self_talk(self):
        return window_alerts.show_random_self_talk(self)

    def _show_self_talk_text(self, text):
        self.shown.append(str(text))
        return True

    def _schedule_self_talk(self, *, after_display=False):
        self.scheduled.append(bool(after_display))

    def visible_content_rect(self):
        return QRect(0, 0, 120, 120)

    def isVisible(self):  # noqa: N802 (Qt/PetWindow 命名)
        return True


class _Channel:
    """音频通道替身：``channel_idle`` 与 ``VoiceChimeService`` 同名同义。"""

    def __init__(self, idle: bool) -> None:
        self._idle = bool(idle)

    @property
    def channel_idle(self) -> bool:
        return self._idle


def _tick(host) -> None:
    """周期定时器到点这一拍（``window.py::PetWindow._on_self_talk_timeout`` 连的就是 ``_on_self_talk_timeout``）。"""
    window_alerts.on_self_talk_timeout(host)


# ------------------------------------------------ 1. 真实 PetWindow：legacy 端到端
def _real_window(tmp_path, **extra):
    from pet.config import Config
    from pet.library import MovieLibrary
    from pet.window import PetWindow

    cfg = Config(base=tmp_path)
    cfg.set("self_talk_enabled", True)
    cfg.set("self_talk_texts", [TEXT])
    cfg.set("self_talk_image_dir", "")
    for key, value in extra.items():
        cfg.set(key, value)
    win = PetWindow(MovieLibrary(character_id="shenshen"), cfg)
    win.show()
    app.processEvents()
    return win


def test_real_petwindow_periodic_tick_speaks_the_displayed_text(tmp_path):
    """开关开 → 真实 PetWindow 的周期这一拍把**同一句**交给音频通道一次。

    这是 issue #347 / #394 的正题：同一条 ``on_self_talk_speak``（生产里由
    ``services/window_wiring.py::wire_window`` 接到 ``AppShell.speak_self_talk``）。
    """
    win = _real_window(tmp_path, self_talk_periodic_speak=True)
    spoken: list[str] = []
    win.on_self_talk_speak = spoken.append
    try:
        win._on_self_talk_timeout()
        assert win._speech_bubble._raw_text == TEXT   # 看到的
        assert spoken == [TEXT]                       # 听到的 == 看到的，且只一次
    finally:
        win.close()


def test_real_petwindow_periodic_tick_is_silent_by_default(tmp_path):
    """默认（配置里没有这个键）= 关：气泡照出，一声不响。"""
    win = _real_window(tmp_path)
    spoken: list[str] = []
    win.on_self_talk_speak = spoken.append
    try:
        win._on_self_talk_timeout()
        assert win.cfg.get("self_talk_periodic_speak", False) is False
        assert win._speech_bubble._raw_text == TEXT   # 只有声音没了，气泡语义不变
        assert spoken == []
    finally:
        win.close()


# ------------------------------------------------ 2. 开关口径
def test_tick_silent_when_switch_is_false():
    """显式 False 与缺键同口径（不能被「配置里存在」误当成开）。"""
    host = _LegacyHost(periodic=False)
    _tick(host)
    assert host.shown == [TEXT]
    assert host.spoken == []


def test_tick_speaks_when_switch_is_true():
    host = _LegacyHost(periodic=True)
    _tick(host)
    assert host.shown == [TEXT]
    assert host.spoken == [TEXT]


# ------------------------------------------------ 3. 让路：通道忙 / 免打扰 / 静音
def test_tick_yields_when_channel_is_busy_and_does_not_queue():
    """通道忙 → 放弃本次，且**不排队**：空闲后的第一拍只念**这一拍**的句子。"""
    host = _LegacyHost(periodic=True)
    busy = {"on": True}
    host.on_audio_channel = lambda: _Channel(not busy["on"])

    _tick(host)
    _tick(host)
    assert host.spoken == []          # 忙的两拍都没念

    busy["on"] = False
    _tick(host)
    assert host.spoken == [TEXT]      # 只念一次：前两拍没有被积压补播


def test_tick_yields_in_quiet_mode():
    """免打扰期间只丢声音，气泡照出（与报时 / 节日语音同口径）。"""
    host = _LegacyHost(periodic=True)
    quiet_mode.reset_shared_quiet_state()
    try:
        quiet_mode.shared_quiet_state().start()
        _tick(host)
        assert host.spoken == []
        assert host.shown == [TEXT]

        quiet_mode.shared_quiet_state().end_now()
        _tick(host)
        assert host.spoken == [TEXT]
    finally:
        quiet_mode.reset_shared_quiet_state()


def test_tick_yields_when_voice_volume_is_zero():
    """语音音量 0 = 静音（仓库既有口径）：念了也听不见，还白占通道。"""
    host = _LegacyHost(periodic=True, volume=0)
    _tick(host)
    assert host.spoken == []
    assert host.shown == [TEXT]


def test_blocked_tick_does_not_repeat_the_previous_sentence():
    """这一拍没显示（审批气泡占用）→ 不许把上一拍那句再念一遍。"""
    host = _LegacyHost(periodic=True)
    _tick(host)
    assert host.spoken == [TEXT]

    host._sticky_bubble_active = True
    _tick(host)
    assert host.spoken == [TEXT]      # 仍是 1 次：上一句没有被重复念


def test_tick_after_a_click_does_not_replay_the_click_sentence():
    """点击念过之后，被挡下的周期拍不许把点击那句当成新显示再念一遍。"""
    host = _LegacyHost(periodic=True)
    host.cfg["click_texts"] = ["点击那句。"]
    assert window_alerts.show_click_self_talk(host, "click-1") is True
    assert host.spoken == ["点击那句。"]

    host._sticky_bubble_active = True
    _tick(host)
    assert host.spoken == ["点击那句。"]

    host._sticky_bubble_active = False
    _tick(host)
    assert host.spoken == ["点击那句。", TEXT]


def test_image_bubble_stays_silent(tmp_path):
    """图片气泡没有可朗读的文本：只弹图，一声不响。"""
    image = tmp_path / "pic.png"
    image.write_bytes(b"\x89PNG\r\n\x1a\n")
    host = _LegacyHost(periodic=True, images=[image], image_chance=100)
    _tick(host)
    assert host._speech_bubble.images == [str(image)]
    assert host.spoken == []


# ------------------------------------------------ 4. 点击链路一个字都不改
def test_click_with_periodic_switch_on_speaks_exactly_once():
    """周期朗读开着时点击仍只念一次（周期接线没有在点击路径上多念一遍）。"""
    host = _LegacyHost(periodic=True)
    assert window_alerts.show_click_self_talk(host, "click-1") is True
    assert host.shown == [TEXT]
    assert host.spoken == [TEXT]


def test_click_stays_silent_when_only_periodic_switch_is_on():
    """只开周期朗读、点击朗读关着 → 点击照旧不出声（不借用别人的开关）。"""
    host = _LegacyHost(periodic=True, speak=False)
    assert window_alerts.show_click_self_talk(host, "click-1") is True
    assert host.shown == [TEXT]
    assert host.spoken == []


# ------------------------------------------------ 5. 通道缺失 / 桥拒收
def test_missing_channel_never_breaks_the_tick():
    """未接线（headless / 无语音模块）→ 只出气泡，不抛、不打断定时链。"""
    host = _LegacyHost(periodic=True)
    del host.on_self_talk_speak
    _tick(host)
    assert host.shown == [TEXT]
    assert host.scheduled == [True]   # after_display 重排照旧


def test_channel_refusal_keeps_the_bubble():
    """桥明确拒收（语音模块未激活）→ 降级为「有气泡没声音」。"""
    host = _LegacyHost(periodic=True)
    host.on_self_talk_speak = lambda _text: False
    _tick(host)
    assert host.shown == [TEXT]
    assert host.scheduled == [True]


def test_channel_exception_is_swallowed():
    """通道抛异常也不能影响气泡与重排。"""
    host = _LegacyHost(periodic=True)

    def boom(_text):
        raise RuntimeError("audio device gone")

    host.on_self_talk_speak = boom
    _tick(host)
    assert host.shown == [TEXT]
    assert host.scheduled == [True]
