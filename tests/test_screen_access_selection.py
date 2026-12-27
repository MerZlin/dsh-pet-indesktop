# -*- coding: utf-8 -*-
"""「助手看图 / 看看屏幕」的选屏判据：从哪块屏发起就抓哪块屏。

这是**第二条抓屏通路**。第一条（快捷识屏，``ScreenCaptureController``）在 W23
里已经改成"按发起位置现取"，本文件钉的是另一条：助手回合的抓屏适配器
``pet/chat/screen_access.py::QtScreenAccess``。它曾经在 ``_screen()`` 里直接
``return QGuiApplication.primaryScreen()``——在副屏上让助手看一眼屏幕，抓回来的
是主屏的内容，与 W23 修掉的是同一个缺陷。

判据与 W23 同一口径：**发起这一次抓屏的位置**＝光标所在屏
（``QGuiApplication.screenAt(QCursor.pos())``）；每次 ``capture()`` 现取、不把上一轮
的结论留在实例上；问不出来才回落主屏。构造期注入 ``screen_getter`` 仍然钉死
（既有用例与真机探针靠它），不受光标影响。

本机只有一块 2560×1440 屏，**真实双屏无法验证**：这里只替换"光标当下在哪块屏"
这一个显示/光标边界（Qt 的两个静态入口），替身屏在 geometry / devicePixelRatio /
name 上各不相同，因此"抓到哪块屏"能从行为里读出来。它证明判据落在发起位置、且
每次抓屏都现取；不证明真机跨屏的抓帧内容与几何换算。
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

pytest.importorskip("PySide6")

from PySide6.QtCore import QPoint, QRect  # noqa: E402
from PySide6.QtGui import QColor, QCursor, QGuiApplication, QImage, QPainter  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from pet.assistant.screen import build_screen_access  # noqa: E402
from pet.chat.screen_access import QtScreenAccess  # noqa: E402

_PRIMARY_RECT = QRect(0, 0, 2560, 1440)
_SECONDARY_RECT = QRect(2560, 0, 1920, 1080)


@pytest.fixture(scope="module", autouse=True)
def qapp():
    return QApplication.instance() or QApplication([])


class _FakeScreen:
    """替身 QScreen：抓屏链路只读 geometry() / devicePixelRatio()。

    两块屏在这两项上各不相同（名字、原点、尺寸、DPR），所以"抓到哪块屏"能从
    行为里读出来，不必去读产品内部状态。
    """

    def __init__(self, name: str, rect: QRect, dpr: float = 1.0) -> None:
        self._name = name
        self._rect = QRect(rect)
        self._dpr = float(dpr)

    def name(self) -> str:  # noqa: D102
        return self._name

    def geometry(self) -> QRect:  # noqa: D102
        return QRect(self._rect)

    def devicePixelRatio(self) -> float:  # noqa: N802 - 对齐 Qt 命名
        return self._dpr


def _primary() -> _FakeScreen:
    return _FakeScreen("PRIMARY", _PRIMARY_RECT, 1.0)


def _secondary() -> _FakeScreen:
    return _FakeScreen("SECONDARY", _SECONDARY_RECT, 1.5)


def _grab(screen: _FakeScreen) -> QImage:
    """按这块屏的设备像素造一张能区分的图（DPR 1.5 就是 2880×1620）。"""
    rect = screen.geometry()
    dpr = screen.devicePixelRatio()
    image = QImage(
        int(round(rect.width() * dpr)),
        int(round(rect.height() * dpr)),
        QImage.Format.Format_RGB32,
    )
    image.fill(QColor(255, 255, 255))
    painter = QPainter(image)
    painter.fillRect(0, 0, image.width() // 2, image.height() // 2, QColor(220, 30, 30))
    painter.end()
    return image


@pytest.fixture
def cursor_screen(monkeypatch):
    """「光标当下在哪块屏」的探针（真产品路径，只替换 Qt 那两个静态入口）。

    用法：``cursor_screen.screen = 某块替身屏``。``asked`` 记下产品拿去问
    ``screenAt`` 的那个点——判据必须是**光标位置**。置 ``screen = None`` 表示
    "问不出屏"；``screenAt`` 抛错由 ``broken=True`` 表达。
    """
    box = SimpleNamespace(screen=None, asked=[], broken=False)

    def _screen_at(pos):
        box.asked.append(QPoint(pos))
        if box.broken:
            raise RuntimeError("screenAt boom")
        return box.screen

    monkeypatch.setattr(QCursor, "pos", staticmethod(lambda: QPoint(3000, 500)))
    monkeypatch.setattr(QGuiApplication, "screenAt", staticmethod(_screen_at))
    return box


class _FakeHider:
    def hide_all(self) -> int:  # noqa: D102
        return 1

    def restore_all(self) -> int:  # noqa: D102
        return 1


class _Rig:
    """一套抓屏适配器 + 观测量：抓帧器与等帧器各自收到了哪块屏。"""

    def __init__(self, factory=QtScreenAccess, **kwargs) -> None:
        self.grabbed: list = []
        self.settles: list = []
        self.access = factory(
            hider_factory=_FakeHider,
            grabber=self._grab,
            settler=lambda screen: self.settles.append(screen),
            **kwargs,
        )

    def _grab(self, screen):
        self.grabbed.append(screen)
        return _grab(screen)


# ----------------------------------------------------- 从哪块屏发起就抓哪块屏


def test_the_capture_goes_to_the_screen_under_the_cursor(qapp, cursor_screen):
    """副屏上发起"看看屏幕"就抓副屏（判据是发起位置，不是主屏）。

    冻结帧与等帧器必须是**同一块**屏：各拿一块时，抓着 A 屏的内容却按 B 屏的
    尺寸做选区裁剪，坐标与像素对不上。
    """
    secondary = _secondary()
    cursor_screen.screen = secondary

    rig = _Rig()
    frame = rig.access.capture(None)

    assert rig.grabbed == [secondary], "抓帧必须落在发起抓屏的那块屏上"
    assert rig.settles == [secondary], "等帧也必须在同一块屏上"
    assert (frame.width, frame.height) == (2880, 1620), "抓回来的图是副屏的设备像素（1.5×1920×1080）"
    assert (frame.full_width, frame.full_height) == (2880, 1620), "整屏尺寸同样来自副屏"


def test_the_screen_lookup_is_keyed_on_the_cursor_position(qapp, cursor_screen):
    """查找键必须是**光标位置**：换成屏幕原点之类"看起来也行"的点就又是一次主屏抓屏。"""
    cursor_screen.screen = _secondary()

    rig = _Rig()
    rig.access.capture(None)

    assert cursor_screen.asked == [QCursor.pos()], "必须拿 QCursor.pos() 去问 screenAt"


def test_the_assistant_turn_access_uses_the_same_rule(qapp, cursor_screen):
    """助手回合的适配器（``AssistantScreenAccess``）走同一判据，不是自己一份主屏抓屏。"""
    secondary = _secondary()
    cursor_screen.screen = secondary

    rig = _Rig(factory=build_screen_access)
    assert rig.access is not None
    rig.access.capture(None)
    rig.access.close()

    assert rig.grabbed == [secondary]


def test_every_capture_resolves_the_screen_again(qapp, cursor_screen):
    """换屏后不吃旧缓存：同一个适配器上的第二张按**当刻**的发起位置重新判定。

    适配器是回合级对象，但一个回合里可以被"看看屏幕"调多次；把首轮结果留在实例里
    就等于首轮那块屏钉死到回合结束。
    """
    first = _primary()
    cursor_screen.screen = first

    rig = _Rig()
    rig.access.capture(None)

    second = _secondary()
    cursor_screen.screen = second
    rig.access.capture(None)

    assert [screen.name() for screen in rig.grabbed] == ["PRIMARY", "SECONDARY"]
    assert rig.grabbed[1] is second, "上一轮那块 QScreen 不许被复用"
    assert rig.settles == [first, second]


def test_the_crop_takes_the_dpr_of_the_screen_that_was_captured(qapp, cursor_screen):
    """裁剪按**这块**屏的 DPR 换算：1.5 的屏上 20×20 逻辑选区必须落成 30×30 设备像素。"""
    cursor_screen.screen = _secondary()          # dpr 1.5

    rig = _Rig()
    frame = rig.access.capture((100, 100, 120, 120))

    assert frame.region == (100, 100, 120, 120)
    assert (frame.width, frame.height) == (30, 30)


# --------------------------------------------------------------- 回落与注入


def test_an_unresolvable_cursor_screen_falls_back_to_the_primary(qapp, cursor_screen):
    """光标问不出屏（两屏之间的缝、无桌面会话）时回落主屏——失败也要能抓。"""
    cursor_screen.screen = None

    rig = _Rig()
    rig.access.capture(None)

    assert rig.grabbed == [QGuiApplication.primaryScreen()]


def test_a_broken_screen_lookup_falls_back_to_the_primary_instead_of_failing(qapp, cursor_screen):
    """解析自身抛错同样只回落，不许把一次"看看屏幕"变成失败。"""
    cursor_screen.broken = True

    rig = _Rig()
    rig.access.capture(None)

    assert rig.grabbed == [QGuiApplication.primaryScreen()]


def test_an_injected_screen_getter_stays_pinned(qapp, cursor_screen):
    """构造期注入 ``screen_getter`` ＝钉死（既有用例与真机探针靠它），不受光标影响。"""
    fixed = _primary()
    cursor_screen.screen = _secondary()

    rig = _Rig(screen_getter=lambda: fixed)
    rig.access.capture(None)
    rig.access.capture(None)

    assert rig.grabbed == [fixed, fixed]
