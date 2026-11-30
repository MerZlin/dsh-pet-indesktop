# -*- coding: utf-8 -*-
"""C3B：移动拍「set_pos 直报 + tick_advance 再报」合并为一次的重绘去重契约。

现象（C3B 合同 §1）：``PetSprite.advance`` 内部经 ``self.set_pos(...)`` 改位置
（''拖拽弹簧 / velocity 积分 / 钳制''），``set_pos`` 末尾会 ``_notify_dirty``
直驱一次 update；``advance`` 又把 ``(old, new)`` 返回给
``OverlayWindow.tick_advance``，后者对同一对矩形再 update 一次。同一拍位移因此
产生两次重绘请求，两次区域相同（第二次画的内容逐位相同）。

契约（本文件逐条钉住，对应合同 §4 的 7 条）：

1. **核心反例**：挂真实 overlay 脏区记录器、sprite 有 velocity，一次
   ``overlay._on_tick(dt)`` 后消费方只收到**一次** update（改前是两次且区域相同）；
2. **外部 set_pos 仍直报**：不在 advance 调用栈内的 ``set_pos`` 立即上报一次
   （抑制只覆盖 advance 内部，绝不能变成全局抑制）；
3. **旧位置仍被清除**：移动拍上报的区域覆盖旧矩形与新矩形的并集，不留拖尾；
4. **位置监听仍触发**：``add_position_listener`` 的回调在移动拍仍被调用一次，
   且 ``advance`` 返回值 ``(旧矩形, 新矩形)`` 语义不变；
5. **静止空拍**：无位移、无新帧时 ``advance`` 返回 None，且不产生 update；
6. **异常复位**：advance 内部抛异常时抑制状态必须复位（用 try/finally），
   恢复后外部 ``set_pos`` 仍即时直报；
7. **弹簧亚像素**：``_spring_active`` 期间整数矩形未变也必须上报一次
   （不能因抑制丢掉亚像素位移；绘制落点是 float pos）。

纪律（AGENTS.md 时序测试）：全部同步直调，不起真实 QTimer、不 sleep；
帧信号用显式 ``emit``；脏区用真实 ``QRegion`` 逐次记录。
"""
from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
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
    """真实 overlay + 真实 ``_on_sprite_dirty`` 链，只逐次记录 update 请求。"""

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


def _attached_overlay(pos=QPointF(100, 100)):
    """挂好真实脏区消费方，并消费掉 ``bind_clip`` 的首帧脏标记（基线 = 0 请求）。"""
    overlay = RecordingOverlay()
    sprite, clip = _make_sprite(pos=pos)
    overlay.add_sprite(sprite)
    overlay._on_tick(dt=TICK)
    overlay.reset()
    return overlay, sprite, clip


def _covers(region: QRegion, rect: QRect) -> bool:
    return QRegion(rect).subtracted(region).isEmpty()


# ---------------------------------------------------------------- 1. 核心反例
def test_moving_tick_requests_paint_once():
    """核心反例：有 velocity 的一拍 tick 只能产生一次 update（改前是两次）。

    改前两次的区域完全相同：一次来自 ``advance`` 内部 ``set_pos`` 的直报，
    另一次来自 ``tick_advance`` 拿 ``advance`` 返回值再报。
    """
    overlay, sprite, clip = _attached_overlay()
    sprite.velocity = QPointF(600, 0)          # 600px/s × 1/60 = 10px

    old_rect = sprite.paint_bounds()
    overlay._on_tick(dt=TICK)

    new_rect = sprite.paint_bounds()
    assert new_rect != old_rect, "前提：这一拍确实移动了 sprite"
    assert len(overlay.updates) == 1, (
        "移动拍只应上报一次重绘请求，"
        f"实际 {len(overlay.updates)} 次（{overlay.updates}）")


def test_multiple_moving_ticks_keep_one_request_each():
    """连续 4 个移动拍：每拍一次，不累积成两倍。"""
    overlay, sprite, clip = _attached_overlay()
    sprite.velocity = QPointF(600, 0)

    for _ in range(4):
        overlay._on_tick(dt=TICK)

    assert len(overlay.updates) == 4, (
        f"4 个移动拍应产生 4 次请求，实际 {len(overlay.updates)} 次")


