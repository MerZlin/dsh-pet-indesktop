# -*- coding: utf-8 -*-
"""issue #315：切换系统默认音频设备后，音效必须跟着换设备出声。

判据（本文件的唯一验收口径）
--------------------------
**每一次真正发声之前，播放路径都必须把「当前默认输出端点」对账一次**；
端点变了就把旧设备上的通道整体作废、按需在新默认设备上重建。

为什么是「对账」而不是「监听」
----------------------------
- 不注册 ``IMMNotificationClient`` / 不打 ``WM_DEVICECHANGE``：8 宠场景下任何
  常驻订阅都要付跨线程 marshal 与 COM 生命周期成本；切默认设备是分钟级的人工
  动作，起播时对一次账就够（稳态零新增系统调用，见 ``test_*_steady_state_*``）。
- 设备枚举一律通过可注入的替身（``sound_winmm._default_render_device_id`` /
  ``chime_service._default_output_device``），测试**不枚举真实声卡**。

两条被覆盖的通道
----------------
1. ``pet/sound_winmm.py`` 的 ``waveOut`` 句柄池：``WAVE_MAPPER`` 只在
   ``waveOutOpen`` 那一刻解析默认设备，句柄一旦开着就绑死在当时的端点上。
   上层 ``ClickSoundPool.play_with_winmm`` 的 PCM16 热路径走 ``play_clip()``，
   早期实现只在 ``play()`` 里对账，热路径等于完全没对账（本文件的红用例）。
2. ``pet/voice/chime_service.py`` 的语音通道（报时 / 朗读 / 点击自言本地播报）：
   ``QMediaPlayer + QAudioOutput`` 只建一次并长期持有，``QAudioOutput`` 的设备
   在构造那一刻解析、之后不会跟随系统默认设备。
"""
from __future__ import annotations

import wave
from pathlib import Path
from types import SimpleNamespace

import pytest

from pet import click_sound, sound_winmm


# ---------------------------------------------------------------------------
# 装置
# ---------------------------------------------------------------------------

class _DeviceEnumeration:
    """可注入的「系统当前默认端点」替身：改 ``id`` 即模拟用户切设备。"""

    def __init__(self, initial: str | None = "{DEV-A}") -> None:
        self.id = initial
        self.reads = 0

    def __call__(self) -> str | None:
        self.reads += 1
        return self.id


class FakeWinmmApi:
    """``sound_winmm.WinmmApi`` 的同协议替身：只记事实，不碰 winmm.dll。"""

    def __init__(self) -> None:
        self.opened: list[tuple[int, int, int]] = []
        self.writes: list[tuple[int, bytes]] = []
        self.closed: list[int] = []
        self._inflight: dict[int, int] = {}
        self._done: dict[int, int] = {}
        self._next_handle = 1

    def open(self, channels: int, sample_rate: int, bits: int = 16) -> int:
        handle = self._next_handle
        self._next_handle += 1
        self.opened.append((handle, channels, sample_rate))
        self._inflight[handle] = 0
        self._done[handle] = 0
        return handle

    def close(self, handle: int) -> None:
        self.closed.append(handle)
        self._inflight.pop(handle, None)
        self._done.pop(handle, None)

    def write(self, handle: int, pcm: bytes) -> None:
        self.writes.append((handle, pcm))
        self._inflight[handle] = self._inflight.get(handle, 0) + 1

    def pending_count(self, handle: int) -> int:
        return self._inflight.get(handle, 0) + self._done.get(handle, 0)

    def reap(self, handle: int) -> int:
        return self._done.pop(handle, 0)

    def reset(self, handle: int) -> None:
        self._done[handle] = self._done.get(handle, 0) + self._inflight.pop(handle, 0)

    def set_volume(self, handle: int, packed: int) -> None:
        pass

    def finish_all(self) -> None:
        """模拟「这一声播完了」：让 reap 能收、句柄重新变空闲。"""
        for handle in list(self._inflight):
            self._done[handle] = self._done.get(handle, 0) + self._inflight.pop(handle, 0)


def _pcm16_wav(path: Path, *, channels: int = 1, rate: int = 22050, samples: int = 3528) -> Path:
    with wave.open(str(path), "wb") as out:
        out.setnchannels(channels)
        out.setsampwidth(2)
        out.setframerate(rate)
        out.writeframes(b"\x00\x10" * samples)
    return path


def _pool_with_fake_api() -> tuple[sound_winmm.WinmmSoundPool, FakeWinmmApi]:
    api = FakeWinmmApi()
    pool = sound_winmm.WinmmSoundPool(api=api)
    return pool, api


