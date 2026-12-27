# -*- coding: utf-8 -*-
"""legacy 单窗（含直播捕获）拓扑的动作音效接线（4.5.0 收口 D 表 #344a）。

**遗留从哪来**：第一波 ``fix-344-sound`` 把 legacy 的动作音效判成「本版不修」，理由是
「起播缝挂在 sprite/行为控制器上，legacy 不构造 ``PetSprite``」，设置页因此把开关与音量
两行如实置灰。独立审查（Astra）指出这条理由不够硬：``PetWindow._switch`` 就是起播点，
而 ``action_sound_wiring.install(host)``／``clip_started(host, sprite, name)`` 本就支持
``sprite=None``（走 ``_main_config`` 退化读 ``cfg``），缺的只是接线，不是能力。

**本文件钉住的语义**（两个拓扑同一份 ``decide``，不抄第二份判据）：

1. 切换动作真的起播 → 出声一次（``_switch`` 返回 True 那一支）；
2. 开关关 → **零**播放、**零**索引扫描（默认关的机器不付磁盘开销）；
3. 免打扰 → 零播放，原因 ``quiet``（与 overlay 同一份 ``window_alerts.quiet_suppressed``）；
4. 同一段动作 8 秒冷却、跨段最小间隔 0.35 秒（``decide`` 的常量，与 overlay 逐位相同）；
5. 启动被拒（``movie.start() is False``）的那一次**不出声**——与
   ``PetSprite.bind_clip`` 的「被拒的换绑不许出声」同一条纪律，否则真起播那次反被
   冷却吃掉；
6. 点击/碰撞反馈刚响过（0.3 秒保护窗）→ 让路。legacy 没有 ``SpriteSoundPlayer``
   （点击音直接走 ``click_sound.play_sound``），所以保护窗读的是 ``PetWindow`` 自己
   在**提交**反馈音时盖的 ``last_feedback_sound_at``——与 overlay 在提交时盖
   ``_last_play`` 是同一口径。

**为什么用真窗口**：窗口替身测不出 ``_switch`` 的起播分支与 ``_switch_fallback`` 的区别；
本文件用 ``tests/pet_window_fakes`` 的真 ``PetWindow`` + 真 clip 替身，接线走生产的
``pet/services/window_wiring.wire_window``（只替身 ``PetInstance``，那是纯回调宿主）。

纪律：offscreen；播放出口（winmm / QtMultimedia）是 OS 边界，用替身。
"""
from __future__ import annotations

import os
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

from pet import catalog, click_sound, quiet_mode
from pet import window as window_mod
from pet.config import Config
from pet.window import PetWindow
from tests.pet_window_fakes import FakeLibrary, make_pet_window
from tests.test_action_sound import _wav

app = QApplication.instance() or QApplication([])

CLIP = "写代码"
CLICK = catalog.CLICKS[0]


# --------------------------------------------------------------------- 生产接线
class _Shell:
    """宽松外壳替身：``wire_window`` 只 ``shell.<name>`` 取回调（可调用即可）。"""

    island = None

    def __init__(self, channel=None):
        self._channel = channel

    def __getattr__(self, name):
        if name == "audio_channel":
            return lambda: self._channel
        return lambda *a, **k: None


class _Instance:
    """``PetInstance`` 的接线面：``wire_window`` 对它只读属性、只调 ``_slot_wrap``。"""

    enable_chat = True
    chat_build_capable = True
    slot_id = 0

    def __init__(self, shell=None):
        self.shell = shell or _Shell()

    def _slot_wrap(self, fn):
        return fn

    def __getattr__(self, name):
        return lambda *a, **k: None


def _wire(win, shell=None):
    """生产接线：``services/window_wiring.wire_window``（窗口是真的）。"""
    from pet.services.window_wiring import wire_window

    wire_window(_Instance(shell), win, restore_fun_windows=lambda *a, **k: None)


def _record_plays(monkeypatch):
    """动作音效出口替身：``action_sound._default_play`` 走 ``click_sound.play_sound``。"""
    played: list[Path] = []

    def fake_play(path, volume=1.0):
        played.append(Path(path))
        return True

    monkeypatch.setattr(click_sound, "play_sound", fake_play)
    return played


def _record_click_plays(monkeypatch):
    """点击音出口替身：``window.py`` 顶层 ``from .click_sound import play_sound``。"""
    played: list[Path] = []

    def fake_play(path, volume=1.0):
        played.append(Path(path))
        return True

    monkeypatch.setattr(window_mod, "play_sound", fake_play)
    return played


def _material(cfg: Config, clip: str = CLIP) -> Path:
    """自定义覆盖目录里的素材：``<配置目录>/sounds/actions/<动画名>.wav``。"""
    return _wav(cfg.dir / "sounds" / "actions" / f"{clip}.wav")


def _enable(cfg: Config) -> None:
    cfg.set("action_sound_enabled", True)
    cfg.set("action_sound_volume", 0.7)


def _window(tmp_path, *, cfg=None, lib=None) -> PetWindow:
    if lib is not None:
        return PetWindow(lib, cfg)
    return make_pet_window(tmp_path, config=cfg)


