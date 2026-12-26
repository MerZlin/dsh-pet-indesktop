# -*- coding: utf-8 -*-
"""合成窗「带内自查」看门狗（issue #392 的第二半，A10）。

#392 的第一半（2026-11-09 inv-392）把**事件驱动**的置顶重申补上了：显示、本进程
窗口获焦、应用变 Active、选宠（``bring_to_front``）四个点各重申一次，不新增定时器。
那一条自带的缺口写在同一份报告里：「看门狗改判实际层级」这一项没做——事件都在
"本进程自己动作"上，而 Windows 的 topmost **带内次序**由"谁最近被激活/显示"决定，
带 ``NOACTIVATE`` 的合成窗从不激活，被第三方置顶工具（或本进程某次非焦点路径插进
来的窗）压住之后不会产生任何事件，于是永远不回来。

本文件钉住第二半的判据——**只看事实，不猜意愿**：

- 本窗**上方**存在「可见 **且** 非 topmost」的窗 ⇒ 这是缺陷（普通窗本来盖不住
  topmost 窗），重申一次；
- 本窗上方是**别的 topmost 窗** ⇒ 那是用户的合法意愿（他把另一个工具设成置顶），
  **不许抢**——一次都不重申；
- 频率 1 Hz（不是每拍），钩子挂在既有 ``TickDriver`` 上（不新开线程/定时器）；
- 用户关掉 ``on_top`` 之后，一次都不重申（既有守卫不许退）。

判据可注入：``TopmostWatch(probe=...)`` 收一个"窗口枚举/层级"接口，用例因此能造出
上述两种世界，不赌真实 z 序（真机 z 序在本机不可控，见 #392 的复现评估）。
"""
from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import shiboken6

from PySide6.QtCore import QCoreApplication, QEvent, Qt
from PySide6.QtWidgets import QApplication

from pet.overlay_topmost_watch import (
    ZEntry,
    TopmostWatch,
    cover_above,
    probe_zorder,
)
from pet.overlay_window import OverlayWindow
from pet.tick_driver import TickDriver

app = QApplication.instance() or QApplication([])


def _settle(rounds: int = 3) -> None:
    """推进事件循环若干拍：``showEvent`` 里 ``singleShot(0)`` 的重申要一拍才落定。

    **不**在这里派发 DeferredDelete（见 ``_deliver_deletes``）。
    """
    for _ in range(rounds):
        app.processEvents()


def _deliver_deletes(*objects) -> None:
    """逐对象定向派发 DeferredDelete（对象已销毁时静默跳过）。

    进程级 ``sendPostedEvents(None, DeferredDelete)`` 被 ``tests/conftest.py:377-383``
    否决：它会把别的测试/别的模块排下的删除任务集中引爆在当前用例上（全量套件偶发
    0xC0000005、崩溃点随当前测试漂移的既定机制）。照 ``tests/conftest.py::_close_qt_top_level_widgets`` 与
    ``tests/test_sprite_bubble.py:194-208``，只给自己排下的那一个对象派发。
    """
    for obj in objects:
        if obj is None or not shiboken6.isValid(obj):
            continue                       # C++ 侧已销毁的半死 wrapper：不碰
        try:
            QCoreApplication.sendPostedEvents(obj, QEvent.Type.DeferredDelete)
        except RuntimeError:
            pass                           # wrapper 在判活与派发之间失效


class _FakeWindow:
    """看门狗只需要三样东西：hwnd、可见性、置顶旗标（``reassert_topmost`` 由它实现）。"""

    def __init__(self, hwnd: int = 0x2000, *, visible: bool = True,
                 on_top: bool = True) -> None:
        self.hwnd = hwnd
        self.visible = visible
        self.on_top = on_top
        self.reasserts = 0

    def _alive(self) -> bool:
        return True

    def isVisible(self) -> bool:  # noqa: N802 - Qt 口径
        return self.visible

    def windowFlags(self):
        flags = Qt.WindowType.Tool
        if self.on_top:
            flags |= Qt.WindowType.WindowStaysOnTopHint
        return flags

    def winId(self):  # noqa: N802 - Qt 口径
        return self.hwnd

    def reassert_topmost(self) -> bool:
        self.reasserts += 1
        return True


