# -*- coding: utf-8 -*-
"""C3F：穿透轮询按「是否靠近宠物」定档（远离 → 25ms）。

背景（真实事件循环剖析 `c4-scale072-profile.json`）：主线程 ``refresh`` +
``_cursor_inside_window`` + ``should_click_through`` 约占 8-12% 主线程 CPU；
而 overlay 铺满整屏，``_cursor_inside_window`` 用**窗口包围盒**判定，永远为真
→ 10ms 档（100Hz）常开，光标在屏幕另一角也在每拍走一遍全部 sprite 的 alpha 判定。

契约（本文件逐条钉住，对应合同 §3 的 8 条）：

1. **核心反例**：全屏 overlay + 一个离光标很远的可见 sprite → 必须是
   ``OVERLAY_IDLE_POLL_INTERVAL_MS``（25ms；legacy 仍 IDLE=50ms；改前是 10ms）；
2. **靠近宠物**：光标落在 ``sprite.paint_bounds()`` 外扩
   ``NEAR_PET_MARGIN_PX`` 内 → 10ms；超出边距 → 25ms；
3. **不可见 sprite** 不参与 near 判定；
4. **移走后**回落到 25ms、**移回**立即回 10ms（同步 ``refresh()`` 即可）；
5. **无 ``sprites`` 字段**（legacy ``PetWindow`` / 测试替身）→ 窗口包围盒语义；
6. **拖拽中**仍 100ms，不被 near 判定抢档；松手后按 near 判定恢复；
7. **隐藏窗口**仍停表（新判据不得把表重新拉起来）；
8. **两个控制器**（Windows / Qt）在同一场景给出相同档位。

「只改定档判据」：``should_click_through`` 的命中真值表与穿透决策一字未动，
本文件的假窗口把 ``_is_transparent_at`` 恒设为 True（= 空处必穿透），
断言里也顺带确认穿透结论没被顺手改掉。

纪律：全部同步直调 ``refresh()``，起真实 QTimer 对象但**不启动**它，
不 sleep、不赌时序（同 ``test_input_controller_poll_tiers`` 惯例）。
"""
from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QPoint, QPointF, QRect, QTimer
from PySide6.QtWidgets import QApplication

from pet import platform_passthrough, platform_win
from pet.platform_passthrough import QtPerPixelInputController
from pet.platform_win import WindowsPerPixelInputController

app = QApplication.instance() or QApplication([])

WIN_LEFT, WIN_TOP, WIN_W, WIN_H = 100, 200, 400, 300
SPRITE_W, SPRITE_H = 60, 40


class _FakeCursor:
    position = QPoint(1000, 1000)

    @classmethod
    def pos(cls):
        return QPoint(cls.position)


class _Sprite:
    """鸭式 sprite：``visible`` + ``paint_bounds()``（定档判据要的全部）。"""

    def __init__(self, pos=(0.0, 0.0), *, visible=True):
        self.pos = QPointF(*pos)
        self.visible = bool(visible)

    def paint_bounds(self):
        return QRect(int(self.pos.x()), int(self.pos.y()), SPRITE_W, SPRITE_H)

    def rect(self):
        return self.paint_bounds()


class _Handle:
    """QWindow 替身：只提供 ``winId/flags/setFlag``。"""

    def __init__(self):
        self._flags = set()

    def winId(self):
        return 4242

    def flags(self):
        out = 0
        for flag in self._flags:
            out |= flag
        return out

    def setFlag(self, flag, on):
        if on:
            self._flags.add(flag)
        else:
            self._flags.discard(flag)


class _OverlayWindow:
    """有 ``sprites`` 字段的 overlay 形态窗口（两平台控制器共用）。"""

    def __init__(self, sprites=(), *, w=WIN_W, h=WIN_H):
        self.sprites = list(sprites)
        self.mouse_through = False
        self._press_global = None
        self.visible = True
        self._w, self._h = w, h
        self._attrs: dict = {}
        self._handle = _Handle()

    def winId(self):
        return 4242

    def windowHandle(self):
        return self._handle

    def mapFromGlobal(self, point):
        return QPoint(point.x() - WIN_LEFT, point.y() - WIN_TOP)

    def _is_transparent_at(self, local):
        return True                      # 空处必穿透（穿透决策不参与本文件考据）

    def isVisible(self):
        return self.visible

    def width(self):
        return self._w

    def height(self):
        return self._h

    def testAttribute(self, attr):
        return self._attrs.get(attr, False)

    def setAttribute(self, attr, value):
        self._attrs[attr] = bool(value)


