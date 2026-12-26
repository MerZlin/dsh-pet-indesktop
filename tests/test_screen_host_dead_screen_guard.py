# -*- coding: utf-8 -*-
"""屏集合里残留"已销毁的 QScreen"时，取数必须跳过它而不是当场崩。

实机缺陷（本文件钉住的回归，2026-11-21 00:58:50）：全屏状态切换 →
``_show_all_hosts`` → ``OverlayWindow.showEvent`` → ``_feed_dpr`` →
``_feed_sprite_dpr`` → ``_sprite_screen`` → ``_screen_of_sprite`` →
``_screen_at_global`` 这条链上抛

    RuntimeError: libshiboken: Internal C++ object (PySide6.QtGui.QScreen)
    already deleted

屏断开/驱动重置/拓扑变化时，Qt 可能先析构 QScreen 的 C++ 侧，而
``screenRemoved`` 晚一步到达（``hosts.py`` 才据此剪 ``_screen_list``），于是壳
持有的那张表里短暂留着"包装还在、对象已死"的引用。``availableGeometry()`` 一被
取数就抛，整条 DPR 喂数链当场中断——用户可见表现是几何与夹取失效，探头姿态把
角色放到屏幕外。

判据两条：
1. ``_screens()`` **只返回活屏**，失效对象被跳过（且不改 ``_screen_list`` 本身：
   那张表与 ``_hosts`` 一对一，剪项会让 ``host.screen`` 悬垂，屏的增删仍由
   ``hosts.py`` 单点负责）；
2. ``_screen_at_global`` 在这种半死状态下**不抛**，并返回那块活屏。

存活判据由 ``geometry._screen_alive`` 单点给出（生产实现是 ``shiboken6.isValid``）。
本文件把那个判据换成一个可预测的替身：要测的是"过滤与回退"这两条语义，不是
shiboken 自身，也不该要求 CI 上有真屏（offscreen 平台没有 QScreen）。
"""
from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QPointF, QRect
from PySide6.QtGui import QGuiApplication

from pet.screen_host import geometry
from pet.screen_host.geometry import ScreenGeometry


class _HalfDeadScreen:
    """包装还在、C++ 对象已死的 QScreen 替身：任何几何取数都抛实机那条异常。"""

    def __init__(self, rect=None):
        self._rect = rect or QRect(0, 0, 1920, 1040)

    def availableGeometry(self):  # noqa: N802 - 模拟 Qt 命名
        raise RuntimeError(
            "Internal C++ object (PySide6.QtGui.QScreen) already deleted.")

    def devicePixelRatio(self):  # noqa: N802 - 模拟 Qt 命名
        raise RuntimeError(
            "Internal C++ object (PySide6.QtGui.QScreen) already deleted.")


class _LiveScreen:
    """活屏替身：``availableGeometry`` 正常给出矩形（与 QScreen 同签名）。"""

    def __init__(self, rect):
        self._rect = rect

    def availableGeometry(self):  # noqa: N802 - 模拟 Qt 命名
        return QRect(self._rect)

    def devicePixelRatio(self):  # noqa: N802 - 模拟 Qt 命名
        return 1.0


class _Host(ScreenGeometry):
    """最小宿主：只带几何层真正读的那几个字段（屏集合由壳持有）。"""

    def __init__(self, screens):
        self._screen_list = list(screens)
        self._initial_screen = screens[-1] if screens else None
        self._screen = self._initial_screen


@pytest.fixture()
def predictable_alive(monkeypatch):
    """把存活判据换成"不是半死替身就算活"，让用例与平台无关。"""
    monkeypatch.setattr(
        geometry, "_screen_alive",
        lambda screen: not isinstance(screen, _HalfDeadScreen))


def test_screens_skips_the_deleted_qscreen(predictable_alive):
    """失效屏不进结果，活屏照旧返回——这就是修复前会崩的那一次取数。"""
    dead = _HalfDeadScreen()
    live = _LiveScreen(QRect(0, 0, 1920, 1040))
    host = _Host([dead, live])

    assert host._screens() == [live]
    # 读时过滤，不改壳持有的那张表：剪项属于 hosts 的 screenRemoved 路径
    assert host._screen_list == [dead, live]


def test_screen_at_global_survives_a_deleted_qscreen(predictable_alive):
    """``_screen_at_global`` 落在活屏的可用区上 → 返回活屏，且一次异常都不抛。"""
    dead = _HalfDeadScreen()
    live = _LiveScreen(QRect(0, 0, 1920, 1040))
    host = _Host([dead, live])

    assert host._screen_at_global(QPointF(960.0, 520.0)) is live


def test_all_screens_dead_never_hands_a_dead_screen_downstream(predictable_alive):
    """全都半死时结果里不含任何失效对象（回退到活屏枚举，offline 下可以是空）。"""
    host = _Host([_HalfDeadScreen(), _HalfDeadScreen()])

    screens = host._screens()
    assert not any(isinstance(s, _HalfDeadScreen) for s in screens)
    # 回退分支只认 Qt 当前枚举里的活屏——offscreen 下没有屏，因此这里是空列表
    assert all(s in QGuiApplication.screens() for s in screens)


# ---------------------------------------------------------------- 屏归属入口
# 2026-11-21 追加：``_screen_of_sprite`` 是 DPR/几何链的入口，它在两条分支里
# 曾直接返回候选屏——host/sprite 缺失时返回 ``_initial_screen``、多窗时返回
# ``host.screen``。这两个值都可能是"包装还在、C++ 已析构"的那一个，下游
# 第一件事就是取 DPR，于是整条链当场抛错。上面的 ``_screen_at_global`` 只覆盖
# 了单窗按身体中心归属的分支，这里补住另外两条。

class _Sprite:
    def body_rect(self):
        return QRect(10, 10, 20, 20)


class _SpriteHost(_Host):
    """只测 ``_screen_of_sprite`` 的无宿主分支。"""

    _main_host = None

    def _host_of(self, sprite):
        return None

    def _active_multi(self):
        return False


class _Overlay:
    def geometry(self):
        return QRect(0, 0, 1920, 1040)


class _HostScreen:
    def __init__(self, screen):
        self.screen = screen
        self.overlay = _Overlay()


class _MultiSpriteHost(_SpriteHost):
    """多窗形态：宿主自己的屏已失效，活屏表里还有一块。"""

    def _active_multi(self):
        return True

    def _host_of(self, sprite):
        return self._main_host


def test_screen_of_sprite_never_returns_a_dead_initial_screen(predictable_alive):
    """没有宿主可按身体中心归属时，不能把失效的 initial_screen 交出去。"""
    dead = _HalfDeadScreen()
    live = _LiveScreen(QRect(0, 0, 1920, 1040))
    host = _SpriteHost([dead, live])
    host._initial_screen = dead

    assert host._screen_of_sprite(_Sprite()) is live


def test_screen_of_sprite_falls_back_when_the_host_screen_is_dead(predictable_alive):
    """多窗宿主自己的屏失效时，必须按身体中心重新归属到活屏。"""
    dead = _HalfDeadScreen()
    live = _LiveScreen(QRect(0, 0, 1920, 1040))
    host = _MultiSpriteHost([dead, live])
    host._main_host = _HostScreen(dead)

    assert host._screen_of_sprite(_Sprite()) is live