def _no_rate_limit(monkeypatch) -> None:
    """关掉限频，让「每次播放都对账一次」这条判据可以被逐次观测。"""
    monkeypatch.setattr(sound_winmm, "_DEVICE_CHECK_INTERVAL_S", 0.0)


# ---------------------------------------------------------------------------
# 通道 1：winmm 句柄池 —— 真实产品路由（click_sound.play_sound）
# ---------------------------------------------------------------------------

def test_click_play_sound_uses_current_default_device(tmp_path, monkeypatch):
    """点击音走真实产品路由（play_sound → play_with_winmm → play_clip）：

    切默认设备后第一次点击，必须在**新**默认设备上重开句柄。

    红在早期实现：``_follow_default_device()`` 只挂在 ``play()`` 上，而 PCM16
    wav（"绝大多数情况"）由 ``play_clip()`` 直通，热路径一次都没对账。
    """
    _no_rate_limit(monkeypatch)
    devices = _DeviceEnumeration()
    monkeypatch.setattr(sound_winmm, "_default_render_device_id", devices)

    pool = click_sound.ClickSoundPool()
    winmm_pool, api = _pool_with_fake_api()
    pool._winmm_pool = winmm_pool
    wav = _pcm16_wav(tmp_path / "click.wav")

    try:
        assert pool.play_sound(wav) is True
        handles_a = [(h, c, r) for (h, c, r) in api.opened]
        assert handles_a, "首次点击必须开过 waveOut 句柄"
        assert devices.reads >= 1, "起播前必须对账当前默认端点"

        devices.id = "{DEV-B}"
        assert pool.play_sound(wav) is True

        assert api.closed == [h for (h, _c, _r) in handles_a], (
            "切设备后旧端点上的句柄必须全部关闭"
        )
        assert len(api.opened) > len(handles_a), (
            "切设备后必须在新默认端点重开句柄（重新走 waveOutOpen 才会解析新端点）"
        )
        written_after_switch = {h for (h, _pcm) in api.writes if h not in {x for (x, _c, _r) in handles_a}}
        assert written_after_switch, "切换后的这一声必须写到新句柄上"
    finally:
        pool.clear()


def test_play_clip_reopens_on_default_device_change(tmp_path, monkeypatch):
    """池层判据：``play_clip()`` 自己就是播放入口，必须自带对账。

    ``ClickSoundPool`` 的两条直通路径（PCM16 wav、写盘失败的兜底）都只调
    ``play_clip()``，所以对账点必须在这里，而不是只在上层的 ``play()``。
    """
    _no_rate_limit(monkeypatch)
    devices = _DeviceEnumeration()
    monkeypatch.setattr(sound_winmm, "_default_render_device_id", devices)
    pool, api = _pool_with_fake_api()
    clip = sound_winmm.WavClip(b"\x00\x10" * 64, 1, 22050)

    try:
        assert pool.play_clip(clip) is True
        handles_a = list(api.opened)
        devices.id = "{DEV-B}"
        assert pool.play_clip(clip) is True
        assert api.closed == [h for (h, _c, _r) in handles_a]
        assert len(api.opened) > len(handles_a)
    finally:
        pool.clear()


def test_steady_state_reuses_handles_and_reads_device_once_per_play(tmp_path, monkeypatch):
    """端点不变：连点不重开、不重查——稳态零新增系统调用。"""
    _no_rate_limit(monkeypatch)
    devices = _DeviceEnumeration()
    monkeypatch.setattr(sound_winmm, "_default_render_device_id", devices)
    pool, api = _pool_with_fake_api()
    clip = sound_winmm.WavClip(b"\x00\x10" * 64, 1, 22050)

    try:
        assert pool.play_clip(clip) is True
        opened_after_first = len(api.opened)
        assert devices.reads == 1, "每次起播恰好对账一次"
        for expected in range(2, 7):
            api.finish_all()
            assert pool.play_clip(clip) is True
            assert devices.reads == expected, "每次起播恰好对账一次（零常驻、无定时器）"
        assert len(api.opened) == opened_after_first, (
            "端点没变时不许重开句柄（每次播放都重开不是修法）"
        )
        assert not api.closed, "端点没变时不许关句柄"
    finally:
        pool.clear()