# --------------------------------------------------- 2. 外部 set_pos 仍直报
def test_external_set_pos_still_reports_immediately():
    """不在 advance 调用栈内的 set_pos 必须立即直报（不是全局抑制）。"""
    overlay, sprite, clip = _attached_overlay()

    old_rect = sprite.paint_bounds()
    sprite.set_pos(sprite.pos + QPointF(50, 0))     # 拖拽/物理控制器的同款路径

    assert len(overlay.updates) == 1, (
        f"外部 set_pos 必须立即上报一次，实际 {len(overlay.updates)} 次")
    assert _covers(overlay.updates[0], old_rect), "旧矩形未上报（会留残影）"
    assert _covers(overlay.updates[0], sprite.paint_bounds()), "新矩形未上报"


def test_external_set_pos_still_reports_after_a_tick():
    """一次 tick 之后的外部 set_pos 照旧直报（抑制状态不得残留）。"""
    overlay, sprite, clip = _attached_overlay()
    sprite.velocity = QPointF(600, 0)
    overlay._on_tick(dt=TICK)
    overlay.reset()

    old_rect = sprite.paint_bounds()
    sprite.set_pos(sprite.pos + QPointF(50, 0))

    assert len(overlay.updates) == 1, (
        f"tick 之后的外部 set_pos 必须立即上报一次，实际 {len(overlay.updates)} 次")
    assert _covers(overlay.updates[0], old_rect)
    assert _covers(overlay.updates[0], sprite.paint_bounds())


# ------------------------------------------------------- 3. 旧位置仍被清除
def test_moving_tick_region_covers_old_and_new_rect():
    """移动拍上报的区域必须覆盖旧矩形 ∪ 新矩形——去重不得留下拖尾。"""
    overlay, sprite, clip = _attached_overlay()
    sprite.velocity = QPointF(600, 0)

    old_rect = sprite.paint_bounds()
    overlay._on_tick(dt=TICK)
    new_rect = sprite.paint_bounds()

    assert new_rect != old_rect
    assert len(overlay.updates) == 1
    report = overlay.updates[0]
    assert _covers(report, old_rect), f"旧矩形 {old_rect} 未覆盖：{report}"
    assert _covers(report, new_rect), f"新矩形 {new_rect} 未覆盖：{report}"


def test_moving_tick_region_covers_old_rect_for_both_axes():
    """斜向移动同样覆盖旧+新（不是只覆盖某个轴）。"""
    overlay, sprite, clip = _attached_overlay()
    sprite.velocity = QPointF(-400, 300)

    old_rect = sprite.paint_bounds()
    overlay._on_tick(dt=TICK)
    new_rect = sprite.paint_bounds()

    assert new_rect != old_rect
    assert len(overlay.updates) == 1
    assert _covers(overlay.updates[0], old_rect)
    assert _covers(overlay.updates[0], new_rect)


# ---------------------------------------------------------- 4. 位置监听
def test_position_listener_fires_once_on_moving_tick():
    """位置监听在移动拍仍被调用一次（fanout 只由 tick_advance 驱动，不靠 set_pos）。"""
    overlay, sprite, clip = _attached_overlay()
    seen: list = []
    overlay.add_position_listener(sprite, lambda s: seen.append(s))

    sprite.velocity = QPointF(600, 0)
    old_rect = sprite.paint_bounds()
    overlay._on_tick(dt=TICK)

    assert sprite.paint_bounds() != old_rect, "前提：这一拍确实移动了"
    assert seen == [sprite], f"位置监听必须恰好触发一次，实际 {len(seen)} 次"


def test_advance_return_value_semantics_unchanged():
    """``advance`` 仍返回 (旧矩形, 新矩形)；旧矩形 = 上次上报的绘制矩形。"""
    overlay, sprite, clip = _attached_overlay()
    sprite.velocity = QPointF(600, 0)

    old_rect = sprite.paint_bounds()
    changed = sprite.advance(TICK)

    assert changed is not None, "有位移时 advance 必须返回脏矩形"
    old, new = changed
    assert old == old_rect, f"旧矩形应为上次上报的绘制矩形，实际 {old}"
    assert new == sprite.paint_bounds(), f"新矩形应为当前绘制矩形，实际 {new}"
    assert new != old


def test_static_tick_returns_none_from_advance():
    """静止空拍：advance 返回 None（返回值语义不因抑制而改变）。"""
    overlay, sprite, clip = _attached_overlay()
    assert sprite.advance(TICK) is None


