# -*- coding: utf-8 -*-
"""10A-C3A：同一帧「直驱上屏 + 下一拍 tick」重复上报的去重契约（offscreen）。

现象（C3 合同 §1）：``_on_frame_changed`` 置 ``_frame_dirty`` 并**立即**把绘制
矩形交给脏区消费方（这一帧的上屏请求）；下一拍 ``advance`` 看到
``_frame_dirty`` 仍为真，即使矩形没变也再返回一次 ``(old, new)``，
``OverlayWindow.tick_advance`` 于是对同一块矩形再 ``update`` 一次——同一个新帧
产生两次重绘请求，第二次画的内容逐位相同（实测 paint_calls ≈ 1.96 ×
frame_rebuild）。

契约（本文件逐条钉住）：
1. 已交付直驱的那一帧，下一拍 tick 不得再报同一矩形（核心反例）；
2. 只有帧信号、没有 tick 时，请求区域覆盖当前绘制矩形；tick 之后也不得把这次
   请求「吃掉」；
3. 没有脏区消费方（未挂 overlay / 消费方已摘）时，``frameChanged`` 什么都没
   交付，待上屏状态必须留着——下一拍 ``advance`` 仍要报脏，后续挂上消费方
   也不永久丢帧；
4. 帧到达后位置变化，``set_pos`` / ``advance`` 仍上报旧+新矩形，不因去重漏报；
5. ``bind_clip`` / ``restart_clip`` / ``_invalidate_frames`` 这些**没有直驱
   通道**的置脏路径语义不变：即使没有 ``frameChanged``，第一次 ``advance``
   仍报脏；
6. 消费方已销毁（``RuntimeError``，shiboken 口径）视为**未交付**：待上屏状态
   不得被清掉，异常也不得外抛（经信号槽时那会落成 unraisable）。

纪律（AGENTS.md 时序测试）：全部同步直调，不起真实 QTimer、不 sleep；
帧信号用显式 ``emit``，脏区用真实 ``QRegion`` 记录，消费方走
``OverlayWindow.add_sprite`` 真正挂上的那条 ``_dirty_cb`` 链。
"""
from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QObject, QPointF, QRect, Qt, Signal
from PySide6.QtGui import QImage, QRegion
from PySide6.QtWidgets import QApplication

from pet.overlay_window import OverlayWindow
from pet.pet_sprite import PetSprite

app = QApplication.instance() or QApplication([])

TICK = 1 / 60


class FakeClip(QObject):
    """静态假 clip：frameCount=1，测试内手动 emit frameChanged。"""

    frameChanged = Signal(int)

    def __init__(self):
        super().__init__()
        self.frame = 0
        self.image = QImage(640, 360, QImage.Format.Format_ARGB32)
        self.image.fill(Qt.GlobalColor.transparent)

    def currentFrameNumber(self):
        return self.frame

    def currentImage(self):
        return self.image

    def frameCount(self):
        return 1

    def start(self):
        return True

    def stop(self):
        pass

    def jumpToFrame(self, _index):
        return True

    def set_playback_speed(self, speed):
        """ClipProtocol 核心成员：记下倍率，替身不改变帧交付节拍。"""
        self.playback_speed = float(speed)


class FakeLibrary:
    def __init__(self, clip):
        self._clip = clip
        self.no_mirror: set[str] = set()

    def movie(self, name, **_kw):
        return self._clip


class RecordingOverlay(OverlayWindow):
    """真实 overlay + 真实 ``_on_sprite_dirty`` 链，只把 update 请求逐次记下来。

    不转调 ``super().update()``：本文件只考「产生了几个重绘请求」，不调度真实
    绘制（避免未处理 paint 事件跟后续用例互相干扰）。
    """

    def __init__(self):
        super().__init__()
        self.updates: list[QRegion] = []

    def update(self, *args):  # noqa: D102 - 测试替身
        region = QRegion()
        for arg in args:
            if isinstance(arg, QRegion):
                region |= arg
            elif isinstance(arg, QRect):
                region |= QRegion(arg)
        self.updates.append(region)

    def reset(self):
        self.updates = []

    def union(self) -> QRegion:
        out = QRegion()
        for region in self.updates:
            out |= region
        return out


def _make_sprite(pos=QPointF(100, 100), scale=0.5):
    clip = FakeClip()
    sprite = PetSprite(FakeLibrary(clip), pos=pos, scale=scale)
    sprite.bind_clip("idle")
    return sprite, clip


def _covers(region: QRegion, rect: QRect) -> bool:
    return QRegion(rect).subtracted(region).isEmpty()


def _attached_overlay(pos=QPointF(100, 100)):
    """挂好消费方并消费掉 ``bind_clip`` 的首帧脏标记（基线 = 0 个请求）。"""
    overlay = RecordingOverlay()
    sprite, clip = _make_sprite(pos=pos)
    overlay.add_sprite(sprite)
    overlay._on_tick(dt=TICK)
    overlay.reset()
    return overlay, sprite, clip