class _LegacyWindow:
    """**没有** ``sprites`` 字段的 legacy ``PetWindow`` / 测试替身形态。"""

    def __init__(self, *, w=WIN_W, h=WIN_H):
        self.mouse_through = False
        self._press_global = None
        self.visible = True
        self._w, self._h = w, h

    def winId(self):
        return 4242

    def mapFromGlobal(self, point):
        return QPoint(point.x() - WIN_LEFT, point.y() - WIN_TOP)

    def _is_transparent_at(self, local):
        return True

    def isVisible(self):
        return self.visible

    def width(self):
        return self._w

    def height(self):
        return self._h


CONTROLLERS = [
    pytest.param(platform_win, WindowsPerPixelInputController, id="windows"),
    pytest.param(platform_passthrough, QtPerPixelInputController, id="qt"),
]


def _make_controller(monkeypatch, module, cls, window):
    """绕过 __init__ 拼控制器（不碰真实 Win32 / 平台样式），只装窗口与表。"""
    monkeypatch.setattr(module, "QCursor", _FakeCursor)
    if module is platform_win:
        monkeypatch.setattr(module, "_set_windows_click_through",
                            lambda hwnd, enabled: None)
    controller = object.__new__(cls)
    controller._window = window
    controller._timer = QTimer()          # 起对象但不 start：测试里不让它真跑
    controller._timer.setInterval(cls.NORMAL_POLL_INTERVAL_MS)
    return controller


def _cursor_at_local(monkeypatch, x, y):
    _FakeCursor.position = QPoint(WIN_LEFT + int(x), WIN_TOP + int(y))


def _interval(controller):
    return controller._timer.interval()


# ---------------------------------------------------------------- 常量与边距
def test_near_pet_margin_is_shared_by_both_controllers():
    """两平台用同一边距（跨平台一致性由常量钉住）。"""
    assert (WindowsPerPixelInputController.NEAR_PET_MARGIN_PX
            == QtPerPixelInputController.NEAR_PET_MARGIN_PX)
    assert WindowsPerPixelInputController.NEAR_PET_MARGIN_PX > 0
    assert (WindowsPerPixelInputController.NORMAL_POLL_INTERVAL_MS
            == QtPerPixelInputController.NORMAL_POLL_INTERVAL_MS == 10)
    assert (WindowsPerPixelInputController.IDLE_POLL_INTERVAL_MS
            == QtPerPixelInputController.IDLE_POLL_INTERVAL_MS == 50)
    assert (WindowsPerPixelInputController.OVERLAY_IDLE_POLL_INTERVAL_MS
            == QtPerPixelInputController.OVERLAY_IDLE_POLL_INTERVAL_MS == 25)
    assert (WindowsPerPixelInputController.NEAR_PET_MARGIN_PX
            == QtPerPixelInputController.NEAR_PET_MARGIN_PX == 128)


# ------------------------------------------------------- 1. 核心反例（远离）
@pytest.mark.parametrize(("module", "cls"), CONTROLLERS)
def test_cursor_far_from_pet_polls_idle(monkeypatch, module, cls):
    """全屏 overlay + 宠物在角落、光标在远处 → 必须 25ms（改前 10ms）。"""
    sprite = _Sprite((0.0, 0.0))                       # 宠物在窗口左上角
    window = _OverlayWindow([sprite])
    controller = _make_controller(monkeypatch, module, cls, window)

    _cursor_at_local(monkeypatch, WIN_W - 5, WIN_H - 5)   # 同窗口内、离宠物很远
    controller.refresh()

    assert _interval(controller) == cls.OVERLAY_IDLE_POLL_INTERVAL_MS, (
        "光标在窗口内但远离宠物时必须是 25ms 档（全屏 overlay 的包围盒恒真，"
        f"不能用它定档），实际 {_interval(controller)}ms")


