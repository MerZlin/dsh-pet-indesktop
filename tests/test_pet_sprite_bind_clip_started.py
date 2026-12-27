# -*- coding: utf-8 -*-
"""``bind_clip`` 只对**真的被接受**的那次播放报「起播」。

动作专属音效（issue #344）与它的 8 秒逐动作冷却都挂在
``PetSprite._notify_clip_started`` 上。早先 ``bind_clip`` 一拿到 clip 就通知，
而 ``clip.start()`` 的接受结果要到后面才知道 ⇒ 素材在、播放被拒的那一次
（帧序列空素材目录、ffmpeg reader 起不来）会**白响一声**，还把该动作的冷却
吃掉——紧接着真正播出来的那次一声不响（"因为一次没响，所以 8 秒不许响"）。

本文件守三条：

1. 被拒的起播一次也不许通知；
2. 被拒不消耗冷却（真实 ``ActionSoundPlayer`` + 真实 ``BehaviorController``
   接线，用真实事件循环泵掉 ``QTimer.singleShot(0)`` 的提交窗口）；
3. 正常路径的时序没变：通知仍然发生在**实际首帧被画上屏之前**（单调时钟，
   不 sleep 赌时序）。
"""
from __future__ import annotations

import os
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QObject, QPointF, Signal
from PySide6.QtGui import QImage, QPainter, QPixmap
from PySide6.QtWidgets import QApplication

from pet.pet_sprite import PetSprite

app = QApplication.instance() or QApplication([])

WALK = "walk"
FRAME_COLOUR = 0xFF336699


class _Clip(QObject):
    """接口对齐 WebMClip/FrameSeqClip 的假 clip（纯 QImage，不碰 ffmpeg）。"""

    frameChanged = Signal(int)
    finished = Signal()

    def __init__(self, *, accepted: bool = True, frame_on_start: bool = False):
        super().__init__()
        self.accepted = accepted
        self.frame_on_start = frame_on_start
        self.frame = 0
        self.start_calls = 0
        self.image = QImage(64, 36, QImage.Format.Format_ARGB32)
        self.image.fill(FRAME_COLOUR)

    def currentFrameNumber(self):
        return self.frame

    def currentImage(self):
        return self.image

    def frameCount(self):
        return 2

    def duration(self):
        return 1.0

    def start(self):
        self.start_calls += 1
        if not self.accepted:
            return False
        if self.frame_on_start:
            # 帧 0 已在显示槽（FrameSeqClip 的预热 / 上一圈停在帧 0 路径）：
            # start() 内部同步补发一次 frameChanged。
            self.frameChanged.emit(0)
        return True

    def stop(self):
        pass

    def jumpToFrame(self, _index):
        return True

    def set_playback_speed(self, _speed):
        pass


class _Library:
    def __init__(self, clip):
        self.clip = clip
        self.no_mirror: set[str] = set()

    def movie(self, _name, **_kw):
        return self.clip


def _make_sprite(clip) -> PetSprite:
    return PetSprite(_Library(clip), pos=QPointF(0, 0), scale=1.0)