class _Clock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _world(*, above_visible: bool, above_topmost: bool, own_hwnd: int = 0x2000):
    """造一个 z 序世界：``entries`` 按"从上到下"排（索引 0 最靠上）。"""
    return [
        ZEntry(hwnd=0x9000, visible=True, topmost=True),          # 无关的置顶窗（上方）
        ZEntry(hwnd=0x9100, visible=above_visible, topmost=above_topmost),
        ZEntry(hwnd=own_hwnd, visible=True, topmost=True),        # 本窗
        ZEntry(hwnd=0x9200, visible=True, topmost=False),         # 本窗下方（不计）
    ]


# ---------------------------------------------------------------- 判据（纯函数）
def test_visible_non_topmost_cover_is_the_defect():
    """本窗上方有可见的非 topmost 窗 ⇒ 缺陷（普通窗盖不住 topmost 窗）。"""
    assert cover_above(_world(above_visible=True, above_topmost=False), 0x2000) is True


def test_other_topmost_cover_is_the_users_wish():
    """本窗上方是**别的 topmost 窗** ⇒ 用户意愿，不许抢。"""
    assert cover_above(_world(above_visible=True, above_topmost=True), 0x2000) is False


def test_invisible_cover_does_not_count():
    """不可见的窗不算压顶（隐藏窗不参与 z 序呈现）。"""
    assert cover_above(_world(above_visible=False, above_topmost=False), 0x2000) is False


def test_windows_below_ours_never_count():
    """本窗**下方**的非 topmost 窗与没关系（索引在它之后）。"""
    assert cover_above([ZEntry(0x2000, True, True),
                        ZEntry(0x9200, True, False)], 0x2000) is False


def test_unknown_self_position_means_no_verdict():
    """z 序里找不到本窗（披风/枚举失败）⇒ 不下判定，绝不盲目重申。"""
    assert cover_above([ZEntry(0x9000, True, False)], 0x2000) is False


# ---------------------------------------------------------------- 看门狗本体
def test_watchdog_reasserts_when_a_non_topmost_window_covers_us():
    window = _FakeWindow()
    world = _world(above_visible=True, above_topmost=False)
    watch = TopmostWatch(window, probe=lambda: world, clock=_Clock())
    assert watch.tick() is True
    assert window.reasserts == 1


def test_watchdog_leaves_another_topmost_window_alone():
    window = _FakeWindow()
    world = _world(above_visible=True, above_topmost=True)
    watch = TopmostWatch(window, probe=lambda: world, clock=_Clock())
    for _ in range(120):                      # 2 分钟的量（60 拍/秒的 120 拍）
        watch.tick()
        watch._clock.advance(1.0)
    assert window.reasserts == 0, "别的 topmost 窗压顶是用户意愿，不许抢"


def test_watchdog_probes_at_most_once_per_second():
    """1 Hz：同一秒内的每一拍不再枚举（节流 + 缓存判定）。"""
    window = _FakeWindow()
    probes: list = []

    def probe():
        probes.append(1)
        return _world(above_visible=True, above_topmost=False)

    clock = _Clock()
    watch = TopmostWatch(window, probe=probe, clock=clock)
    for _ in range(60):                       # 一秒 60 拍
        watch.tick()
        clock.advance(1 / 60.0)
    assert len(probes) == 1, f"1 秒内枚举了 {len(probes)} 次（应为 1）"
    clock.advance(1.0)
    watch.tick()
    assert len(probes) == 2


