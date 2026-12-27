# -*- coding: utf-8 -*-
"""合成窗「带内自查」看门狗（issue #392 的第二半，A10）。

## 为什么需要这一个模块

``pet/overlay_window.py`` 的 ``reassert_topmost()`` 已经有四个**事件驱动**的触发点
（显示、本进程窗口获焦、应用变 Active、选宠抬前），它们解决的是"本进程自己把自己
盖住"。剩下的缺口是**没有事件的那一半**：Windows 的 topmost **带内次序**由"谁最近
被激活/显示"决定，而合成窗带 ``WS_EX_NOACTIVATE`` 从不激活——被第三方置顶工具（或
任何不产生焦点事件的路径）压到带下之后，系统不会给"你被盖住了"的通知，于是永不
回位（用户看到的就是"桌宠整体消失"，见 ``docs/PR-REPORT-ISLAND-TOPMOST-2026-09-29.md``
与 ``.scratch/45-release/fragments/inv-392.md`` 的"看门狗改判实际层级"一项）。

## 判据（只看事实，不猜意愿）

**只在真的检测到「本窗上方存在可见且非 topmost 的窗」时才重申一次。**

- 「可见 + 非 topmost」的窗压在本窗上方 = 缺陷：普通窗本来盖不住 topmost 窗，
  出现这个形态说明本窗已经掉出 topmost 带；
- 本窗上方是**别的 topmost 窗** = 用户的合法意愿（他自己把另一个工具设成置顶）。
  **不许抢**——反过来重排会把用户正在看的置顶窗压下去，与"外部应用抢前台不重申"
  是同一条产品红线；
- 本窗不在 z 序里（枚举失败/被披风）= 没有判定依据，什么都不做。

## 频率与成本

1 Hz（``Z_ORDER_SAMPLE_S``），不是每拍：按 60 拍/秒算，99% 的拍子只花一次
``time.monotonic()`` + 一次比较（实测 0.10 µs/拍），只有每秒那一拍真的去
``EnumWindows`` 逐窗读可见性与 ``WS_EX_TOPMOST``（本机实测见交付报告）。
钩子挂在**既有** ``TickDriver``（``add_tick_hook``）上——不新开线程、不新开定时器，
也就没有"多一路自己的时钟"。隐藏态与用户关掉 ``on_top`` 时**连枚举都不做**。

判据本身是纯函数（``cover_above``），枚举接口可注入（``TopmostWatch(probe=...)``），
所以用例能直接造出"非 topmost 压顶"与"别的 topmost 压顶"两种世界，不赌真实 z 序。
"""
from __future__ import annotations

import logging
import time
from typing import NamedTuple
from . import platform_facts

logger = logging.getLogger(__name__)

#: 带内自查的采样周期（秒）。1 Hz：足够快（人眼看"消失"的容忍在秒级），
#: 又足够慢（``EnumWindows`` 只在每秒那一拍付一次钱，见模块 docstring）。
Z_ORDER_SAMPLE_S = 1.0

#: ``GWL_EXSTYLE`` 与 ``WS_EX_TOPMOST``（Win32 常量；读扩展样式判"在不在置顶带里"）
_GWL_EXSTYLE = -20
_WS_EX_TOPMOST = 0x00000008


class ZEntry(NamedTuple):
    """z 序里的一个顶层窗：``hwnd`` + 是否可见 + 是否带 ``WS_EX_TOPMOST``。"""

    hwnd: int
    visible: bool
    topmost: bool


def probe_zorder(user32=None) -> list[ZEntry] | None:
    """枚举顶层窗的 z 序（从上到下）；拿不到返回 ``None``。

    ``EnumWindows`` 的回调顺序**就是** z 序：索引 0 是最靠上的窗。每项读两个事实
    ——``IsWindowVisible`` 与扩展样式里的 ``WS_EX_TOPMOST`` 位。这两件正是判据需要
    的全部信息，不需要 DWM 或窗口标题。

    ``user32`` 可注入（用例用最小替身走真解析路径，不碰真桌面）；非 Windows 且未
    注入替身时返回 ``None``（macOS/Linux 的 topmost 语义与 Windows 的"带"不同，
    这里不猜）。
    """
    if user32 is None:
        if not platform_facts.is_windows():
            return None
        try:
            import ctypes
            from ctypes import wintypes

            user32 = ctypes.windll.user32
            user32.EnumWindows.argtypes = [
                ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM),
                wintypes.LPARAM,
            ]
            user32.EnumWindows.restype = wintypes.BOOL
            user32.IsWindowVisible.argtypes = [wintypes.HWND]
            user32.IsWindowVisible.restype = wintypes.BOOL
            user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
            user32.GetWindowLongW.restype = ctypes.c_long
        except Exception:  # noqa: BLE001 - 拿不到 user32 就是没有判据
            logger.debug("置顶自查：无法准备 user32（本次不判定）", exc_info=True)
            return None
    handles: list[int] = []
    try:
        callback_type = _enum_callback_type()

        def _collect(hwnd, _lparam):
            handles.append(int(hwnd))
            return True

        callback = callback_type(_collect)
        if not user32.EnumWindows(callback, 0):
            return None
    except Exception:  # noqa: BLE001 - 枚举失败 = 没有判据，不许抛到 tick 里
        logger.debug("置顶自查：枚举顶层窗失败（本次不判定）", exc_info=True)
        return None
    entries: list[ZEntry] = []
    for hwnd in handles:
        try:
            visible = bool(user32.IsWindowVisible(hwnd))
            if not visible:
                # 不可见的窗在判据里永远不算数（``cover_above`` 要求 visible），
                # 所以省掉第二次系统调用：446 个顶层窗里隐藏的那一半不再各付一次
                # ``GetWindowLongW``。
                entries.append(ZEntry(hwnd, False, False))
                continue
            ex_style = int(user32.GetWindowLongW(hwnd, _GWL_EXSTYLE))
        except Exception:  # noqa: BLE001 - 单个窗读不到就跳过它，不作数
            continue
        entries.append(ZEntry(hwnd, True, bool(ex_style & _WS_EX_TOPMOST)))
    return entries