def test_rate_limit_caps_queries_on_hot_path(tmp_path, monkeypatch):
    """限频窗口内连续点击只查一次：热路径不付多次 COM 往返。

    用受控时钟（不用 `monotonic()` 的绝对值做算术）：CI runner 可能是刚开机、
    uptime 只有几百秒，靠"真实 now 大于 2"做前提是踩时序。
    """
    devices = _DeviceEnumeration()
    monkeypatch.setattr(sound_winmm, "_default_render_device_id", devices)
    clock = {"now": 1000.0}
    monkeypatch.setattr(sound_winmm.time, "monotonic", lambda: clock["now"])
    pool, api = _pool_with_fake_api()
    clip = sound_winmm.WavClip(b"\x00\x10" * 64, 1, 22050)

    try:
        for _ in range(3):
            api.finish_all()
            assert pool.play_clip(clip) is True
        assert devices.reads == 1, "限频窗口（默认 2s）内只允许查一次"

        clock["now"] += sound_winmm._DEVICE_CHECK_INTERVAL_S + 0.01
        api.finish_all()
        assert pool.play_clip(clip) is True
        assert devices.reads == 2, "窗口过期后的下一次播放必须重新对账"
    finally:
        pool.clear()


def test_query_failure_keeps_playing_on_current_handles(tmp_path, monkeypatch):
    """默认端点查不到（COM 失败/非 Windows）：绝不清池、绝不影响播放。"""
    _no_rate_limit(monkeypatch)
    devices = _DeviceEnumeration("{DEV-A}")
    monkeypatch.setattr(sound_winmm, "_default_render_device_id", devices)
    pool, api = _pool_with_fake_api()
    clip = sound_winmm.WavClip(b"\x00\x10" * 64, 1, 22050)

    try:
        assert pool.play_clip(clip) is True
        opened = list(api.opened)
        devices.id = None
        api.finish_all()
        assert pool.play_clip(clip) is True
        assert not api.closed, "查询失败只代表不知道，不许误清句柄"
        assert api.opened == opened
    finally:
        pool.clear()


def test_warm_records_endpoint_so_later_switch_reopens(tmp_path, monkeypatch):
    """预热期开的句柄也要记账，否则会话内第一次切设备会漏掉。

    红在早期实现：``warm()`` 不记录端点，首次对账只做「记下当前值」而不迁移，
    于是预热出来的旧设备句柄会一直用到进程重启。
    """
    _no_rate_limit(monkeypatch)
    devices = _DeviceEnumeration("{DEV-A}")
    monkeypatch.setattr(sound_winmm, "_default_render_device_id", devices)
    pool, api = _pool_with_fake_api()
    wav = _pcm16_wav(tmp_path / "warm.wav")

    try:
        assert pool.warm([wav]) > 0, "预热必须真的开设备"
        handles_a = list(api.opened)
        devices.id = "{DEV-B}"
        assert pool.play(wav) is True
        assert api.closed == [h for (h, _c, _r) in handles_a], (
            "预热时开的句柄绑在旧端点上，切设备后必须作废"
        )
        assert len(api.opened) > len(handles_a)
    finally:
        pool.clear()


def test_unknown_endpoint_then_resolved_rebuilds_once(monkeypatch):
    """查询先失败、后成功：句柄归属无法证明 → 清一次，之后不再反复清。

    一次性代价（~70ms 重开）只在「打开设备时读不到端点」这条路径上付一次；
    稳态（端点已知且不变）零新增。
    """
    _no_rate_limit(monkeypatch)
    devices = _DeviceEnumeration(None)
    monkeypatch.setattr(sound_winmm, "_default_render_device_id", devices)
    pool, api = _pool_with_fake_api()
    clip = sound_winmm.WavClip(b"\x00\x10" * 64, 1, 22050)

    try:
        assert pool.play_clip(clip) is True          # 端点未知，句柄已开
        handles_unknown = list(api.opened)
        devices.id = "{DEV-B}"                        # 第一次真正读到
        api.finish_all()
        assert pool.play_clip(clip) is True
        assert api.closed == [h for (h, _c, _r) in handles_unknown], (
            "句柄归属无法证明时必须作废一次，不能在未知设备上继续播"
        )
        closed_once = list(api.closed)
        opened_once = list(api.opened)
        devices.reads = 0
        for _ in range(3):
            api.finish_all()
            assert pool.play_clip(clip) is True
        assert api.closed == closed_once, "端点稳定后不许再清池"
        assert api.opened == opened_once
    finally:
        pool.clear()


# ---------------------------------------------------------------------------
# 通道 2：语音通道（QMediaPlayer + QAudioOutput 长期持有）
# ---------------------------------------------------------------------------

class _FakeOutputDevice:
    """``QAudioDevice`` 的最小替身：只给 id / isNull 两个被用到的判据。"""

    def __init__(self, device_id: str) -> None:
        self._id = device_id
        self._null = False

    def id(self) -> bytes:
        return self._id.encode()

    def isNull(self) -> bool:  # noqa: N802 - 对齐 Qt API
        return self._null


