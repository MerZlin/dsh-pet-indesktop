# -*- coding: utf-8 -*-
"""X11 输入区域**接线层**：区域模式什么时候接管、失败时怎么回退（4.5 A1）。

纯判据在 ``tests/test_input_region.py``，XFixes 调用序列在
``tests/test_platform_x11_input.py``。本文件只钉「控制器什么时候改走区域」这一层：

1. Linux + XFixes 可用 ⇒ 写**区域**，不再写整窗穿透标志（区域是 X 服务器原子命中的，
   10ms 轮询的窗口期因此消失）；
2. 不透明点 → 形状区域（无 sprite 的窗口 = 整窗）；透明点 → **空区域**；
3. 落盘失败 ⇒ 立刻退回整窗开关（今天的行为），且**不再反复试**（回退是终态）；
4. 非 Linux ⇒ 这段代码一个字都不执行（本机 Windows 上的默认路径）。

安全方向：任何"说不准"的情况都往**穿透**一侧倒——整屏吞点击是发布阻断级问题，
而短暂多穿透一次只是少点一下。
"""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QObject, QPoint, Qt

from pet import platform_facts
from pet import platform_passthrough as pp
from pet import platform_x11_input as xin
from tests.test_platform_passthrough import (  # noqa: E402 - 复用同一套窗口替身
    ATTR,
    FLAG,
    WIN_H,
    WIN_W,
    _FakeHandle,
    _FakeWindow,
)

FULL = ((0, 0, WIN_W, WIN_H),)


class _RecordingBackend:
    """记录 apply / clear 的假后端（与 ``platform_x11_input`` 后端同协议）。"""

    def __init__(self, *, fail: str = "", window_exists: bool = True) -> None:
        self.created: list[tuple] = []
        self.sets: list[tuple[int, str]] = []
        self.fail = fail
        self._window_exists = window_exists

    def create_region(self, rects):
        self.created.append(tuple(rects))
        if self.fail == "create":
            raise RuntimeError("XFixesCreateRegion 返回 0")
        return f"region-{len(self.created)}"

    def set_input_region(self, win_id, region) -> None:
        self.sets.append((int(win_id), region))
        if self.fail == "set":
            raise RuntimeError("XFixesSetWindowShapeRegion 失败")

    def destroy_region(self, region) -> None:
        pass

    def flush(self) -> None:
        pass

    def window_exists(self, win_id) -> bool:
        return self._window_exists


@pytest.fixture(autouse=True)
def _reset_x11_backend_after_each_case():
    """每条用例结束都把 ``platform_x11_input`` 的后端状态清掉（**自动清理，不靠用例自觉**）。

    后端的探测结论是 ``platform_x11_input`` 的**模块级**全局量（``_BACKEND`` /
    ``_PROBE_REASON``）。本文件里有三条用例不经 ``region_mode`` fixture、自己
    ``set_backend_for_tests``：``test_stale_window_does_not_disable_region_mode``、
    ``test_non_linux_never_touches_the_region_backend``、
    ``test_sprites_drive_the_region``。没有 teardown 的话，最后一条把"区域路径可用
    + 假后端"留给同进程后面跑的 ``test_platform_passthrough.py``——那个文件自己把
    ``sys.platform`` 切成 linux，于是整窗开关那 5 条断言全落空（分片跑不会遇到，
    整文件连跑才红）。写成 autouse 是因为漏掉的下一条用例不会有任何提示。
    """
    yield
    xin.reset_state()


@pytest.fixture
def region_mode(monkeypatch):
    """把控制器切到「Linux + XFixes 可用」，并注入假后端。"""
    monkeypatch.setattr(platform_facts, "is_linux", lambda: True)
    xin.reset_state()
    backend = _RecordingBackend()
    xin.set_backend_for_tests(backend)
    yield backend
    xin.reset_state()


def _body_window(*, transparent: bool = False) -> _FakeWindow:
    win = _FakeWindow(transparent=transparent)
    win.handle = _FakeHandle(win_id=4242)
    return win