# ---------------------------------------------------------------- 1. 核心反例
def test_frame_then_same_rect_tick_requests_paint_once():
    """核心反例：一次 frameChanged + 一次同位置 advance → 消费方只收到一次请求。

    改前是两次（直驱一次 + 下一拍 ``_frame_dirty`` 又一次，画的内容逐位相同）。
    """
    overlay, sprite, clip = _attached_overlay()

    clip.frame = 1
    clip.frameChanged.emit(1)
    assert len(overlay.updates) == 1, (
        f"帧到达必须直驱一次重绘，实际 {len(overlay.updates)} 次")
    assert _covers(overlay.updates[0], sprite.paint_bounds())

    overlay._on_tick(dt=TICK)

    assert len(overlay.updates) == 1, (
        "同一帧的下一拍 tick 不得对同一矩形重复上报重绘："
        f"实际 {len(overlay.updates)} 次（{overlay.updates}）")


def test_repeated_empty_ticks_do_not_multiply_paint_requests():
    """多次空 tick 也不得把一帧放大成多次重绘请求。"""
    overlay, sprite, clip = _attached_overlay()

    clip.frame = 1
    clip.frameChanged.emit(1)
    for _ in range(4):
        overlay._on_tick(dt=TICK)

    assert len(overlay.updates) == 1, (
        f"4 次空 tick 之后累计请求应仍为 1 次，实际 {len(overlay.updates)} 次")


# ------------------------------------------------------- 2. 帧仍会上屏（不得吞掉）
def test_frame_changed_alone_paints_and_survives_next_tick():
    """只有帧信号、没有 tick：请求覆盖绘制矩形；tick 之后也不得把它吃掉。"""
    overlay, sprite, clip = _attached_overlay()
    rect = sprite.paint_bounds()

    clip.frame = 1
    clip.frameChanged.emit(1)
    assert len(overlay.updates) >= 1, "帧到达必须产生重绘请求"
    assert _covers(overlay.updates[-1], rect), (
        f"直驱请求区域未覆盖绘制矩形 {rect}：{overlay.updates[-1]}")
    direct = overlay.updates[-1]

    overlay._on_tick(dt=TICK)

    assert _covers(overlay.union(), sprite.paint_bounds()), (
        "tick 之后累计请求不再覆盖绘制矩形")
    assert _covers(overlay.updates[0], sprite.paint_bounds()) or _covers(
        direct, sprite.paint_bounds()), "已交付的直驱请求不得被后续 tick 撤销"


# ------------------------------------------------------------- 3. 无消费方补画
def test_no_consumer_keeps_frame_pending_until_consumer_appears():
    """未挂消费方：frameChanged 未交付 → 下一拍 advance 仍报脏（补画）。"""
    sprite, clip = _make_sprite()
    assert sprite._dirty_cb is None, "前提：这只 sprite 没有脏区消费方"
    sprite.advance(0.0)                       # 消费 bind_clip 的首帧标记
    assert sprite.advance(0.0) is None, "前提：静止且无待上屏帧时 advance 返回 None"

    clip.frame = 1
    clip.frameChanged.emit(1)                 # 没有消费方：什么都没交付

    changed = sprite.advance(0.0)
    assert changed is not None, (
        "没有消费方时 frameChanged 未交付任何请求，下一拍必须补报脏矩形")
    assert changed[0] == changed[1]


def test_frame_pending_without_consumer_paints_after_attach():
    """补画路径闭环：之后挂上消费方仍能得到这一帧的重绘请求（不永久丢帧）。"""
    sprite, clip = _make_sprite()
    sprite.advance(0.0)

    clip.frame = 1
    clip.frameChanged.emit(1)                 # 未挂消费方
    assert sprite._frame_dirty is True, "未交付的帧必须保持待上屏"

    overlay = RecordingOverlay()
    overlay.add_sprite(sprite)
    overlay.reset()
    overlay._on_tick(dt=TICK)

    assert len(overlay.updates) >= 1, "挂上消费方后的第一次 tick 必须把待上屏帧报出去"
    assert _covers(overlay.union(), sprite.paint_bounds())


# ------------------------------------------------------------------ 4. 位移照旧
def test_set_pos_after_frame_still_reports_old_and_new():
    """帧到达后位移：set_pos 仍上报旧+新矩形（去重不得吃掉位移上报）。"""
    overlay, sprite, clip = _attached_overlay()

    clip.frame = 1
    clip.frameChanged.emit(1)
    overlay.reset()

    old_rect = sprite.paint_bounds()
    sprite.set_pos(sprite.pos + QPointF(70, 0))
    new_rect = sprite.paint_bounds()
    assert new_rect != old_rect, "前提：位移让绘制矩形变化"

    assert len(overlay.updates) == 1, f"位移必须上报一次，实际 {len(overlay.updates)}"
    assert _covers(overlay.updates[0], old_rect), "旧矩形未上报（会留残影）"
    assert _covers(overlay.updates[0], new_rect), "新矩形未上报"


