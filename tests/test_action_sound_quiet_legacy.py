# -*- coding: utf-8 -*-
"""legacy 拓扑的免打扰判据（4.5.0 收口第四波 legacy-quiet）。

**遗留从哪来**：第二波 ``tail-wiring``（``.scratch/45-release/fragments/tail-wiring.md``
第 3 条风险）点名 ``pet/action_sound_wiring.quiet_active`` 读 ``shell._config``，而
legacy 的 ``PetWindow`` 只有 ``cfg``。真实语义由本文件钉住：那次 ``AttributeError``
被裸 ``except`` 吃掉后退回出厂默认 ``DEFAULT_QUIET_ALSO_ON_FULLSCREEN = True``，
所以 legacy 的「全屏也算免打扰」是**恒生效**（不是恒不生效）——用户把这个键关掉，
legacy 仍然按全屏静音。

生产活路径是 ``voice/self_talk.periodic_yield_reason``（legacy 周期朗读的那道让路闸，
第一波 #347/#394 修的）；动作音效在 legacy 尚未接线（设置页如实置灰），但下一版把
它接到 legacy 时就会踩同一个地雷，所以这里连「真的不出声」一起钉死。

两个拓扑必须读**同一份**配置真源：legacy 的 ``PetWindow.cfg`` 是 ``PetInstance.config``
（``SlotRoutedConfig``），``quiet_also_on_fullscreen`` 是**全局键**（不在
``pet_profiles.PER_PET_KEYS`` 里）⇒ 路由到主配置本体；overlay 壳的 ``cfg`` 是主宠
视图，底层 ``_config`` 就是主配置本体。两侧取值必然相同，本文件对它做等式断言。

纪律：offscreen；排队那一轮用真事件循环（``processEvents``），不 sleep 赌时序；
播放出口（winmm / QtMultimedia）是 OS 边界，用 ``click_sound.play_sound`` 替身。
"""
from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

from pet import action_sound_wiring as wiring
from pet import click_sound, quiet_mode
from pet.config import Config
from pet.settings_slot_config import SlotRoutedConfig
from tests.test_action_sound import _wav

app = QApplication.instance() or QApplication([])

CLIP = "涮火锅"


class _LegacyWindow:
    """legacy ``PetWindow`` 的配置面形状：只有 ``cfg``，**没有** ``_config``。

    刻意做成真类而不是 ``SimpleNamespace``：它要挡住"又有人把 ``_config`` 当判据"
    这条路——legacy 的事实就是没有这个属性（本文件里对它做存在性断言）。
    """

    def __init__(self, cfg) -> None:
        self.cfg = cfg


def _legacy_window(tmp_path: Path):
    """生产形状：legacy ``PetInstance.config`` = ``SlotRoutedConfig(identity, 主配置, 0)``。

    取 ``pet/app.py`` 启动分支里造 ``PetInstance`` 的同一份身份（``slot-0``），
    不自造第二个视图：全局键经它路由到主配置，每宠键才落 slot 档案。
    """
    main = Config(base=tmp_path)
    identity = SimpleNamespace(dir=main.dir, path=main.dir / "config-slot-0.json",
                               instance_id="slot-0", data={})
    return main, _LegacyWindow(SlotRoutedConfig(identity, main, 0))


def _overlay_shaped(main: Config, routed: SlotRoutedConfig) -> SimpleNamespace:
    """overlay 壳的判据面形状：``cfg``（主宠视图）+ ``_config``（主配置本体）。"""
    return SimpleNamespace(cfg=routed, _config=main)


def _material(main: Config, clip: str = CLIP) -> Path:
    """自定义覆盖目录里的素材：``<配置目录>/sounds/actions/<动画名>.wav``。"""
    return _wav(main.dir / "sounds" / "actions" / f"{clip}.wav")


def _record_plays(monkeypatch) -> list[tuple[Path, float]]:
    """播放出口替身（唯一音效通道 = ``click_sound.play_sound``，OS 边界）。"""
    played: list[tuple[Path, float]] = []

    def fake_play(path, volume=1.0):
        played.append((Path(path), float(volume)))
        return True

    monkeypatch.setattr(click_sound, "play_sound", fake_play)
    return played


def _enable_sounds(main: Config) -> None:
    main.set("action_sound_enabled", True)
    main.set("action_sound_volume", 0.7)


# ============================================ 1. 两个方向都断言（键开 / 键关）
def test_legacy_is_quiet_on_fullscreen_when_the_key_is_on(tmp_path):
    """键开（出厂默认）+ 全屏 ⇒ 免打扰（这一边旧代码也绿：它是"没测反"的对照）。"""
    main, win = _legacy_window(tmp_path)
    main.set("quiet_also_on_fullscreen", True)
    try:
        quiet_mode.note_fullscreen(True)          # 唯一全屏信号入口（生产同名）
        assert wiring.quiet_active(win) is True
    finally:
        quiet_mode.reset_shared_quiet_state()