# ------------------------------------------------------------------ 接管
def test_region_mode_writes_the_region_not_the_window_flag(region_mode):
    """不透明点：写整窗区域，**不**写穿透标志（区域的命中在 X 服务器里做）。"""
    win = _body_window(transparent=False)
    ctl = pp.QtPerPixelInputController(win)
    ctl._apply_through(False)

    assert region_mode.created[-1] == FULL
    assert (win.win_id, f"region-{len(region_mode.created)}") in region_mode.sets
    assert (FLAG, True) not in win.handle.calls


def test_transparent_point_writes_an_empty_region(region_mode):
    """透明点：空区域 = 整窗穿透（等价于旧行为，但由服务器判定、无轮询窗口期）。"""
    win = _body_window(transparent=True)
    ctl = pp.QtPerPixelInputController(win)
    ctl._apply_through(True)

    assert region_mode.created[-1] == ()


def test_region_mode_clears_the_qr_attribute(region_mode):
    """区域模式下 Qt 侧必须"不穿透"：否则区域内的事件也进不了应用。"""
    win = _body_window(transparent=False)
    win.attributes[ATTR] = True  # 上个 tick 遗留的整窗开关
    ctl = pp.QtPerPixelInputController(win)
    ctl._apply_through(False)

    assert win.testAttribute(ATTR) is False


def test_shape_region_is_cached_until_the_rebuild_tick(region_mode, monkeypatch):
    """形状采样按节拍重建：节拍内重复 apply 不重新采样（10ms 档不许每次全量扫）。

    节拍是 ``REGION_REBUILD_MS`` 的**真实墙钟**（``time.monotonic()``），所以"同一
    拍"只能由注入的时钟定义：用真时钟时，两次 apply 之间只要被调度/GC 拖过 100ms，
    旧断言就会把"真的过了节拍"读成"同拍重采样"（分片全量里实测 2 == 1）。
    """
    class _Clock:
        def __init__(self, value: float) -> None:
            self.value = value

        def monotonic(self) -> float:
            return self.value

    clock = _Clock(1000.0)
    monkeypatch.setattr(pp, "time", clock)

    win = _body_window(transparent=False)
    ctl = pp.QtPerPixelInputController(win)
    ctl._apply_through(False)
    first = len(region_mode.created)
    assert first == 1, "首拍必须真采样一次（否则下面「不重建」恒真）"

    ctl._apply_through(False)                       # 同一时刻：沿用上一份形状
    assert len(region_mode.created) == first, "节拍内重采样等于每 tick 全量扫 alpha"

    clock.value += (ctl.REGION_REBUILD_MS - 1) / 1000.0   # 差 1ms 到节拍：仍缓存
    ctl._apply_through(False)
    assert len(region_mode.created) == first, "节拍未到就重建 = 白扫一遍 alpha"

    clock.value += 1 / 1000.0                       # 正好到节拍边界（判据是 >=）
    ctl._apply_through(False)
    assert len(region_mode.created) > first, "过了节拍必须重建形状"


# ------------------------------------------------------------------ 回退
def test_create_failure_falls_back_to_the_window_flag(region_mode):
    """建区域失败：立刻退回整窗开关（今天的行为），不许出现"两头都没设"的状态。"""
    region_mode.fail = "create"
    win = _body_window(transparent=True)
    ctl = pp.QtPerPixelInputController(win)
    ctl._apply_through(True)

    assert (FLAG, True) in win.handle.calls
    assert ctl._region_unavailable is True


def test_recreated_native_window_replays_the_region(region_mode):
    """平台重建原生窗口（新 XID）：必须真重放区域。

    新窗口上没有输入形状 = 整窗可点 = 吞掉桌面点击，这是发布阻断级的失败方向，
    所以不能信 `_region_state` 缓存（与整窗路径的 `recreated` 同款防御）。
    """
    win = _body_window(transparent=False)
    ctl = pp.QtPerPixelInputController(win)
    ctl._apply_through(False)
    applied = len(region_mode.sets)

    win.handle.win_id = 9999          # ← 平台重建：XID 变了
    ctl._apply_through(False)
    assert len(region_mode.sets) == applied + 1, "句柄变化必须重放，不许走缓存短路"
    assert region_mode.sets[-1][0] == 9999


