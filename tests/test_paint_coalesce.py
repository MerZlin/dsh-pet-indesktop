# -*- coding: utf-8 -*-
"""每拍最多合成一次（R3 第四轮）：一拍内多次 sprite update 合并成一次 update(QRegion)。

## 背景（`evidence/45/r3-desktop-report.md` §6.9.3）

把帧准备搬到 worker 之后，8 宠真机合成次数从 **150 涨到 188 帧/秒**——paint 变快以后
Qt 不再把多次脏合并成一次，于是"每次合成提交整窗（2560×1440、逐像素 alpha）表面"的
固定成本成了新的主导（整树 CPU 85.3% → 116.6%）。这一层因此把**一拍内**的脏区合起来，
每拍只提交一次；跨拍的到期帧仍各自上屏（合批只合并同一拍内的脏区，不跳帧）。

## 契约（每条一个用例）

1. 一拍内多次 sprite update ⇒ **一次** `update(QRegion)`，区域是它们的并集；
2. 跨拍的帧各自上屏：第二拍再来的脏区不会被第一拍吞掉，也不会延后一拍以上；
3. 开关关掉（``PAINT_COALESCE=False``）⇒ 立刻 update（改前行为）；
4. 驱动器停表（空窗/隐藏/挂起）⇒ 立刻 update，绝不把脏区压在合批里；
5. 本拍 `advance` 产生的位移脏区也走同一次提交。
"""
from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QObject, QPoint, QRect
from PySide6.QtGui import QRegion
from PySide6.QtWidgets import QApplication

from pet import overlay_window as overlay_mod
from pet.overlay_window import OverlayWindow

app = QApplication.instance() or QApplication([])


class _Driver:
    """驱动器替身：只需要 ``timer.isActive()`` 与 ``note_frame()``。"""

    def __init__(self, *, active=True):
        self._active = active

        class _Timer:
            def __init__(self, outer):
                self._outer = outer

            def isActive(self):  # noqa: N802 - Qt 命名
                return self._outer._active

        self.timer = _Timer(self)

    def note_frame(self):
        return None

    def note_kinetic(self):
        return None

    def note_sprite_count_changed(self):
        return None

    def note_sprite_visibility_changed(self):
        return None


class _Sprite(QObject):
    def __init__(self, rect):
        super().__init__()
        self._rect = QRect(*rect)
        self.visible = True
        self.velocity = None
        self._dirty_cb = None

    def rect(self):
        return QRect(self._rect)

    def paint_bounds(self):
        return QRect(self._rect)

    def advance(self, _dt):
        return None

    def paint(self, _painter):
        return None

    def set_pos(self, pos):
        self._rect.moveTo(int(pos.x()), int(pos.y()))


def _window(monkeypatch, *, active=True, coalesce=True):
    monkeypatch.setattr(overlay_mod, "PAINT_COALESCE", coalesce)
    win = OverlayWindow(screen=None) if _accepts_screen() else OverlayWindow()
    win._driver = _Driver(active=active)      # 替换成轻量替身（不起 QTimer）
    win._updates = []
    win.update = lambda region=None: win._updates.append(
        QRegion(region) if region is not None else QRegion())
    return win


def _accepts_screen() -> bool:
    import inspect

    try:
        return "screen" in inspect.signature(OverlayWindow.__init__).parameters
    except (TypeError, ValueError):
        return False


# ---------------------------------------------------------------- 1. 同拍合批
def test_updates_within_one_tick_merge_into_one(monkeypatch):
    """一拍内三次脏 ⇒ 一次 update，区域为并集。"""
    win = _window(monkeypatch)
    first = _Sprite((10, 10, 40, 40))
    second = _Sprite((100, 100, 40, 40))
    win.add_sprite(first)
    win.add_sprite(second)

    win._queue_dirty(QRegion(QRect(10, 10, 40, 40)))
    win._queue_dirty(QRegion(QRect(100, 100, 40, 40)))
    win._queue_dirty(QRegion(QRect(12, 12, 10, 10)))
    assert win._updates == [], "同一拍内不许提前提交"

    win._flush_dirty()
    assert len(win._updates) == 1, f"一拍只应有 1 次合成，实际 {len(win._updates)}"
    region = win._updates[0]
    assert region.contains(QRect(10, 10, 40, 40))
    assert region.contains(QRect(100, 100, 40, 40))


# ---------------------------------------------------------------- 2. 跨拍不跳
def test_frames_in_different_ticks_each_get_painted(monkeypatch):
    """跨拍的帧各自上屏：第二拍不会被第一拍吞掉，也不推迟超过一拍。"""
    win = _window(monkeypatch)
    sprite = _Sprite((0, 0, 40, 40))
    win.add_sprite(sprite)

    win._queue_dirty(QRegion(QRect(0, 0, 40, 40)))
    win._flush_dirty()
    assert len(win._updates) == 1

    win._queue_dirty(QRegion(QRect(50, 50, 40, 40)))
    assert len(win._updates) == 1, "下一拍的脏区要等本拍末再提交"
    win._flush_dirty()
    assert len(win._updates) == 2, "跨拍的帧必须各自上屏"


# ---------------------------------------------------------------- 3. 开关
def test_coalesce_disabled_updates_immediately(monkeypatch):
    """关掉合批 ⇒ 每次脏立刻 update（改前行为）。"""
    win = _window(monkeypatch, coalesce=False)
    win.add_sprite(_Sprite((0, 0, 40, 40)))

    win._queue_dirty(QRegion(QRect(0, 0, 40, 40)))
    win._queue_dirty(QRegion(QRect(50, 50, 40, 40)))
    assert len(win._updates) == 2
    assert win._pending_dirty.isEmpty()


# ---------------------------------------------------------------- 4. 停表立刻冲刷
def test_stopped_driver_flushes_immediately(monkeypatch):
    """驱动器停表（空窗/隐藏）时不许把脏区压在合批里。"""
    win = _window(monkeypatch, active=False)
    win.add_sprite(_Sprite((0, 0, 40, 40)))

    win._queue_dirty(QRegion(QRect(0, 0, 40, 40)))
    assert len(win._updates) == 1, "没有 tick 时必须立刻提交"
    assert win._pending_dirty.isEmpty()


# ---------------------------------------------------------------- 5. advance 脏区同一次提交
def test_advance_dirty_joins_the_same_flush(monkeypatch):
    """本拍 advance 产生的位移脏区与帧脏区合并成同一次提交。"""
    win = _window(monkeypatch)

    class _Moving(_Sprite):
        def __init__(self):
            super().__init__((0, 0, 40, 40))
            self._moved = False

        def advance(self, _dt):
            if self._moved:
                return None
            self._moved = True
            old = self.rect()
            self._rect.moveTo(60, 60)
            return (old, self.rect())

    win.add_sprite(_Moving())
    win._queue_dirty(QRegion(QRect(200, 200, 10, 10)))
    win.tick_advance(0.016)

    assert len(win._updates) == 1, f"一拍一次提交，实际 {len(win._updates)}"
    region = win._updates[0]
    assert region.contains(QRect(200, 200, 10, 10))
    assert region.contains(QRect(0, 0, 40, 40))
    assert region.contains(QPoint(60, 60))
