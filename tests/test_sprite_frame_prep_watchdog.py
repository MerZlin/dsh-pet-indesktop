# -*- coding: utf-8 -*-
"""帧准备看门狗的回归：在途任务被丢掉时，画面不许永久定格。

实机缺陷（2026-11-21，用户报「桌宠不播动画了，就一个静止图层」）：

- 三只宠的 overlay 窗口内容连续 12 次采样（2.6 秒）**像素级零变化**；
- 同一时段 tick 在跑（CPU 15% 单核）、tier 照切 ``animating``、日志**零 WARNING**；
- 素材与解码都正常：同一批 clip 单独跑 1.6 秒推进 39 帧（24fps）。

成因：上屏是两跳的。clip 推进 → ``_on_frame_changed`` → ``_ensure_frame_async``
把这一帧**投给异步 worker** 准备（镜像/预乘/重采样），worker 回来后才
``QPixmap`` 上屏。投递时记下 ``_prep_requested_sig``，去重分支据此早退：

    if sig is None or sig == self._frame_sig or sig == self._prep_requested_sig:
        return False

一旦那颗任务被丢掉（worker 线程事件循环停摆、背压里被挤掉后结果不再回来），
这个标记**永远占着同一签名**，此后每一帧都在第一行早退 —— ``_pixmap`` 停在旧
那张、``_frame_dirty`` 再也不被置，overlay 一张新帧都收不到。clip 侧的
``PREFETCH_STALL_MS`` 只管自己的解码，看不见上屏这一跳，所以整条链静默。

判据三条：
1. 超时（``PREP_STALL_MS``）→ 丢掉在途标记并重投，**不**静默死等；
2. 连续超时（``PREP_STALL_LIMIT``）→ 同步准备兜底（``flush_prep``），播放链不断；
3. 到货 → 计时与超时计数清零（恢复后静默，不刷屏）。

构造手法：``PetSprite`` 是 Qt 类型，不能 ``object.__new__`` 裸建，所以用不继承
它的替身，把**未绑定方法**直接调在替身上（``PetSprite._check_prep_watchdog(dummy)``）。
被测的只有这两个方法读写的簿记字段，不需要真窗口。
"""
from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import time

from PySide6.QtCore import QPointF, QRect

from pet.pet_sprite import (
    INTERACTION_NORMAL,
    PREP_STALL_LIMIT,
    PREP_STALL_MS,
    PetSprite,
)


class _Bookkeeping:
    """只带看门狗读写字段的替身（不建 QObject、不碰素材库）。"""

    def __init__(self):
        self._prep_requested_at = None
        self._prep_stall_count = 0
        self._prep_inflight = {}
        self._prep_requested_sig = None
        self._clip = None
        self.calls = {"ensure": 0, "flush": 0}

    # 被看门狗调用的两条出口
    def _ensure_frame_async(self):
        self.calls["ensure"] += 1
        return True

    def flush_prep(self):
        self.calls["flush"] += 1
        return True


def _expire(dummy):
    """把在途请求的投递时刻推回到"已经超时"之前的那一刻。"""
    dummy._prep_requested_at = time.monotonic() - (PREP_STALL_MS / 1000.0 + 0.05)


def test_no_request_in_flight_is_a_no_op():
    """没有在途请求时看门狗什么都不做（空闲桌宠不该被它唤起）。"""
    dummy = _Bookkeeping()

    PetSprite._check_prep_watchdog(dummy)

    assert dummy.calls == {"ensure": 0, "flush": 0}
    assert dummy._prep_stall_count == 0


def test_within_budget_never_fires():
    """阈值之内绝不误判——正常一帧的准备只有毫秒级。"""
    dummy = _Bookkeeping()
    dummy._prep_requested_at = time.monotonic()
    dummy._prep_requested_sig = ("sig",)

    PetSprite._check_prep_watchdog(dummy)

    assert dummy.calls == {"ensure": 0, "flush": 0}
    assert dummy._prep_requested_sig == ("sig",)   # 标记原样保留


def test_first_timeout_drops_the_marker_and_reposts(caplog):
    """第一次超时：丢掉在途标记并重投——修复前这里是永久静默早退。"""
    dummy = _Bookkeeping()
    dummy._prep_requested_sig = ("sig",)
    dummy._prep_inflight = {("sig",): 7}
    _expire(dummy)

    with caplog.at_level("WARNING"):
        PetSprite._check_prep_watchdog(dummy)

    assert dummy.calls["ensure"] == 1, "必须重投"
    assert dummy.calls["flush"] == 0, "第一次不该直接降级"
    assert dummy._prep_requested_sig is None
    assert dummy._prep_inflight == {}
    assert dummy._prep_stall_count == 1
    assert any("帧准备超时" in r.getMessage() for r in caplog.records)


def test_repeated_timeouts_fall_back_to_sync_prepare(caplog):
    """连续超时到上限 → 同步准备兜底，画面必须能继续走。"""
    dummy = _Bookkeeping()
    dummy._prep_requested_sig = ("sig",)
    dummy._prep_stall_count = PREP_STALL_LIMIT - 1
    _expire(dummy)

    with caplog.at_level("WARNING"):
        PetSprite._check_prep_watchdog(dummy)

    assert dummy.calls["flush"] == 1, "到达上限必须同步兜底"
    assert dummy._prep_stall_count == PREP_STALL_LIMIT
    assert any("降级同步准备兜底" in r.getMessage() for r in caplog.records)


def test_advance_runs_the_watchdog():
    """看门狗挂在每拍入口上（否则丢包时等不到下一帧，永远不会被检查）。"""

    class _Advanceable(_Bookkeeping):
        _dragging = False
        drag_physics = None
        interaction_state = INTERACTION_NORMAL
        _squash_progress = None
        _frame_dirty = False
        _spring_active = False
        _suppress_advance_dirty = False
        # clip 存活闸的只读面（同一拍入口上的第二道闸；隐藏/单帧时零动作）
        _clip = None
        _clip_paused = False
        _visible = True
        _display_epoch = 0
        _liveness_epoch = 0
        _stall_seconds = 0.0
        _stall_attempts = 0
        _note_clip_liveness = PetSprite._note_clip_liveness

        def __init__(self):
            super().__init__()
            self.velocity = QPointF(0.0, 0.0)
            self._last_reported_rect = QRect(0, 0, 10, 10)

        def paint_bounds(self):
            return QRect(0, 0, 10, 10)

    dummy = _Advanceable()
    seen = []
    dummy._check_prep_watchdog = lambda: seen.append(1)

    assert PetSprite.advance(dummy, 0.016) is None
    assert seen == [1], "advance 必须先跑看门狗"