def test_fallback_is_terminal(region_mode):
    """回退是终态：之后每拍都不再去碰 XFixes（死路上反复试只是浪费）。"""
    region_mode.fail = "create"
    win = _body_window(transparent=True)
    ctl = pp.QtPerPixelInputController(win)
    ctl._apply_through(True)
    calls = len(region_mode.created)

    for _ in range(5):
        ctl._apply_through(True)
    assert len(region_mode.created) == calls


def test_stale_window_does_not_disable_region_mode():
    """窗口 XID 过期（平台重建中）：本拍退回整窗开关，但**不**判死区域模式。"""
    xin.reset_state()
    stale = _RecordingBackend(window_exists=False)
    xin.set_backend_for_tests(stale)

    win = _body_window(transparent=True)
    ctl = pp.QtPerPixelInputController(win)
    ctl._apply_through(True)

    assert ctl._region_unavailable is False, "XID 过期是瞬态，判死会让区域永不恢复"
    assert (FLAG, True) in win.handle.calls, "本拍必须退回整窗开关（宁多穿透不吞点击）"


# ------------------------------------------------------------------ 死代码
def test_non_linux_never_touches_the_region_backend(monkeypatch):
    """非 Linux：区域这段是死代码，一个后端调用都不该发生。"""
    monkeypatch.setattr(platform_facts, "is_linux", lambda: False)
    xin.reset_state()
    backend = _RecordingBackend()
    xin.set_backend_for_tests(backend)

    win = _body_window(transparent=True)
    ctl = pp.QtPerPixelInputController(win)
    ctl._apply_through(True)

    assert backend.created == []
    assert backend.sets == []


def test_legacy_window_region_follows_its_own_hit_test(region_mode):
    """legacy 单窗（无 sprites）：区域来自窗口自己的 ``_is_transparent_at``，不是整窗。

    这条是"不许两套判据"的接线侧证据：区域采样用的就是既有命中函数本身。
    """
    win = _body_window(transparent=False)
    win._is_transparent_at = lambda local: local.x() >= WIN_W // 2   # 只有左半可点
    ctl = pp.QtPerPixelInputController(win)
    ctl._apply_through(False)

    rects = region_mode.created[-1]
    assert rects, "左半不透明，区域不该是空的"
    assert all(rx + rw <= WIN_W // 2 for rx, _ry, rw, _rh in rects), (
        f"右半透明的格点不许进区域，实际 {rects}"
    )


def test_legacy_fully_transparent_window_yields_an_empty_region(region_mode):
    """全透明窗口即使目标态是"不穿透"，区域也为空——区域来自像素，不来自那个布尔。"""
    win = _body_window(transparent=True)
    ctl = pp.QtPerPixelInputController(win)
    ctl._apply_through(False)

    assert region_mode.created[-1] == ()


def test_sprites_drive_the_region(monkeypatch):
    """有 sprites 的窗口：区域来自精灵形状，不是整窗（否则透明区照样被吞）。"""
    monkeypatch.setattr(platform_facts, "is_linux", lambda: True)
    xin.reset_state()
    backend = _RecordingBackend()
    xin.set_backend_for_tests(backend)

    class _Sprite(QObject):
        visible = True

        def __init__(self) -> None:
            super().__init__()
            self.seen: list = []

        def rect(self):
            from PySide6.QtCore import QRect
            return QRect(10, 20, 8, 8)

        def paint_bounds(self):
            from PySide6.QtCore import QRect
            return QRect(10, 20, 8, 8)

        def alpha_at(self, point):
            self.seen.append(point)
            # 左半不透明、右半透明：区域必须只覆盖左半。
            return 255 if point.x() < 4 else 0

    win = _body_window(transparent=False)
    sprite = _Sprite()
    win.sprites = [sprite]
    ctl = pp.QtPerPixelInputController(win)
    ctl._apply_through(False)

    rects = backend.created[-1]
    assert rects, "精灵必须产生非空区域"
    xs = {rx for rx, _, _, _ in rects}
    assert min(xs) >= 10, f"区域必须落在精灵矩形内，实际 {rects}"
    assert max(xs) < 14, f"右半透明的格点不许进区域，实际 {rects}"
    assert win.testAttribute(ATTR) is False
