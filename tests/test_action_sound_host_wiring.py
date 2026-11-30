# -*- coding: utf-8 -*-
"""动作音效的**宿主接线**回归（issue #344 终审 D 项）。

三条缺陷，三条回归：

1. **语音占用判据接错宿主**：``action_sound_wiring.speech_channel_busy`` 早先读
   ``shell.app.voice_chime_service``，而 overlay 壳的 ``app`` 是 ``QApplication``
   而不是 ``AppShell``——那条属性永远读不到，语音在念时动作音效照旧放行。通道
   现在由 ``AppShell.start`` 注入（``VoiceAssembly.audio_channel``），本文件用
   **真 AppShell + 真 OverlayShell** 验证。
2. **排队后的复核缺失**：发声经 ``QTimer.singleShot(0, ...)`` 推迟一轮事件循环，
   那一轮里免打扰可能被打开、语音可能开始念——提交时的结论不能当成"现在还能
   响"。用真事件循环模拟这个窗口。
3. **legacy / 直播捕获拓扑没有这条起播缝**：接线只装在 overlay 壳上
   （``PetSprite.bind_clip`` → 行为控制器），legacy 单窗下开关打开也一声不响。
   设置页因此如实置灰 + 说明，不留"开了没反应"的活开关。

装配口径同 ``tests/test_overlay_app_hosts.py``：真 AppShell + 真 PetInstance + 真
OverlayShell（素材库是 ffmpeg 子进程边界，用替身）。播放出口（winmm /
QtMultimedia）是操作系统边界，用 ``click_sound.play_sound`` 替身记录"这一声到底
提交了没有"。语音通道用真 ``VoiceChimeService`` 对象，只在"让它忙"这一处替身
——合成本身在单测里跑不了。

纪律：offscreen；排队窗口用真事件循环（``processEvents``），不 sleep 赌时序。
"""
from __future__ import annotations

import ast
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

import pet.app as app_mod
import pet.modern_settings_dialog as settings_mod
import pet.settings_pet_controls as pet_controls
import tests.test_overlay_window_capabilities as cap
import tests.test_sprite_menu_facade as fac
from pet import click_sound, quiet_mode
from pet.app import AppShell, PetInstance
from pet.config import Config
from pet.modern_settings_dialog import SettingRow
from pet.overlay_shell import OverlayShell
from pet.pet_sprite import PetSprite
from pet.voice.chime_service import VoiceChimeService
from tests.test_action_sound import _wav

app = QApplication.instance() or QApplication([])

CLIP = "涮火锅"


class _HostLibrary(fac.RichLibrary):
    """素材库替身：媒体解码（ffmpeg 子进程）不是单测能跑的边界。"""


class _HostInstance(PetInstance):
    """真 PetInstance，只换掉素材库这一条边界。"""

    def _create_library(self, character_id):
        return _HostLibrary()


def _make_overlay_app(tmp_path):
    """真 AppShell + 真 PetInstance + 真 OverlayShell（sprite 工厂真 PetSprite）。"""
    config = Config(base=tmp_path)
    shell = AppShell(app, config)
    inst = _HostInstance(shell, config)
    shell.instance = inst
    shell._instances = [inst]
    shared = getattr(shell, "_shared", None)
    overlay = OverlayShell(
        app, inst,
        screen=cap.FakeScreen((0, 0, 1920, 1080), (0, 0, 1920, 1040)),
        sprite_factory=lambda lib, pos, scale: PetSprite(lib, pos=pos, scale=scale),
        agent_link_manager=getattr(shared, "agent_link", None),
        proactive_watcher=getattr(shared, "proactive", None))
    # 与 ``AppShell.start`` 的 overlay 分支同一注入：壳只持 ``QApplication``，
    # 拿不到 AppShell 的服务，两条回调都是这条桥（见文件头的缺陷 1）。
    overlay.on_self_talk_speak = shell.speak_self_talk
    overlay.on_audio_channel = shell.audio_channel
    shell._overlay_shell = overlay
    return shell, overlay


def _teardown(overlay) -> None:
    overlay._teardown_settings_command_watch()
    overlay._delete_runtime_marker()
    if getattr(overlay, "tray", None) is not None:
        overlay.tray.hide()


def _enable_sounds(config) -> None:
    config.set("action_sound_enabled", True)
    config.set("action_sound_volume", 0.7)