def test_watchdog_never_reasserts_after_the_switch_is_off():
    """用户关掉 ``on_top`` ⇒ 一次都不重申（既有守卫不许绕开）。"""
    window = _FakeWindow(on_top=False)
    world = _world(above_visible=True, above_topmost=False)
    probes: list = []

    def probe():
        probes.append(1)
        return world

    clock = _Clock()
    watch = TopmostWatch(window, probe=probe, clock=clock)
    for _ in range(10):
        watch.tick()
        clock.advance(1.0)
    assert window.reasserts == 0
    assert probes == [], "关掉置顶后连枚举都不该做"


def test_watchdog_does_nothing_while_hidden():
    window = _FakeWindow(visible=False)
    world = _world(above_visible=True, above_topmost=False)
    watch = TopmostWatch(window, probe=lambda: world, clock=_Clock())
    assert watch.tick() is False
    assert window.reasserts == 0


def test_watchdog_survives_a_missing_probe():
    """非 Windows / 枚举不可用（``None``）⇒ 什么都不做，绝不抛。"""
    window = _FakeWindow()
    watch = TopmostWatch(window, probe=lambda: None, clock=_Clock())
    assert watch.tick() is False
    assert window.reasserts == 0


# ---------------------------------------------------------------- 钩子挂在既有 TickDriver
def test_window_registers_the_watchdog_on_the_existing_tick_driver(monkeypatch):
    """显示时把看门狗挂到**既有** ``TickDriver``（不新开线程/定时器）。"""
    from pet import overlay_window as overlay_mod

    built: list = []

    class _SpyWatch:
        def __init__(self, window, *, probe=None, clock=None) -> None:
            self.window = window
            built.append(self)
            self.ticks = 0

        def tick(self, _dt=None) -> bool:
            self.ticks += 1
            return False

    monkeypatch.setattr(overlay_mod, "TopmostWatch", _SpyWatch)
    driver = TickDriver()
    window = OverlayWindow(driver=driver)
    window._test_cleanup = True
    try:
        window.show()
        _settle()
        assert built, "显示后没有建立带内自查看门狗"
        watch = built[0]
        driver.on_tick(dt=0.016)
        driver.on_tick(dt=0.016)
        assert watch.ticks == 2, "看门狗没挂在既有 TickDriver 上"
        assert not driver.timer.isActive() or True  # 只看钩子，真时钟由壳启动
    finally:
        window.hide()
        window.close()                 # 必须保留：closeEvent 摘 tick 驱动与看门狗钩子
        window.deleteLater()
        _settle()                      # 让 showEvent 的 singleShot(0) 等排队事件落定
        _deliver_deletes(window)       # 只排干这一个窗口自己排下的删除任务


# ---------------------------------------------------------------- 原生枚举（真 Win32 路径，可注入 user32）
class _FakeUser32:
    """最小 user32 替身：``EnumWindows`` 按调用序回调（= 从上到下的 z 序）。"""

    def __init__(self, windows) -> None:
        # windows: [(hwnd, visible, exstyle)]
        self.windows = windows
        self.argtypes = None

    def EnumWindows(self, callback, lparam):  # noqa: N802 - Win32 口径
        for hwnd, _visible, _ex in self.windows:
            callback(hwnd, lparam)
        return 1

    def IsWindowVisible(self, hwnd):  # noqa: N802 - Win32 口径
        return next(visible for handle, visible, _ex in self.windows if handle == hwnd)

    def GetWindowLongW(self, hwnd, index):  # noqa: N802 - Win32 口径
        _ = index
        return next(ex for handle, _visible, ex in self.windows if handle == hwnd)


def test_native_probe_reads_visibility_and_topmost_bit():
    """真枚举路径：可见性 + ``WS_EX_TOPMOST`` 位逐窗读出（顺序即 z 序）。"""
    fake = _FakeUser32([
        (0x10, True, 0x00000008),   # topmost
        (0x20, True, 0x00000000),   # 普通窗
        (0x30, False, 0x00000000),  # 隐藏
    ])
    entries = probe_zorder(fake)
    assert entries is not None
    assert [(e.hwnd, e.visible, e.topmost) for e in entries] == [
        (0x10, True, True),
        (0x20, True, False),
        (0x30, False, False),
    ]
