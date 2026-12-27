# -*- coding: utf-8 -*-
"""legacy 周期朗读的两处跨文件尾巴（issue #347 / #394）。

第一波（``.scratch/45-release/fragments/fix-347-394.md``）把 legacy 拓扑的周期
这一拍接进了音频通道，但留下两处**结构缺口**，本文件把它们钉死：

1. **通道忙闸门读不到通道**。``voice/self_talk.periodic_yield_reason`` 用
   ``action_sound_wiring.speech_channel_busy(shell)`` 判忙，而它读的是
   ``shell.on_audio_channel``；``pet/app.py`` 只把这条只读桥注给 overlay 壳，
   legacy 的 ``PetWindow`` 没有这个属性 ⇒ 这一闸在 legacy 上恒"不忙"（语音正在
   念时周期气泡照样插一句）。契约：``services/window_wiring.py`` 与
   ``on_self_talk_speak`` 并列注上同一个只读读取者。
2. **日志仍写"点击"**。``AppShell.speak_self_talk`` 的两处 ``log_tag`` 硬编码成
   「点击自言自语」，周期那一拍真的念出来之后播放记录仍写成"点击"——正是 #347
   那条"11 条播放记录全是点击"的观感来源。契约：``speak_self_talk`` 收
   ``log_tag`` 关键字参数（**默认值不变**，点击路径逐字不变），
   ``voice/self_talk.py`` 的周期入口传「周期自言自语」。

纪律：真实 ``AppShell`` + 真实 ``_wire_window`` / 真实 ``speak_self_talk``（判的是
生产接线本身，不是替身口径）；只有音频通道是替身——真通道要合成后端与声卡，出声
归人工清单。全部 offscreen，同步直调，不赌时序。
"""

from __future__ import annotations

import hashlib
import logging
import os
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

from pet import quiet_mode
from pet.voice import self_talk

TEXT = "再陪你一会儿。"

CLICK_TAG = "点击自言自语"
PERIODIC_TAG = "周期自言自语"

LOG = "dsh-pet-standalone"


def _qapp():
    return QApplication.instance() or QApplication([])


class _Win:
    """``_wire_window`` 只做赋值，所以窗形替身只需要能挂属性。"""


class _Cfg(dict):
    """每宠配置视图的最小替身（``periodic_yield_reason`` 只读三个键）。"""


def _cfg(**values):
    merged = {"character": "shenshen", "voice_chime_volume": 80}
    merged.update(values)
    return _Cfg(merged)


def _shell(tmp_path):
    from pet.app import AppShell
    from pet.config import Config

    return AppShell(_qapp(), Config(base=tmp_path), enable_chat=False)


class _Channel:
    """音频通道替身：只记「这一句用什么标签播的」。

    ``channel_idle`` 与 ``VoiceChimeService`` 同名同义——``speech_channel_busy``
    就是通过它判忙的，所以这里必须是真属性而不是常量。
    """

    def __init__(self, *, idle: bool = True, play_ok: bool = True) -> None:
        self.idle = idle
        self.play_ok = play_ok
        self.tags: list[str] = []
        self.texts: list[str] = []

    @property
    def channel_idle(self) -> bool:
        return self.idle

    def is_running(self) -> bool:
        return True

    def apply_config(self) -> None:
        pass

    def play_file(self, path, *, log_tag="") -> bool:
        self.tags.append(log_tag)
        return self.play_ok

    def speak(self, text, *, log_tag="", respect_quiet=True) -> bool:
        self.tags.append(log_tag)
        self.texts.append(text)
        return True


def _precached_wav(cfg, text: str) -> Path:
    """按产品的经典缓存命名放一个结构自洽的 wav（查找侧会核对 RIFF 长度）。"""
    name = hashlib.md5(text.encode("utf-8")).hexdigest()[:16] + ".wav"
    voice_dir = Path(cfg.dir) / "self_talk_voice"
    voice_dir.mkdir(parents=True, exist_ok=True)
    path = voice_dir / name
    payload = b"\x00\x00" * 16
    fmt = (
        b"fmt " + (16).to_bytes(4, "little") + b"\x01\x00\x01\x00"
        + (16000).to_bytes(4, "little") + (32000).to_bytes(4, "little")
        + b"\x02\x00\x10\x00"
    )
    body = b"WAVE" + fmt + b"data" + len(payload).to_bytes(4, "little") + payload
    path.write_bytes(b"RIFF" + (len(body) - 4).to_bytes(4, "little") + body)
    return path


def _quiet_reset():
    quiet_mode.reset_shared_quiet_state()


# ------------------------------------------------- 1. legacy 通道忙闸门真的读到通道
def test_legacy_wiring_injects_the_read_only_audio_channel(tmp_path):
    """``_wire_window`` 与 ``on_self_talk_speak`` 并列注上通道读取者。

    「只读」是硬口径：没建通道时它必须回 None，而不是为这一问凭空建一套合成后端
    （``AudioChannel`` 的懒创建语义见 ``services/voice.py::audio_channel``）。
    """
    shell = _shell(tmp_path)
    win = _Win()
    shell.instance._wire_window(win)

    assert callable(getattr(win, "on_audio_channel", None)), \
        "legacy 窗上必须能读到通道（否则周期朗读的通道忙闸门恒不忙）"
    assert win.on_audio_channel() is None, "只是问一句，不许懒创建通道"

    channel = _Channel()
    shell.voice_chime_service = channel
    try:
        assert win.on_audio_channel() is channel, "注的必须是这条进程级唯一通道"
    finally:
        shell.voice_chime_service = None