def _enum_callback_type():
    """``EnumWindows`` 的回调类型；ctypes 不可用时退回普通 callable。"""
    try:
        import ctypes
        from ctypes import wintypes

        return ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)
    except Exception:  # noqa: BLE001 - 非 Windows：替身 user32 只按普通调用走
        return lambda fn: fn


def cover_above(entries, hwnd: int) -> bool:
    """本窗**上方**是否存在「可见且非 topmost」的窗（判据的唯一实现）。

    ``entries`` 是 ``probe_zorder`` 的顺序（索引 0 最靠上）。走到本窗就停：下方
    的窗与"本窗被压住"无关。本窗不在表里（枚举失败 / 被披风）⇒ ``False``——
    没有判据时不动手，宁可少一次重申，也不盲目重排 z 序。
    """
    if not entries:
        return False
    own = None
    for index, entry in enumerate(entries):
        if int(entry.hwnd) == int(hwnd):
            own = index
            break
    if own is None:
        return False
    return any(entry.visible and not entry.topmost for entry in entries[:own])


class TopmostWatch:
    """带内自查看门狗（一张合成窗一个实例）。

    ``tick(dt)`` 由 ``TickDriver`` 每拍调用一次；内部按 ``interval_s`` 节流，
    只有跨过周期才真的枚举 z 序。三个早退（隐藏 / 用户关了置顶 / 枚举不可用）
    都在枚举之前，所以"不适用"的世界里零系统调用。
    """

    def __init__(self, window, *, probe=None, clock=None,
                 interval_s: float = Z_ORDER_SAMPLE_S) -> None:
        self._window = window
        self._probe = probe or probe_zorder
        self._clock = clock or time.monotonic
        self._interval_s = max(0.0, float(interval_s))
        self._last_probe_at: float | None = None
        #: 最近一次判定的结果（True = 上方有非 topmost 压顶）；诊断/用例用
        self.last_verdict: bool | None = None
        #: 累计重申次数（诊断；生产日志不逐次打）
        self.reasserts = 0

    @property
    def window(self):
        return self._window

    def tick(self, _dt=None) -> bool:
        """一次自查（``TickDriver`` 钩子）；返回本拍是否真的重申了置顶。"""
        now = self._clock()
        last = self._last_probe_at
        if last is not None and (now - last) < self._interval_s:
            return False
        # 节流放在最前面：99% 的拍子在上面几行就返回（一次时钟读 + 一次比较）。
        # 时间戳在"适不适用"判定之前落账，于是隐藏 / 关掉置顶的窗口也只按 1 Hz
        # 付一次旗标读，而不是每拍都读。
        self._last_probe_at = now
        window = self._window
        if not self._watchable(window):
            return False
        try:
            entries = self._probe()
        except Exception:  # noqa: BLE001 - 探针抛错不许打断 tick
            logger.debug("置顶自查：枚举抛错（本次不判定）", exc_info=True)
            return False
        if entries is None:
            return False
        verdict = cover_above(entries, self._hwnd(window))
        self.last_verdict = verdict
        if not verdict:
            return False
        # 重申本身自己带两道守卫（隐藏态 / 用户关掉置顶）：这里不重复判断，
        # 也不绕开它——关掉 on_top 之后连枚举都不会发生（见 _watchable）。
        reassert = getattr(window, "reassert_topmost", None)
        if not callable(reassert):
            return False
        reassert()
        self.reasserts += 1
        logger.info("合成窗被非置顶窗压住（z 序上方），已重申置顶")
        return True

    @staticmethod
    def _hwnd(window) -> int:
        try:
            return int(window.winId())
        except Exception:  # noqa: BLE001 - 窗口已销毁
            return 0

    @staticmethod
    def _watchable(window) -> bool:
        """这扇窗现在值得自查吗（隐藏 / 关掉置顶 / 已销毁都不值得）。"""
        alive = getattr(window, "_alive", None)
        if callable(alive):
            try:
                if not alive():
                    return False
            except Exception:  # noqa: BLE001 - 半销毁窗口按"不查"处理
                return False
        try:
            if not window.isVisible():
                return False
        except Exception:  # noqa: BLE001
            return False
        try:
            from PySide6.QtCore import Qt

            if not (window.windowFlags() & Qt.WindowType.WindowStaysOnTopHint):
                return False
        except Exception:  # noqa: BLE001 - 读不到旗标就不动
            return False
        return True