class _DeviceAwareAudioOut:
    """``QAudioOutput`` 替身：记下当前指向哪台设备，支持 setDevice 迁走。"""

    def __init__(self, device: _FakeOutputDevice) -> None:
        self._device = device
        self.volumes: list[float] = []
        self.device_changes: list[bytes] = []

    def device(self) -> _FakeOutputDevice:  # noqa: N802 - 对齐 Qt API
        return self._device

    def setDevice(self, device) -> None:  # noqa: N802 - 对齐 Qt API
        self._device = device
        self.device_changes.append(device.id())

    def setVolume(self, value: float) -> None:  # noqa: N802 - 对齐 Qt API
        self.volumes.append(value)


class _FakePlayer:
    def __init__(self) -> None:
        self.plays = 0

    def setSource(self, url) -> None:  # noqa: N802 - 对齐 Qt API
        pass

    def play(self) -> None:
        self.plays += 1

    def stop(self) -> None:
        pass


def _chime_service(tmp_path):
    """最小可用服务：真实构造（要 __init__ 的定时器/状态位），播放器全替身。"""
    from PySide6.QtWidgets import QApplication

    import pet.voice.chime_service as svc_mod
    from pet.config import Config

    QApplication.instance() or QApplication([])
    cfg = Config(base=tmp_path)
    app = SimpleNamespace(
        config=cfg,
        win=SimpleNamespace(show_bubble=lambda *a, **k: None, occupied=False),
        system_notify=lambda *a, **k: None,
    )
    return svc_mod, svc_mod.VoiceChimeService(app), cfg


def test_voice_playback_repoints_after_default_output_changes(tmp_path, monkeypatch):
    """语音通道（报时/朗读/点击自言本地播报）起播前必须对比当前默认输出设备。

    红在早期实现：``QAudioOutput`` 在 ``_ensure_player()`` 里只建一次，默认设备
    在构造那一刻解析，之后一直往旧设备出声。
    """
    svc_mod, service, _cfg = _chime_service(tmp_path)
    audio = _DeviceAwareAudioOut(_FakeOutputDevice("A"))
    service._player = _FakePlayer()
    service._audio_out = audio
    service._ensure_player = lambda: True
    devices = {"device": _FakeOutputDevice("A")}
    monkeypatch.setattr(svc_mod, "_default_output_device", lambda: devices["device"])
    wav = _pcm16_wav(tmp_path / "voice.wav")

    assert service._play_only(str(wav)) is True
    assert audio.device_changes == [], "端点没变时不许扰动输出对象"

    devices["device"] = _FakeOutputDevice("B")
    assert service._play_only(str(wav)) is True
    assert audio.device_changes == [b"B"], "切设备后必须把输出重新指向当前默认设备"

    devices["device"] = _FakeOutputDevice("B")
    assert service._play_only(str(wav)) is True
    assert audio.device_changes == [b"B"], "端点稳定后不许每次都重设（每次重设会打断输出）"


def test_voice_playback_tolerates_unknown_default_device(tmp_path, monkeypatch):
    """默认设备查不到 / 替身没有 device()：对账直接让路，绝不打断播放。"""
    svc_mod, service, _cfg = _chime_service(tmp_path)
    audio = _DeviceAwareAudioOut(_FakeOutputDevice("A"))
    service._player = _FakePlayer()
    service._audio_out = audio
    service._ensure_player = lambda: True
    monkeypatch.setattr(svc_mod, "_default_output_device", lambda: None)
    wav = _pcm16_wav(tmp_path / "voice2.wav")

    assert service._play_only(str(wav)) is True
    assert audio.device_changes == [], "查询失败不许动输出对象"

    # 替身没有 device()（历史测试里的 _FakeAudioOut 就是这样）：同样让路
    service._audio_out = SimpleNamespace(setVolume=lambda value: None)
    assert service._play_only(str(wav)) is True


@pytest.mark.parametrize("path_kind", ["play_only", "play_and_bubble"])
def test_voice_both_playback_exits_sync_device(tmp_path, monkeypatch, path_kind):
    """两个起播出口（报时/朗读的 ``_play_and_bubble``、外部播报的 ``_play_only``）
    都要对账：新增通道不能只挂一处。"""
    svc_mod, service, _cfg = _chime_service(tmp_path)
    audio = _DeviceAwareAudioOut(_FakeOutputDevice("A"))
    service._player = _FakePlayer()
    service._audio_out = audio
    service._ensure_player = lambda: True
    service._bubble = lambda *a, **k: None
    devices = {"device": _FakeOutputDevice("B")}
    monkeypatch.setattr(svc_mod, "_default_output_device", lambda: devices["device"])
    wav = _pcm16_wav(tmp_path / "voice3.wav")

    if path_kind == "play_only":
        assert service._play_only(str(wav)) is True
    else:
        service._play_and_bubble(str(wav), "一点整")
    assert audio.device_changes == [b"B"], f"{path_kind} 起播前必须对账默认输出设备"