@pytest.mark.parametrize(("module", "cls"), CONTROLLERS)
def test_cursor_near_pet_polls_fast(monkeypatch, module, cls):
    """光标落在宠物绘制矩形内 → 10ms（逐像素跟手语义不变）。"""
    sprite = _Sprite((100.0, 100.0))
    window = _OverlayWindow([sprite])
    controller = _make_controller(monkeypatch, module, cls, window)

    _cursor_at_local(monkeypatch, 120, 120)            # 宠物身上
    controller.refresh()

    assert _interval(controller) == cls.NORMAL_POLL_INTERVAL_MS


@pytest.mark.parametrize(("module", "cls"), CONTROLLERS)
def test_margin_boundary(monkeypatch, module, cls):
    """外扩边距内 10ms、边距外 25ms（边界逐像素可控）。"""
    sprite = _Sprite((100.0, 100.0))                   # 局部 (100,100)-(159,139)
    window = _OverlayWindow([sprite])
    controller = _make_controller(monkeypatch, module, cls, window)
    margin = cls.NEAR_PET_MARGIN_PX

    _cursor_at_local(monkeypatch, 100 - margin, 100 + 5)      # 左侧刚好贴边距
    controller.refresh()
    assert _interval(controller) == cls.NORMAL_POLL_INTERVAL_MS, "边距内必须 10ms"

    _cursor_at_local(monkeypatch, 100 - margin - 2, 100 + 5)   # 再往左 2px
    controller.refresh()
    assert _interval(controller) == cls.OVERLAY_IDLE_POLL_INTERVAL_MS, "边距外必须 25ms"

    _cursor_at_local(monkeypatch, 159 + margin, 139 + margin)  # 右下角刚好贴边距
    controller.refresh()
    assert _interval(controller) == cls.NORMAL_POLL_INTERVAL_MS


# ---------------------------------------------------------- 3. 不可见 sprite
@pytest.mark.parametrize(("module", "cls"), CONTROLLERS)
def test_invisible_sprite_does_not_count_as_near(monkeypatch, module, cls):
    """隐藏的 sprite 不参与 near 判定（它既不被绘制也无像素可判定）。"""
    sprite = _Sprite((100.0, 100.0), visible=False)
    window = _OverlayWindow([sprite])
    controller = _make_controller(monkeypatch, module, cls, window)

    _cursor_at_local(monkeypatch, 120, 120)            # 光标就在它原来的位置上
    controller.refresh()

    assert _interval(controller) == cls.OVERLAY_IDLE_POLL_INTERVAL_MS, (
        "不可见 sprite 不得把档位抬到 10ms，"
        f"实际 {_interval(controller)}ms")


@pytest.mark.parametrize(("module", "cls"), CONTROLLERS)
def test_visible_sprite_among_invisible_ones(monkeypatch, module, cls):
    """多只宠：只要有一只可见且靠近就 10ms。"""
    hidden = _Sprite((0.0, 0.0), visible=False)
    shown = _Sprite((200.0, 150.0), visible=True)
    window = _OverlayWindow([hidden, shown])
    controller = _make_controller(monkeypatch, module, cls, window)

    _cursor_at_local(monkeypatch, 5, 5)                # 只有隐藏的那只在这
    controller.refresh()
    assert _interval(controller) == cls.OVERLAY_IDLE_POLL_INTERVAL_MS

    _cursor_at_local(monkeypatch, 210, 160)            # 可见的那只身上
    controller.refresh()
    assert _interval(controller) == cls.NORMAL_POLL_INTERVAL_MS


# ------------------------------------------------------------- 4. 移动/移回
@pytest.mark.parametrize(("module", "cls"), CONTROLLERS)
def test_sprite_moved_away_then_back(monkeypatch, module, cls):
    """宠物移走 → 回落 25ms；移回 → 同步 refresh 立即回 10ms。"""
    sprite = _Sprite((100.0, 100.0))
    window = _OverlayWindow([sprite])
    controller = _make_controller(monkeypatch, module, cls, window)

    _cursor_at_local(monkeypatch, 120, 120)
    controller.refresh()
    assert _interval(controller) == cls.NORMAL_POLL_INTERVAL_MS

    sprite.pos = QPointF(300.0, 240.0)                 # 宠物走开
    controller.refresh()
    assert _interval(controller) == cls.OVERLAY_IDLE_POLL_INTERVAL_MS, "移走后必须回落 25ms"

    sprite.pos = QPointF(100.0, 100.0)                 # 又走回来
    controller.refresh()
    assert _interval(controller) == cls.NORMAL_POLL_INTERVAL_MS, "移回必须立即 10ms"