class _FakeClock:
    def __init__(self, now: float = 100.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


# ------------------------------------------------------------ 1) 被拒 = 不通知
def test_rejected_start_never_reports_clip_started():
    """``start()`` 明说"不播"的那一次，起播通知一次也不许发。"""
    clip = _Clip(accepted=False)
    sprite = _make_sprite(clip)
    seen: list[str] = []
    sprite._clip_started_cb = lambda _s, name: seen.append(name)

    assert sprite.bind_clip(WALK) is False, "前提：这次 start() 被拒"
    assert seen == [], "起播被拒不该转发「起播」（音效与 8 秒冷却都挂着这条通知）"


def test_accepted_start_still_reports_exactly_once():
    """反向守卫：修法不许把正常路径的这一次通知也削掉。"""
    clip = _Clip(accepted=True)
    sprite = _make_sprite(clip)
    seen: list[str] = []
    sprite._clip_started_cb = lambda _s, name: seen.append(name)

    assert sprite.bind_clip(WALK) is True
    assert seen == [WALK]
    assert clip.start_calls == 1                       # 也不许重试/多启一次

    seen.clear()
    sprite.restart_clip()                              # 圈内续播不是新起播
    assert seen == []


# ------------------------------------------------- 2) 被拒不吃动作音效的冷却
def test_rejected_start_does_not_eat_the_action_sound_cooldown(tmp_path):
    """被拒的那次既不出声、也不占额度：紧接着真起播的那次必须响。

    走**产品里的同一条接线**：``BehaviorController.on_clip_started`` ← 壳注入
    ← ``ActionSoundPlayer.on_clip_started``；提交走 ``QTimer.singleShot(0, ...)``，
    所以要用真实事件循环泵一次提交窗口（不是 sleep）。
    """
    from PySide6.QtCore import QRect

    from pet import action_sound as a
    from pet.sprite_behavior import BehaviorController
    from tests.test_action_sound import _pack_dir, _wav

    clip_name = "涮火锅"
    pack = _pack_dir(tmp_path)
    wav = _wav(pack / "sounds" / f"{clip_name}.wav")
    played: list[tuple[object, float]] = []
    player = a.ActionSoundPlayer(
        config={"action_sound_enabled": True, "action_sound_volume": 0.7},
        index_for=lambda _sprite=None: a.load_sound_index(pack),
        play=lambda path, volume: (played.append((path, volume)) or True),
        clock=_FakeClock())
    controller = BehaviorController(QRect(0, 0, 800, 600))
    controller.on_clip_started = player.on_clip_started     # 壳的同一条接线

    clip = _Clip(accepted=False)
    sprite = _make_sprite(clip)
    controller._ensure_hooks(sprite)

    assert sprite.bind_clip(clip_name) is False
    app.processEvents()                                    # 泵掉提交窗口
    assert played == [], "起播被拒却响了：素材在、播放器起不来时白响一声"

    clip.accepted = True
    assert sprite.bind_clip(clip_name) is True
    app.processEvents()
    assert played == [(wav, pytest.approx(0.7))], (
        "被拒的那一次吃掉了 8 秒冷却：真正起播的这次一声不响")


def test_normal_play_still_respects_the_cooldown(tmp_path):
    """反向守卫：冷却本身不许被这次修法改松（真起播两次只响一声）。"""
    from PySide6.QtCore import QRect

    from pet import action_sound as a
    from pet.sprite_behavior import BehaviorController
    from tests.test_action_sound import _pack_dir, _wav

    clip_name = "涮火锅"
    pack = _pack_dir(tmp_path)
    wav = _wav(pack / "sounds" / f"{clip_name}.wav")
    played: list[tuple[object, float]] = []
    clock = _FakeClock()
    player = a.ActionSoundPlayer(
        config={"action_sound_enabled": True, "action_sound_volume": 0.7},
        index_for=lambda _sprite=None: a.load_sound_index(pack),
        play=lambda path, volume: (played.append((path, volume)) or True),
        clock=clock)
    controller = BehaviorController(QRect(0, 0, 800, 600))
    controller.on_clip_started = player.on_clip_started

    clip = _Clip(accepted=True)
    sprite = _make_sprite(clip)
    controller._ensure_hooks(sprite)

    assert sprite.bind_clip(clip_name) is True
    app.processEvents()
    assert sprite.bind_clip(clip_name) is True             # 冷却期内重绑
    app.processEvents()
    assert played == [(wav, pytest.approx(0.7))]

    clock.now += a.CLIP_COOLDOWN_S + 0.01
    assert sprite.bind_clip(clip_name) is True
    app.processEvents()
    assert len(played) == 2, "冷却过期后必须能再响"


# ------------------------------------------------------------ 3) 正常路径时序
def test_notice_still_precedes_the_first_painted_frame():
    """通知仍在**首帧真正上屏**之前（单调时钟；这里不赌 sleep，全是同步调用）。

    ``start()`` 可以在内部同步补发 ``frameChanged(0)``（FrameSeqClip 的
    预热/上一圈停在帧 0 路径），但那只是"帧进显示槽"，真正画到屏上是下一拍
    ``paint``。音效要跟动画同时出现，所以判据是通知早于**绘制**，而不是早于
    ``frameChanged``。
    """
    clip = _Clip(accepted=True, frame_on_start=True)
    sprite = _make_sprite(clip)
    marks: dict[str, float] = {}

    sprite._clip_started_cb = lambda _s, _name: marks.setdefault(
        "notify", time.monotonic())
    assert sprite.bind_clip(WALK) is True
    assert "notify" in marks, "正常起播必须报一次"

    canvas = QPixmap(64, 36)
    canvas.fill(0)
    painter = QPainter(canvas)
    try:
        sprite.paint(painter)                              # 首帧真正画上去
        marks["paint"] = time.monotonic()
    finally:
        painter.end()

    drawn = canvas.toImage().pixelColor(4, 4)
    assert drawn.alpha() == 255, "前提：这一拍真的画出了一帧（不是空白）"
    assert marks["notify"] <= marks["paint"], (
        "起播通知落到了首帧绘制之后：音效会比动画晚出现")