# ------------------------------------------------------------- 5. 静止空拍
def test_static_tick_produces_no_update():
    """静止空拍：无位移、无新帧 → 一次 update 都不产生。"""
    overlay, sprite, clip = _attached_overlay()

    overlay._on_tick(dt=TICK)

    assert overlay.updates == [], f"静止空拍不得重绘，实际 {overlay.updates}"


def test_frame_arrival_still_repaints_after_motion_suppression():
    """去重不得波及帧到达直驱通道：静止 sprite 的 frameChanged 仍直驱一次。"""
    overlay, sprite, clip = _attached_overlay()

    clip.frame = 1
    clip.frameChanged.emit(1)

    assert len(overlay.updates) == 1, f"帧到达必须直驱一次，实际 {len(overlay.updates)} 次"
    assert _covers(overlay.updates[0], sprite.paint_bounds())
    overlay._on_tick(dt=TICK)
    assert len(overlay.updates) == 1, "C3A 去重仍生效：下一拍不得重复上报"


# --------------------------------------------------------------- 6. 异常复位
def test_suppression_resets_when_advance_raises():
    """advance 内部抛异常（钳制/积分途中）→ 抑制状态必须复位。"""
    overlay, sprite, clip = _attached_overlay()
    sprite.velocity = QPointF(600, 0)

    def _boom(_pos):
        raise RuntimeError("位移途中炸了")

    sprite.set_pos = _boom                       # 实例属性遮蔽方法：模拟内部抛错
    with pytest.raises(RuntimeError):
        sprite.advance(TICK)
    del sprite.set_pos                           # 恢复真实 set_pos

    old_rect = sprite.paint_bounds()
    sprite.set_pos(sprite.pos + QPointF(40, 0))  # 外部 set_pos 必须立刻直报

    assert len(overlay.updates) == 1, (
        "异常之后抑制状态没复位：外部 set_pos 被吞掉了"
        f"（实际 {len(overlay.updates)} 次）")
    assert _covers(overlay.updates[0], old_rect)
    assert _covers(overlay.updates[0], sprite.paint_bounds())


def test_suppression_flag_is_clear_after_normal_and_raising_advance():
    """抑制标记在正常返回与异常之后都回到 False。"""
    overlay, sprite, clip = _attached_overlay()
    sprite.velocity = QPointF(600, 0)
    overlay._on_tick(dt=TICK)
    assert sprite._suppress_advance_dirty is False, "正常返回后抑制标记必须复位"

    sprite.set_pos = lambda _pos: (_ for _ in ()).throw(ValueError("boom"))
    with pytest.raises(ValueError):
        sprite.advance(TICK)
    del sprite.set_pos
    assert sprite._suppress_advance_dirty is False, "抛异常后抑制标记必须复位"


# ------------------------------------------------------------ 7. 弹簧亚像素
def test_spring_subpixel_step_still_reports_once():
    """拖拽弹簧的亚像素步进（整数矩形未变）仍必须上报一次。"""
    overlay, sprite, clip = _attached_overlay()
    sprite.drag_physics = True
    sprite.on_press(sprite.pos)                  # 压在落点：grab 偏移 (0,0)
    sprite.begin_drag()
    sprite.on_move(sprite.pos + QPointF(1.3, 0))  # 目标仅 +1.3px
    overlay.reset()

    rect_before = sprite.paint_bounds()
    overlay._on_tick(dt=0.016)                   # 弹簧首步 ~0.1px（亚像素）

    assert sprite.paint_bounds() == rect_before, "前提：这一拍整数绘制矩形未变"
    assert 0.0 < sprite.pos.x() - 100.0 < 1.0, "前提：步进不足 1px"
    assert len(overlay.updates) == 1, (
        "弹簧亚像素步进必须上报一次，"
        f"实际 {len(overlay.updates)} 次（{overlay.updates}）")


def test_spring_subpixel_sequence_reports_every_tick():
    """弹簧跟手期间每个亚像素拍都要上报（拖拽跟手不许掉帧）。"""
    overlay, sprite, clip = _attached_overlay()
    sprite.drag_physics = True
    sprite.on_press(sprite.pos)
    sprite.begin_drag()
    sprite.on_move(sprite.pos + QPointF(1.3, 0))
    overlay.reset()

    for _ in range(3):
        overlay._on_tick(dt=0.016)

    assert len(overlay.updates) == 3, (
        f"3 个弹簧亚像素拍应上报 3 次，实际 {len(overlay.updates)} 次")