def test_legacy_periodic_gate_reads_the_wired_channel(tmp_path):
    """通道忙 → 周期这一拍让路；通道空闲 → 放行。判据是**真** AppShell 的通道。"""
    from pet.action_sound_wiring import speech_channel_busy

    shell = _shell(tmp_path)
    win = _Win()
    shell.instance._wire_window(win)
    win.cfg = _cfg(self_talk_periodic_speak=True)
    _quiet_reset()

    shell.voice_chime_service = _Channel(idle=False)
    try:
        assert speech_channel_busy(win) is True
        assert self_talk.periodic_yield_reason(win) == "音频通道忙"
    finally:
        shell.voice_chime_service = None

    shell.voice_chime_service = _Channel(idle=True)
    try:
        assert speech_channel_busy(win) is False
        assert self_talk.periodic_yield_reason(win) == ""
    finally:
        shell.voice_chime_service = None


# ------------------------------------------------- 2. 周期那一拍带「周期」标签
def test_legacy_periodic_speak_carries_the_periodic_log_tag(tmp_path, monkeypatch, caplog):
    """legacy 周期这一拍：播放记录必须写「周期自言自语」，不再是「点击自言自语」。

    走的是**生产接线**：``_wire_window`` 注的桥（``_slot_wrap(speak_self_talk)``）
    ——这同时钉住"周期标签必须穿过 ``_slot_wrap`` 的 ``*args/**kwargs`` 包装"。
    """
    shell = _shell(tmp_path)
    win = _Win()
    shell.instance._wire_window(win)
    win.cfg = _cfg(self_talk_periodic_speak=True)
    _quiet_reset()

    cached = _precached_wav(shell.config, TEXT)
    channel = _Channel()
    monkeypatch.setattr(shell, "ensure_audio_channel", lambda: channel)

    with caplog.at_level(logging.INFO, logger=LOG):
        assert self_talk.speak_periodic_self_talk(win, TEXT) is True

    assert channel.tags == [PERIODIC_TAG]
    assert f"{PERIODIC_TAG}：播放预缓存台词 {cached.name}（本地，不走网络）" in caplog.text
    assert CLICK_TAG not in caplog.text, "周期那一拍不许再写成点击"


def test_legacy_periodic_synth_fallback_carries_the_periodic_log_tag(tmp_path, monkeypatch, caplog):
    """没有预缓存（主人新加的台词）→ 回落在线合成，标签同样是「周期」。"""
    shell = _shell(tmp_path)
    win = _Win()
    shell.instance._wire_window(win)
    win.cfg = _cfg(self_talk_periodic_speak=True)
    _quiet_reset()

    channel = _Channel()
    monkeypatch.setattr(shell, "ensure_audio_channel", lambda: channel)

    with caplog.at_level(logging.INFO, logger=LOG):
        assert self_talk.speak_periodic_self_talk(win, "一句还没预缓存的新台词。") is True

    assert channel.texts == ["一句还没预缓存的新台词。"]
    assert channel.tags == [PERIODIC_TAG]


# ------------------------------------------------- 3. 点击路径逐字不变
def test_click_path_log_is_byte_identical(tmp_path, monkeypatch, caplog):
    """点击朗读（overlay 与 legacy 共用这一条桥）的标签与日志**逐字**不变。

    overlay 把裸方法 ``self.speak_self_talk`` 直接注给壳、调用时只传一句文本，
    所以默认值必须是原来那个字面量——否则 overlay 的播放记录会跟着变。
    """
    shell = _shell(tmp_path)
    cached = _precached_wav(shell.config, TEXT)
    channel = _Channel()
    monkeypatch.setattr(shell, "ensure_audio_channel", lambda: channel)

    with caplog.at_level(logging.INFO, logger=LOG):
        assert shell.speak_self_talk(TEXT) is True   # 点击链路就这样调（一个参数）

    assert channel.tags == [CLICK_TAG]
    assert f"{CLICK_TAG}：播放预缓存台词 {cached.name}（本地，不走网络）" in caplog.text
    assert PERIODIC_TAG not in caplog.text


def test_click_path_synth_fallback_log_is_byte_identical(tmp_path, monkeypatch):
    """回落在线合成这一支的 ``log_tag`` 同样按老字面量**精确**传进去。"""
    shell = _shell(tmp_path)
    channel = _Channel()
    monkeypatch.setattr(shell, "ensure_audio_channel", lambda: channel)

    assert shell.speak_self_talk("一句还没预缓存的新台词。") is True
    assert channel.tags == [CLICK_TAG]


def test_speak_self_talk_log_tag_is_keyword_only_with_click_default():
    """``log_tag`` 只能按关键字传、默认值就是老字面量（overlay 注入用的是默认）。"""
    import inspect

    from pet.services.voice import VoiceAssembly

    param = inspect.signature(VoiceAssembly.speak_self_talk).parameters["log_tag"]
    assert param.default == CLICK_TAG
    assert param.kind is inspect.Parameter.KEYWORD_ONLY


# ------------------------------------------------- 4. 单参桥不因新参数而崩
def test_single_argument_bridge_still_works(tmp_path):
    """第三形式替身 / 旧注入点只收一句文本时，周期链路照旧只传文本。

    用 ``TypeError`` 兜底重试会顺手把桥**内部**的真实错误当成"不支持关键字"，
    同一句就念两遍；所以判据是签名，不是异常。
    """
    host = _Host(cfg=_cfg(self_talk_periodic_speak=True))
    _quiet_reset()
    assert self_talk.speak_periodic_self_talk(host, TEXT) is True
    assert host.spoken == [TEXT]


class _Host:
    """host 形替身：只有一个单参朗读桥（没有 ``_shell``、没有 ``on_audio_channel``）。"""

    def __init__(self, *, cfg) -> None:
        self.cfg = cfg
        self.spoken: list[str] = []
        self.on_self_talk_speak = self.spoken.append