def _material(config, clip: str = CLIP) -> Path:
    """自定义覆盖目录里的素材：``<配置目录>/sounds/actions/<动画名>.wav``。"""
    return _wav(config.dir / "sounds" / "actions" / f"{clip}.wav")


def _record_plays(monkeypatch) -> list[tuple[Path, float]]:
    """播放出口替身（唯一音效通道 = ``click_sound.play_sound``，OS 边界）。"""
    played: list[tuple[Path, float]] = []

    def fake_play(path, volume=1.0):
        played.append((Path(path), float(volume)))
        return True

    monkeypatch.setattr(click_sound, "play_sound", fake_play)
    return played


def _busy_switch(monkeypatch):
    """让真语音通道"忙"：``channel_idle`` 是它自己的占用判据（合成本身跑不了）。"""
    busy = {"on": False}
    monkeypatch.setattr(VoiceChimeService, "channel_idle",
                        property(lambda self: not busy["on"]))
    return busy


# ------------------------------------------------------- 缺陷 1：判据接错宿主
def test_voice_channel_busy_blocks_action_sound(tmp_path, monkeypatch):
    """语音在念 → 动作音效让路（判据读 AppShell 注入的那条通道）。"""
    shell, overlay = _make_overlay_app(tmp_path)
    try:
        _enable_sounds(shell.config)
        _material(shell.config)
        played = _record_plays(monkeypatch)
        channel = shell.ensure_audio_channel()
        assert channel is not None, "真 AppShell 的语音通道"
        assert overlay.on_audio_channel() is channel, "注入的就是那一条（不新造通道）"
        busy = _busy_switch(monkeypatch)

        busy["on"] = True
        overlay._action_sound_started(None, CLIP)
        assert overlay._action_sound.last_reason == "speech", "语音在念时不许放行"
        app.processEvents()
        assert played == [], "语音在念时不许叠音"

        busy["on"] = False
        overlay._action_sound_started(None, CLIP)
        app.processEvents()
        assert [path.name for path, _volume in played] == [f"{CLIP}.wav"], (
            "语音结束后照常出声（不是永久拉黑）")
    finally:
        _teardown(overlay)


def test_queued_sound_is_dropped_when_voice_starts(tmp_path, monkeypatch):
    """排队之后语音才开始念：这一声不响，且不占着下一段的节流额度。"""
    shell, overlay = _make_overlay_app(tmp_path)
    try:
        _enable_sounds(shell.config)
        _material(shell.config)
        played = _record_plays(monkeypatch)
        shell.ensure_audio_channel()
        busy = _busy_switch(monkeypatch)
        player = overlay._action_sound

        assert player.on_clip_started(None, CLIP) is True, "提交时语音通道空闲"
        busy["on"] = True                       # 排队那一轮里语音开始念
        app.processEvents()
        assert played == [], "语音已经开始念了，排队中的动作音效不许再响"
        assert player.last_reason == "speech"

        busy["on"] = False
        assert player.on_clip_started(None, CLIP) is True, (
            "没响过的那一声不许吃掉下一段的冷却（假钟一格没走，归还额度后立刻可提交）")
        app.processEvents()
        assert len(played) == 1
    finally:
        _teardown(overlay)


def test_queued_sound_is_dropped_when_quiet_turns_on(tmp_path, monkeypatch):
    """排队之后用户开了免打扰：这一声不响（与点击音共用同一份免打扰判据）。"""
    shell, overlay = _make_overlay_app(tmp_path)
    try:
        _enable_sounds(shell.config)
        _material(shell.config)
        played = _record_plays(monkeypatch)
        player = overlay._action_sound
        assert player.on_clip_started(None, CLIP) is True
        quiet_mode.shared_quiet_state().start(30)   # 与右键菜单同一条入场路径
        app.processEvents()
        assert played == []
        assert player.last_reason == "quiet"
    finally:
        quiet_mode.reset_shared_quiet_state()
        _teardown(overlay)