# ===================================================== 1. 真的起播就出声一次
def test_switching_an_animation_plays_the_action_sound_once(tmp_path, monkeypatch):
    """legacy 切换动作 → 该动作的音效响一次（overlay 的对应语义：起播即问一句话）。"""
    cfg = Config(base=tmp_path)
    _material(cfg)
    _enable(cfg)
    played = _record_plays(monkeypatch)
    win = _window(tmp_path, cfg=cfg)
    try:
        _wire(win)
        assert win._switch(CLIP) is True
        app.processEvents()
        assert [p.name for p in played] == [f"{CLIP}.wav"], (
            "legacy 起播了一次动作，必须响且只响一次")
    finally:
        win.close()
        app.processEvents()


def test_switch_while_the_switch_is_off_plays_nothing_and_scans_nothing(tmp_path, monkeypatch):
    """开关关着 ⇒ 零播放、零索引扫描（默认关的机器一次 stat 都不付）。"""
    from pet import action_sound_wiring as wiring
    from pet.action_sound import SoundIndex

    cfg = Config(base=tmp_path)
    _material(cfg)
    cfg.set("action_sound_enabled", False)
    scans: list[tuple] = []
    monkeypatch.setattr(wiring, "load_sound_index",
                        lambda *a, **k: (scans.append(a), SoundIndex())[1])
    played = _record_plays(monkeypatch)
    win = _window(tmp_path, cfg=cfg)
    try:
        _wire(win)
        assert win._switch(CLIP) is True
        app.processEvents()
        assert played == [], "开关关着不许出声"
        assert scans == [], "开关关着连素材目录都不许扫"
    finally:
        win.close()
        app.processEvents()


def test_enabled_without_material_is_silent_and_keeps_the_diagnosis(tmp_path, monkeypatch):
    """开关开着但一段素材都没有 ⇒ 一声不响，且空态原因如实留到诊断面（不是崩）。"""
    cfg = Config(base=tmp_path)
    _enable(cfg)
    played = _record_plays(monkeypatch)
    win = _window(tmp_path, cfg=cfg)
    try:
        _wire(win)
        assert win._switch(CLIP) is True
        app.processEvents()
        assert played == [], "没有素材就没有可播的对象"
        assert win._action_sound.last_reason == "no-material"
        status = win._action_sound.status()
        assert status["count"] == 0
        assert status["problems"], "空态原因必须留在诊断面（否则用户只能猜）"
    finally:
        win.close()
        app.processEvents()


# ============================================================ 2. 免打扰 / 通道忙
def test_quiet_blocks_the_switch_sound(tmp_path, monkeypatch):
    """免打扰（手动或全屏等效）⇒ 零播放，原因 ``quiet``（与 overlay 同一判据）。"""
    cfg = Config(base=tmp_path)
    _material(cfg)
    _enable(cfg)
    played = _record_plays(monkeypatch)
    win = _window(tmp_path, cfg=cfg)
    try:
        _wire(win)
        quiet_mode.shared_quiet_state().start(30)
        assert win._switch(CLIP) is True
        app.processEvents()
        assert played == [], "免打扰期间动作音效必须静音"
        assert win._action_sound.last_reason == "quiet"
    finally:
        quiet_mode.reset_shared_quiet_state()
        win.close()
        app.processEvents()


def test_speech_channel_busy_blocks_the_switch_sound(tmp_path, monkeypatch):
    """语音通道在念 ⇒ 让路（读的是 ``window_wiring`` 注入的同一条通道桥）。"""

    class _Channel:
        channel_idle = False

    cfg = Config(base=tmp_path)
    _material(cfg)
    _enable(cfg)
    played = _record_plays(monkeypatch)
    win = _window(tmp_path, cfg=cfg)
    try:
        _wire(win, _Shell(_Channel()))
        assert win._switch(CLIP) is True
        app.processEvents()
        assert played == [], "语音正在念时动作音效不许叠上去"
        assert win._action_sound.last_reason == "speech"
    finally:
        win.close()
        app.processEvents()


# ================================================= 3. 节流语义与 overlay 逐位相同
def test_the_eight_second_clip_cooldown_matches_overlay(tmp_path, monkeypatch):
    """同一段动作 8 秒冷却：第二次立刻被挡、差 0.01 秒仍挡、越过 8 秒再响。"""
    from pet.action_sound import CLIP_COOLDOWN_S

    cfg = Config(base=tmp_path)
    _material(cfg)
    _enable(cfg)
    played = _record_plays(monkeypatch)
    win = _window(tmp_path, cfg=cfg)
    try:
        _wire(win)
        player = win._action_sound
        clock = [1000.0]
        player._clock = lambda: clock[0]

        assert win._switch(CLIP) is True
        app.processEvents()
        assert len(played) == 1

        clock[0] += 0.4                      # 越过 0.35 秒最小间隔，仍在 8 秒冷却里
        assert win._switch(CLIP) is True
        app.processEvents()
        assert len(played) == 1, "同一段动作在冷却期内不许重复响"
        assert player.last_reason == "clip-cooldown"

        clock[0] += CLIP_COOLDOWN_S - 0.4 - 0.01
        assert win._switch(CLIP) is True
        app.processEvents()
        assert len(played) == 1, "差 0.01 秒仍在冷却里"

        clock[0] += 0.02
        assert win._switch(CLIP) is True
        app.processEvents()
        assert len(played) == 2, "冷却走完，同一段动作必须能再响"
    finally:
        win.close()
        app.processEvents()