@pytest.mark.parametrize(("module", "cls"), CONTROLLERS)
def test_removed_sprite_falls_back_to_idle(monkeypatch, module, cls):
    """sprite 被移出窗口（列表清空）→ 25ms，不残留 10ms。"""
    sprite = _Sprite((120.0, 120.0))
    window = _OverlayWindow([sprite])
    controller = _make_controller(monkeypatch, module, cls, window)

    _cursor_at_local(monkeypatch, 130, 130)
    controller.refresh()
    assert _interval(controller) == cls.NORMAL_POLL_INTERVAL_MS

    window.sprites.clear()
    controller.refresh()
    assert _interval(controller) == cls.OVERLAY_IDLE_POLL_INTERVAL_MS


# ------------------------------------------------------- 5. legacy（无 sprites）
@pytest.mark.parametrize(("module", "cls"), CONTROLLERS)
def test_legacy_window_keeps_bounding_box_semantics(monkeypatch, module, cls):
    """无 ``sprites`` 字段（legacy PetWindow / 假窗）→ 退回窗口包围盒语义。"""
    window = _LegacyWindow()
    controller = _make_controller(monkeypatch, module, cls, window)

    _cursor_at_local(monkeypatch, WIN_W - 5, WIN_H - 5)    # 盒内空处
    controller.refresh()
    assert _interval(controller) == cls.NORMAL_POLL_INTERVAL_MS, (
        "legacy 窗口本身就是宠物大小，盒内必须保持 10ms（不能误降频）")

    _cursor_at_local(monkeypatch, -50, -50)                 # 盒外
    controller.refresh()
    assert _interval(controller) == cls.IDLE_POLL_INTERVAL_MS


# ------------------------------------------------------------- 6. 拖拽优先
@pytest.mark.parametrize(("module", "cls"), CONTROLLERS)
def test_drag_tier_wins_over_near(monkeypatch, module, cls):
    """拖拽中恒 100ms（near 不得抢档）；松手后按 near 判定恢复。"""
    sprite = _Sprite((100.0, 100.0))
    window = _OverlayWindow([sprite])
    controller = _make_controller(monkeypatch, module, cls, window)
    window._press_global = QPoint(WIN_LEFT + 120, WIN_TOP + 120)
    controller._timer.setInterval(cls.DRAG_POLL_INTERVAL_MS)

    _cursor_at_local(monkeypatch, 120, 120)            # 正压宠物身上
    controller.refresh()
    assert _interval(controller) == cls.DRAG_POLL_INTERVAL_MS, "拖拽期不得被 near 抢档"

    _cursor_at_local(monkeypatch, WIN_W - 5, WIN_H - 5)   # 拖到远处
    controller.refresh()
    assert _interval(controller) == cls.DRAG_POLL_INTERVAL_MS

    # 松手：按 near 判定恢复
    window._press_global = None
    controller.set_drag_active(False)
    assert _interval(controller) == cls.OVERLAY_IDLE_POLL_INTERVAL_MS, "松手在远处 → 25ms"

    controller._timer.setInterval(cls.DRAG_POLL_INTERVAL_MS)
    window._press_global = QPoint(WIN_LEFT + 120, WIN_TOP + 120)
    _cursor_at_local(monkeypatch, 120, 120)
    window._press_global = None
    controller.set_drag_active(False)
    assert _interval(controller) == cls.NORMAL_POLL_INTERVAL_MS, "松手在宠物上 → 10ms"


# ------------------------------------------------------------- 7. 隐藏停表
@pytest.mark.parametrize(("module", "cls"), CONTROLLERS)
def test_hidden_window_stays_stopped(monkeypatch, module, cls):
    """隐藏停表不变：stop() 之后 refresh 不得把表重新拉起来。"""
    sprite = _Sprite((100.0, 100.0))
    window = _OverlayWindow([sprite])
    controller = _make_controller(monkeypatch, module, cls, window)
    controller._timer.start()
    controller._timer.stop()
    assert controller._timer.isActive() is False

    _cursor_at_local(monkeypatch, 120, 120)
    controller.refresh()

    assert controller._timer.isActive() is False, "refresh 不得重新起表（隐藏期零唤醒）"