def test_busy_read_comes_from_the_injected_channel_not_the_qapplication():
    """判据来自注入的通道回调；挂在 ``QApplication`` 上的同名属性一律不算。"""

    class _Channel:
        channel_idle = False

    class _Application:                        # QApplication 不是 AppShell
        voice_chime_service = _Channel()

    shell = SimpleNamespace(app=_Application())
    from pet import action_sound_wiring as wiring

    assert wiring.speech_channel_busy(shell) is False, (
        "``shell.app`` 上的同名属性是早先的误读，不许再当判据")
    shell.on_audio_channel = lambda: _Channel()
    assert wiring.speech_channel_busy(shell) is True
    shell.on_audio_channel = lambda: None      # 没开语音：通道不存在 = 不占用
    assert wiring.speech_channel_busy(shell) is False


def test_app_shell_assembly_injects_the_audio_channel():
    """生产接线守卫：这条桥只存在于 ``AppShell.start`` 的 overlay 分支。

    单测里的手工注入看不出"生产漏了注入"（漏了就是永远不忙的旧症状），所以这里
    直接对装配点做结构断言。
    """
    tree = ast.parse(Path(app_mod.__file__).read_text(encoding="utf-8"))
    shell_cls = next(node for node in ast.walk(tree)
                     if isinstance(node, ast.ClassDef) and node.name == "AppShell")
    start = next(node for node in shell_cls.body
                 if isinstance(node, ast.FunctionDef) and node.name == "start")
    injected = [
        node
        for node in ast.walk(start) if isinstance(node, ast.Assign)
        for target in node.targets
        if isinstance(target, ast.Attribute) and target.attr == "on_audio_channel"
    ]
    assert injected, "AppShell.start 必须把语音通道注入 overlay 壳"
    assert isinstance(injected[0].value, ast.Attribute)
    assert injected[0].value.attr == "audio_channel", "注入的是 AppShell 的通道读取"


# ---------------------------- 缺陷 3：legacy 拓扑静默失效（4.5.0 收口已接线，置灰撤除）
def _settings_dialog(tmp_path, monkeypatch, *, overlay: bool):
    monkeypatch.setattr(settings_mod.autostart_mod, "is_enabled", lambda: False)
    monkeypatch.setattr(pet_controls, "_is_overlay_topology", lambda: overlay)
    return settings_mod.ModernSettingsDialog(Config(base=tmp_path), include_ai=True)


def test_legacy_topology_keeps_the_action_sound_controls_usable(tmp_path, monkeypatch):
    """legacy / 直播捕获拓扑也接线了（`PetWindow._switch` 是起播点）⇒ 两行都是活的。

    D 表 #344a：先把 legacy 接上同一条决策链，才允许把置灰撤掉；两行必须**配对**
    解开（只解开关会留一个"调了没有任何效果"的活音量行）。
    """
    dialog = _settings_dialog(tmp_path, monkeypatch, overlay=False)
    try:
        toggle = dialog.action_sound_check
        volume = dialog.action_sound_volume_spin
        assert toggle.isEnabled() is True, "legacy 已接线 ⇒ 不许再置灰"
        assert volume.isEnabled() is True, "音量行与开关同一口径，必须配对解开"
        assert "仅单合成窗" not in toggle.toolTip()
        assert "仅单合成窗" not in volume.toolTip()
        row = dialog.findChild(SettingRow, "settingRow_action_sound_enabled")
        assert row is not None, "行与说明照旧在"
        assert row.control is toggle
    finally:
        dialog.close()


def test_overlay_topology_keeps_the_action_sound_switch_usable(tmp_path, monkeypatch):
    dialog = _settings_dialog(tmp_path, monkeypatch, overlay=True)
    try:
        assert dialog.action_sound_check.isEnabled() is True
        assert dialog.action_sound_volume_spin.isEnabled() is True
    finally:
        dialog.close()


# ------------------------------------------------------- 缺陷 5：不扫描 / 不播放
def test_install_does_not_scan_while_the_switch_is_off(monkeypatch):
    """开关关着：接线期的预热一次索引都不解析（默认关的机器零磁盘开销）。"""
    from pet import action_sound_wiring as wiring
    from pet.action_sound import SoundIndex

    scans: list[tuple] = []
    monkeypatch.setattr(wiring, "load_sound_index",
                        lambda *args, **kwargs: (scans.append(args), SoundIndex())[1])
    shell = SimpleNamespace(_config={"action_sound_enabled": False,
                                     "action_sound_volume": 0.7})
    player = wiring.install(shell)
    assert scans == [], "关着的时候连扫盘都不做"
    assert player.on_clip_started(None, CLIP) is False
    assert player.last_reason == "disabled"
    assert scans == []
