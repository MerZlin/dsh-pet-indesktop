# -*- coding: utf-8 -*-
"""合成窗置顶保活（issue #392：桌宠整体消失 / 置顶失效）。

归因（与本仓 2026-09-29 灵动岛置顶保活同一族，见
``docs/PR-REPORT-ISLAND-TOPMOST-2026-09-29.md``）：报告者证据里最有决定性的一条
是"对主合成窗调 ``SetWindowPos(hwnd, HWND_TOPMOST, …, SWP_NOMOVE|SWP_NOSIZE|
SWP_NOACTIVATE)`` 之后鱼出现了一次"——``SetWindowPos`` 不显示窗口，所以当时窗口
**本来就是可见且在画**，"绘制停摆"是 ``PrintWindow`` 抓分层窗拿到黑图的误判。
真正丢的是 **topmost 带的真实层级**（``WS_EX_TOPMOST`` 位仍是 1，Windows 的
"位"与"带内位置"本来就是两件事）。

岛在 2026-09-29 修过同一件事，当时明确把 overlay 留作"本批文件范围外"；本批
把同一套保活补到合成窗上：

- 原生原语复用 ``platform_win._set_windows_topmost``（``SetWindowPos``）；
- 触发点全部事件驱动、**不新增定时器/线程**：``showEvent``（延后一拍）、
  本进程窗口获得焦点、应用状态变 ``Active``、``bring_to_front()``（选宠）；
- 外部应用抢前台**不**重申（不跟开始菜单/全屏应用/第三方置顶工具抢 z 序）；
- 用户关了置顶（flags 里没有 ``WindowStaysOnTopHint``）**不**偷偷置顶。

纪律：断言监视 seam 与调用参数，不赌真实 z 序时序（真实平台上的是"带内次序"，
在本机不可复现 #392 的具体丢失路径，见交付报告）。
"""
from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import sys

import pytest
from PySide6.QtCore import QEvent, Qt
from PySide6.QtWidgets import QApplication, QWidget

from pet.overlay_window import OverlayWindow

app = QApplication.instance() or QApplication([])


def _settle(rounds: int = 4) -> None:
    """跑干净事件循环：``showEvent`` 里 ``singleShot(0)`` 的重申要一拍才落定。"""
    for _ in range(rounds):
        app.processEvents()
        app.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def _overlay() -> OverlayWindow:
    window = OverlayWindow()
    window._test_cleanup = True
    return window


def _drop(window: OverlayWindow) -> None:
    window.hide()
    window.close()
    window.deleteLater()
    _settle()


def _spy_native_reassert(monkeypatch) -> list:
    """监视合成窗调用平台层原生重申的 seam（记录被重申的窗口）。

    ``raising=False``：产品改动前该 seam 不存在，此时监视表为空——测试以
    "重申没有被触发"的断言失败作为红，而不是 ImportError。
    """
    from pet import overlay_window as overlay_mod

    calls: list = []
    monkeypatch.setattr(
        overlay_mod, "_native_reassert_topmost",
        lambda window: (calls.append(window), True)[1], raising=False)
    return calls


def test_overlay_reasserts_topmost_on_show(monkeypatch):
    """显示即保证真的在 topmost 带里（不止是位=1）。

    Qt 只在 flags **变化**时写一次 ``WS_EX_TOPMOST``；对已可见窗口 ``show()``
    是 no-op，所以"设置里保存一次/全屏避让恢复"都不足以把窗口真正插回带内。
    """
    window = _overlay()
    calls = _spy_native_reassert(monkeypatch)
    try:
        window.show()
        _settle()
        assert window in calls, "合成窗显示后未重申置顶"
    finally:
        _drop(window)