# ------------------------------------------- 8. 两平台一致性（同场景同档位）
def test_both_controllers_agree(monkeypatch):
    """同一窗口/光标场景下，Windows 与 Qt 控制器给出相同档位。"""
    cases = [
        ((0.0, 0.0), (WIN_W - 5, WIN_H - 5), 25),      # 远离
        ((0.0, 0.0), (5, 5), 10),                      # 靠近
        ((300.0, 240.0), (100, 100), 25),              # 移开（超出 128px 边距）
        ((120.0, 120.0), (130, 130), 10),              # 回来
    ]
    for sprite_pos, cursor_local, expected in cases:
        got = {}
        for module, cls in ((platform_win, WindowsPerPixelInputController),
                            (platform_passthrough, QtPerPixelInputController)):
            sprite = _Sprite(sprite_pos)
            window = _OverlayWindow([sprite])
            controller = _make_controller(monkeypatch, module, cls, window)
            monkeypatch.setattr(module, "QCursor", type(
                "_C", (), {"pos": staticmethod(
                    lambda x=cursor_local: QPoint(WIN_LEFT + x[0], WIN_TOP + x[1]))}))
            controller.refresh()
            got[cls.__name__] = controller._timer.interval()
        assert len(set(got.values())) == 1, f"两平台档位不一致：{got}"
        assert list(got.values())[0] == expected, f"场景 {cursor_local} 期望 {expected}：{got}"


# ------------------------------------------------- 穿透决策本身未被改动
@pytest.mark.parametrize(("module", "cls"), CONTROLLERS)
def test_click_through_decision_unchanged(monkeypatch, module, cls):
    """定档改了，穿透结论不变：空处（透明像素）穿透、光标离开宠物仍是穿透。

    假窗口 ``_is_transparent_at`` 恒 True ⇒ 只要窗口可见且未拖拽，命中判定
    就是「穿透」。这里锁住"定档逻辑不得顺手改判定"这条边界。
    """
    sprite = _Sprite((100.0, 100.0))
    window = _OverlayWindow([sprite])
    controller = _make_controller(monkeypatch, module, cls, window)

    _cursor_at_local(monkeypatch, 120, 120)
    assert controller.should_click_through(
        QPoint(WIN_LEFT + 120, WIN_TOP + 120)) is True
    _cursor_at_local(monkeypatch, WIN_W - 5, WIN_H - 5)
    assert controller.should_click_through(
        QPoint(WIN_LEFT + WIN_W - 5, WIN_TOP + WIN_H - 5)) is True


# ------------------------------------------- Astra P2：定档失败不得阻断决策
class _BrokenSprite(_Sprite):
    """paint_bounds 抛已销毁异常（shiboken 口径）。"""

    def paint_bounds(self):
        raise RuntimeError(
            "libshiboken: Internal C++ object (PetSprite) already deleted.")


@pytest.mark.parametrize(("module", "cls"), CONTROLLERS)
def test_near_query_failure_falls_back_to_fast_and_still_applies(
        monkeypatch, module, cls):
    """Astra P2：paint_bounds 抛错时保快档，并且 refresh 仍执行穿透决策。

    ``mouse_through=True`` 本来可以立即收敛为 True；旧实现会在定档查询处抛进
    refresh 外层 except，连 ``_apply_through`` 都不执行，样式停在旧值。
    """
    window = _OverlayWindow([_BrokenSprite((100.0, 100.0))])
    window.mouse_through = True
    controller = _make_controller(monkeypatch, module, cls, window)
    applied: list[bool] = []
    controller._apply_through = lambda enabled: applied.append(bool(enabled))
    _cursor_at_local(monkeypatch, 120, 120)

    controller.refresh()

    assert controller._timer.interval() == cls.NORMAL_POLL_INTERVAL_MS, (
        "定档查询失败必须保快档，而不是退回低频")
    assert applied == [True], (
        f"定档失败不得阻断穿透决策，实际应用序列 {applied}")