def test_advance_after_frame_with_motion_reports_old_and_new():
    """帧到达后由 advance 积分出位移：返回旧+新矩形，不因去重漏报。"""
    overlay, sprite, clip = _attached_overlay()

    clip.frame = 1
    clip.frameChanged.emit(1)
    overlay.reset()

    sprite.set_velocity(QPointF(600, 0))
    old_rect = sprite.paint_bounds()
    overlay._on_tick(dt=TICK)                 # advance 积分 + tick_advance 上报

    new_rect = sprite.paint_bounds()
    assert new_rect != old_rect, "前提：velocity 积分确实移动了 sprite"
    # 位移的直驱上报（set_pos）与 tick 上报各自可能各来一次——本用例只考
    # 「去重不得让旧/新矩形漏报」，不把手数钉在 1（那是另一条路径的历史行为）。
    assert len(overlay.updates) >= 1, "位移必须上报脏区"
    assert _covers(overlay.union(), old_rect), "旧矩形未上报（会留残影）"
    assert _covers(overlay.union(), new_rect), "新矩形未上报"


# ------------------------------------------------- 5. 非直驱置脏路径（语义不变）
def test_bind_clip_still_dirty_without_frame_changed():
    """bind_clip 没有直驱通道：没有 frameChanged 时第一次 advance 仍报脏。"""
    overlay = RecordingOverlay()
    sprite, _clip = _make_sprite()
    overlay.add_sprite(sprite)
    overlay._on_tick(dt=TICK)                 # 消费首帧
    overlay.reset()

    assert sprite.bind_clip("walk") is True
    overlay.reset()
    overlay._on_tick(dt=TICK)
    assert len(overlay.updates) == 1, (
        f"bind_clip 置脏后第一次 advance 必须报脏，实际 {len(overlay.updates)} 次")


def test_restart_clip_still_dirty_without_frame_changed():
    """restart_clip（圈末续圈）同样没有直驱通道：第一次 advance 仍报脏。"""
    overlay, sprite, _clip = _attached_overlay()

    assert sprite.restart_clip() is True
    overlay.reset()
    overlay._on_tick(dt=TICK)
    assert len(overlay.updates) == 1, (
        f"restart_clip 置脏后第一次 advance 必须报脏，实际 {len(overlay.updates)} 次")


def test_invalidate_frames_still_dirty_without_frame_changed():
    """_invalidate_frames（scale/dpr 作废）同样要靠 tick 上屏。"""
    overlay, sprite, _clip = _attached_overlay()

    sprite._invalidate_frames()
    assert sprite._frame_dirty is True
    overlay.reset()
    overlay._on_tick(dt=TICK)
    assert len(overlay.updates) == 1, (
        f"_invalidate_frames 置脏后第一次 advance 必须报脏，实际 {len(overlay.updates)} 次")


# ------------------------------------------------------------------ 6. 死消费方
def test_dead_consumer_treated_as_undelivered():
    """消费方抛 RuntimeError（已销毁口径）= 未交付：待上屏状态不清、异常不外抛。"""
    sprite, clip = _make_sprite()
    calls = []

    def dead_consumer(old, new):
        calls.append((old, new))
        raise RuntimeError(
            "libshiboken: Internal C++ object (OverlayWindow) already deleted.")

    sprite._dirty_cb = dead_consumer
    sprite.advance(0.0)                       # 消费 bind_clip 的首帧标记
    calls.clear()

    clip.frame = 1
    sprite._on_frame_changed(1)               # 直调：异常若外抛本用例立刻失败
    assert len(calls) == 1, "前提：直驱通道确实尝试交付了一次"
    assert sprite._frame_dirty is True, (
        "死消费方 = 未交付，待上屏状态不得被清掉")

    changed = sprite.advance(0.0)
    assert changed is not None, "未交付的帧必须留给下一拍补画"


def test_dead_consumer_via_signal_does_not_raise_or_clear_pending():
    """经真实信号链（frameChanged → 槽）走死消费方：不抛、不清待上屏状态。"""
    sprite, clip = _make_sprite()
    seen = []

    def dead_consumer(old, new):
        seen.append((old, new))
        raise RuntimeError("libshiboken: Internal C++ object already deleted.")

    sprite._dirty_cb = dead_consumer
    sprite.advance(0.0)
    seen.clear()

    clip.frame = 1
    clip.frameChanged.emit(1)                 # 槽内异常会落成 unraisable → 用例判败

    assert len(seen) == 1
    assert sprite._frame_dirty is True
    assert sprite.advance(0.0) is not None