def test_overlay_reasserts_when_own_topmost_window_takes_focus(monkeypatch):
    """本进程 topmost 窗（聊天窗/设置窗/托盘菜单/岛气泡）被激活后把合成窗顶回去。

    合成窗与岛同为 ``WindowDoesNotAcceptFocus`` + ``WS_EX_NOACTIVATE``，从不被
    激活；Windows 又不通知"你被盖住了"，不重申就永远回不来。
    """
    window = _overlay()
    window.show()
    _settle()
    cover = QWidget()
    cover.setWindowFlags(Qt.WindowType.Tool | Qt.WindowType.WindowStaysOnTopHint)
    cover.show()
    try:
        if not hasattr(app, "focusWindowChanged"):  # Qt < 6.5
            import pytest

            pytest.skip("本 Qt 版本无 QGuiApplication.focusWindowChanged")
        calls = _spy_native_reassert(monkeypatch)
        app.focusWindowChanged.emit(cover.windowHandle())
        assert calls == [window], "本进程 topmost 窗激活后合成窗未重申置顶"
    finally:
        cover.hide()
        cover.deleteLater()
        _drop(window)


def test_overlay_reasserts_when_app_becomes_active(monkeypatch):
    """应用回到前台同样重申（焦点信号缺失的 Qt 版本由这条兜住）。"""
    window = _overlay()
    window.show()
    _settle()
    try:
        calls = _spy_native_reassert(monkeypatch)
        app.applicationStateChanged.emit(Qt.ApplicationState.ApplicationActive)
        assert calls == [window], "应用回到前台后合成窗未重申置顶"
    finally:
        _drop(window)


def test_overlay_does_not_fight_external_foreground(monkeypatch):
    """外部应用抢到前台不重申：不跟开始菜单/全屏应用/第三方置顶工具抢 z 序。"""
    window = _overlay()
    window.show()
    _settle()
    try:
        calls = _spy_native_reassert(monkeypatch)
        app.applicationStateChanged.emit(Qt.ApplicationState.ApplicationInactive)
        if hasattr(app, "focusWindowChanged"):
            app.focusWindowChanged.emit(None)
        assert calls == [], "外部应用进入前台时合成窗不应重申置顶"
    finally:
        _drop(window)


def test_hidden_overlay_stays_silent(monkeypatch):
    """隐藏即静默：不可见窗口不做无谓的 Win32 z 序写入。"""
    window = _overlay()
    window.hide()
    calls = _spy_native_reassert(monkeypatch)
    fallbacks: list = []
    monkeypatch.setattr(
        OverlayWindow, "raise_", lambda self: fallbacks.append(self))
    try:
        assert window.reassert_topmost() is False
        assert calls == [] and fallbacks == []
    finally:
        _drop(window)


def test_topmost_switch_off_is_not_overridden(monkeypatch):
    """用户关了置顶：显示时不许偷偷把窗口置顶（``on_top`` 开关是用户意愿）。"""
    window = _overlay()
    window.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, False)
    calls = _spy_native_reassert(monkeypatch)
    try:
        window.show()
        _settle()
        assert calls == [], "关掉置顶后显示仍重申了置顶"
    finally:
        _drop(window)


def test_bring_to_front_reasserts_native_topmost(monkeypatch):
    """选宠/换屏把这只抬到前面时，必须真的插回带内（``raise_()`` 只在带内重排）。"""
    window = _overlay()
    window.show()
    _settle()
    try:
        calls = _spy_native_reassert(monkeypatch)
        window.bring_to_front()
        assert calls == [window], "bring_to_front 未走原生置顶重申"
    finally:
        _drop(window)


@pytest.mark.skipif(sys.platform != "win32", reason="原生置顶重申走 Windows HWND 原语")
def test_native_reassert_uses_platform_primitive(monkeypatch):
    """原生路径落到 ``platform_win._set_windows_topmost``（不自己拼 Win32）。"""
    from pet import platform_win
    from pet.overlay_window import _native_reassert_topmost

    window = _overlay()
    seen: list = []
    monkeypatch.setattr(
        platform_win, "_set_windows_topmost",
        lambda hwnd, on, **kwargs: (seen.append((hwnd, on)), 1)[1])
    try:
        assert _native_reassert_topmost(window) is True
        assert seen == [(int(window.winId()), True)]
    finally:
        _drop(window)


def test_overlay_keeps_topmost_and_non_activating_flags():
    """旗标口径不动：修 z 序不回退成"可激活窗口"（激活会抢用户键盘焦点）。"""
    window = _overlay()
    try:
        flags = window.windowFlags()
        assert flags & Qt.WindowType.WindowStaysOnTopHint
        assert flags & Qt.WindowType.WindowDoesNotAcceptFocus
        assert window.testAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
    finally:
        _drop(window)