def test_legacy_is_not_quiet_on_fullscreen_when_the_key_is_off(tmp_path):
    """键关 + 全屏 ⇒ **不**免打扰。这一边就是那个 bug：旧代码恒 True。"""
    main, win = _legacy_window(tmp_path)
    main.set("quiet_also_on_fullscreen", False)
    try:
        quiet_mode.note_fullscreen(True)
        assert wiring.quiet_active(win) is False, (
            "用户把「全屏也算免打扰」关掉了，legacy 不许再按全屏静音")
    finally:
        quiet_mode.reset_shared_quiet_state()


def test_legacy_is_never_quiet_without_fullscreen(tmp_path):
    """非全屏、没手动开免打扰 ⇒ 不静音（两个方向里的另一个方向）。"""
    main, win = _legacy_window(tmp_path)
    main.set("quiet_also_on_fullscreen", True)
    try:
        quiet_mode.note_fullscreen(False)
        assert wiring.quiet_active(win) is False
    finally:
        quiet_mode.reset_shared_quiet_state()


def test_legacy_manual_quiet_still_mutes(tmp_path):
    """手动免打扰与那个键无关：legacy 照样静音（别把 bug 修成"免打扰全失效"）。"""
    main, win = _legacy_window(tmp_path)
    main.set("quiet_also_on_fullscreen", False)
    try:
        quiet_mode.shared_quiet_state().start(30)  # 与右键菜单同一条入场路径
        assert wiring.quiet_active(win) is True
    finally:
        quiet_mode.reset_shared_quiet_state()


# ================================= 2. 同一份配置真源（两个拓扑等值，不新造视图）
def test_both_topologies_read_the_same_config_value(tmp_path):
    """legacy 与 overlay 壳读到同一个值，且各自在这个键上翻面。"""
    main, legacy = _legacy_window(tmp_path)
    assert not hasattr(legacy, "_config"), (
        "legacy 的 PetWindow 没有 _config —— 判据不许再读它")
    overlay = _overlay_shaped(main, legacy.cfg)
    try:
        for also in (True, False):
            main.set("quiet_also_on_fullscreen", also)
            quiet_mode.note_fullscreen(True)
            assert wiring.quiet_active(legacy) is also
            assert wiring.quiet_active(overlay) is also, "两个拓扑必须同源"
            quiet_mode.note_fullscreen(False)
            assert wiring.quiet_active(legacy) is False
            assert wiring.quiet_active(overlay) is False
    finally:
        quiet_mode.reset_shared_quiet_state()


# ================================== 3. 真正不出声 / 真正出声（端到端，不是判据）
def test_legacy_action_sound_is_muted_by_fullscreen(tmp_path, monkeypatch):
    """legacy 装好音效后：全屏 + 键开 ⇒ 一声都不响，原因是 quiet。"""
    main, win = _legacy_window(tmp_path)
    try:
        _enable_sounds(main)
        _material(main)
        played = _record_plays(monkeypatch)
        player = wiring.install(win)              # 真接线（起播转发 + 四道闸）
        quiet_mode.note_fullscreen(True)
        assert player.on_clip_started(None, CLIP) is False
        app.processEvents()
        assert played == [], "全屏等同免打扰时动作音效必须静音"
        assert player.last_reason == "quiet"
    finally:
        quiet_mode.reset_shared_quiet_state()


def test_legacy_action_sound_plays_when_the_key_is_off(tmp_path, monkeypatch):
    """键关 + 全屏 ⇒ 照常出声（旧代码在这里静音，正是用户能看到的那一半）。"""
    main, win = _legacy_window(tmp_path)
    try:
        _enable_sounds(main)
        _material(main)
        played = _record_plays(monkeypatch)
        main.set("quiet_also_on_fullscreen", False)
        player = wiring.install(win)
        quiet_mode.note_fullscreen(True)
        assert player.on_clip_started(None, CLIP) is True
        app.processEvents()
        assert [path.name for path, _volume in played] == [f"{CLIP}.wav"], (
            "用户关了「全屏也算免打扰」，全屏时动作音效必须还在响")
        assert player.last_reason == "play"
    finally:
        quiet_mode.reset_shared_quiet_state()


def test_legacy_action_sound_plays_when_not_fullscreen(tmp_path, monkeypatch):
    """非全屏 ⇒ 照常出声（两个方向都要，只断言静音等于没测）。"""
    main, win = _legacy_window(tmp_path)
    try:
        _enable_sounds(main)
        _material(main)
        played = _record_plays(monkeypatch)
        player = wiring.install(win)
        quiet_mode.note_fullscreen(False)
        assert player.on_clip_started(None, CLIP) is True
        app.processEvents()
        assert [path.name for path, _volume in played] == [f"{CLIP}.wav"]
    finally:
        quiet_mode.reset_shared_quiet_state()