def test_min_gap_between_two_different_clips_matches_overlay(tmp_path, monkeypatch):
    """两段不同动作之间仍有 0.35 秒最小间隔（``MIN_GAP_S``，与 overlay 同一个常量）。"""
    cfg = Config(base=tmp_path)
    _material(cfg, CLIP)
    _material(cfg, CLICK)
    _enable(cfg)
    played = _record_plays(monkeypatch)
    win = _window(tmp_path, cfg=cfg)
    try:
        _wire(win)
        player = win._action_sound
        clock = [2000.0]
        player._clock = lambda: clock[0]

        assert win._switch(CLIP) is True
        app.processEvents()
        assert [p.name for p in played] == [f"{CLIP}.wav"]

        assert win._switch(CLICK) is True
        app.processEvents()
        assert len(played) == 1, "两段动作之间必须留最小间隔"
        assert player.last_reason == "min-gap"

        clock[0] += 1.0
        assert win._switch(CLICK) is True
        app.processEvents()
        assert [p.name for p in played] == [f"{CLIP}.wav", f"{CLICK}.wav"]
    finally:
        win.close()
        app.processEvents()


# ============================================== 4. 被拒的起播不许出声 / 不许吃冷却
def test_a_rejected_start_does_not_sound(tmp_path, monkeypatch):
    """``movie.start() is False`` 的那一次不算起播（不然真起播那次被冷却吃掉）。"""
    from tests.test_switch_start_failure_window import FakeLibrary as FailingLibrary

    cfg = Config(base=tmp_path)
    _material(cfg)
    _enable(cfg)
    played = _record_plays(monkeypatch)
    lib = FailingLibrary(failing={CLIP})
    win = _window(tmp_path, cfg=cfg, lib=lib)
    try:
        _wire(win)
        assert win._switch(CLIP) is False, "目标动画被拒（回退上一动画）"
        app.processEvents()
        assert played == [], "启动被拒的那一次不许出声"

        lib.set_failing(CLIP, False)
        win._on_switch_retry_timeout()
        app.processEvents()
        assert [p.name for p in played] == [f"{CLIP}.wav"], (
            "被拒那次不许吃掉额度：真起播那次必须响")
    finally:
        win.close()
        app.processEvents()


# ================================== 5. 点击反馈保护窗（legacy 的提交点，与 overlay 同口径）
def test_click_feedback_guard_uses_the_legacy_commit_point(tmp_path, monkeypatch):
    """点击音刚提交 ⇒ 切换动作的动作音效让路（语义同 overlay 的 ``_last_play``）。"""
    cfg = Config(base=tmp_path)
    _material(cfg)
    _enable(cfg)
    _wav(cfg.dir / "sounds" / "click.wav")   # 生产默认音源包解析的就是这一处
    played = _record_plays(monkeypatch)
    click_played = _record_click_plays(monkeypatch)
    win = _window(tmp_path, cfg=cfg)
    try:
        _wire(win)
        win._schedule_click_sound()          # 与 `_on_click` 同一个提交点
        assert win._switch(CLIP) is True
        app.processEvents()
        assert click_played, "点击反馈音真的响了（否则这条用例测的是空气）"
        assert played == [], "点击音刚响过，动作音效必须让路"
        assert win._action_sound.last_reason == "click"
    finally:
        win.close()
        app.processEvents()


def test_the_guard_reads_the_legacy_window_not_a_second_config_view(tmp_path):
    """判据读的是窗口自己记的反馈时刻，不是"再抄一份配置视图"。"""
    from pet import action_sound_wiring as wiring

    cfg = Config(base=tmp_path)
    win = _window(tmp_path, cfg=cfg)
    try:
        assert not hasattr(win, "_config"), "legacy 的 PetWindow 没有 _config"
        assert win.last_feedback_sound_at is None, "还没响过点击反馈 = 不占用"
        assert wiring.click_sound_recent(win) is False
        win.last_feedback_sound_at = 1.0e9        # 刚刚（clock 单调）
        assert wiring.click_sound_recent(win) is True
    finally:
        win.close()
        app.processEvents()


def test_library_without_the_clip_is_not_a_start(tmp_path, monkeypatch):
    """目标动画不在素材库 ⇒ 直接判失败返回，绝不通知起播（旧守卫照旧生效）。"""
    cfg = Config(base=tmp_path)
    _material(cfg, "不存在的动作")
    _enable(cfg)
    played = _record_plays(monkeypatch)
    win = _window(tmp_path, cfg=cfg, lib=FakeLibrary())
    try:
        _wire(win)
        assert win._switch("不存在的动作") is False
        app.processEvents()
        assert played == []
    finally:
        win.close()
        app.processEvents()
