# -*- coding: utf-8 -*-
"""「快速识屏」的选屏判据：从哪块屏发起就抓哪块屏，换屏后不吃旧缓存。

产品链路里"抓哪块屏"只有一个决定点，就是 ``controller.start()`` 里
``self._screen = self._resolve_screen()`` 的返回值；它此后被冻结帧（grabber）、
覆盖层（overlay_factory）、等帧器（settler）与裁剪（``_screen_dpr()``）共用。
这个决定点曾经有两条毛病，本文件各钉一条：

1. 默认取 ``primaryScreen()``：在副屏上发起截屏，抓到的却是主屏的内容；
2. 首轮解析结果被写回 ``self._screen``，下次 ``_resolve_screen()`` 直接返回它：
   控制器是长期对象（``actions_for`` 缓存在宿主上，一次截图跨菜单寿命），于是
   首轮那块屏钉到进程退出——换屏后复用的还是上一轮的 ``QScreen``（显示器拔掉
   或换分辨率后，那就是一块已经不存在的屏）。

判据是**发起这一次截屏的位置**＝光标所在屏（``QGuiApplication.screenAt(
QCursor.pos())``）。本机只有一块 2560×1440 屏，**真实双屏无法验证**：这里只替换
"光标当下在哪块屏"这一个**显示/光标边界**（Qt 的两个静态入口），替身屏在
geometry / devicePixelRatio / name 上各不相同，因此"抓到哪块屏"能从行为里读出来。
它证明的是判据落在发起位置、且每次采集都现取；不证明真机跨屏的抓帧内容与几何
换算（见交付报告「未验证项」）。
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

pytest.importorskip("PySide6")

from PySide6.QtCore import QObject, QPoint, QRect, Signal  # noqa: E402
from PySide6.QtGui import QColor, QCursor, QGuiApplication, QImage, QPainter  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from pet.screen_capture import controller as controller_mod  # noqa: E402
from pet.screen_capture.controller import ScreenCaptureController  # noqa: E402
from pet.screen_capture.overlay import ACTION_OCR  # noqa: E402
from pet.screen_capture.session import CapturePhase, SelectionRect  # noqa: E402

_PRIMARY_RECT = QRect(0, 0, 2560, 1440)
_SECONDARY_RECT = QRect(2560, 0, 1920, 1080)


@pytest.fixture(scope="module", autouse=True)
def qapp():
    return QApplication.instance() or QApplication([])


class _FakeScreen:
    """替身 QScreen：选屏链路只读 geometry() / devicePixelRatio() / refreshRate()。

    两块屏在这三项上各不相同（名字、原点、尺寸、DPR），所以"抓到哪块屏"能从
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

    def refreshRate(self) -> float:  # noqa: N802 - 对齐 Qt 命名
        return 60.0


def _primary() -> _FakeScreen:
    return _FakeScreen("PRIMARY", _PRIMARY_RECT, 1.0)


def _secondary() -> _FakeScreen:
    return _FakeScreen("SECONDARY", _SECONDARY_RECT, 1.5)


@pytest.fixture
def cursor_screen(monkeypatch):
    """「光标当下在哪块屏」的探针（真产品路径，只替换 Qt 那两个静态入口）。

    用法：``cursor_screen.screen = 某块替身屏``。``asked`` 记下产品拿去问
    ``screenAt`` 的那个点——判据必须是**光标位置**，换成别的点就又是一次主屏截屏。
    置 ``screen = None`` 表示"问不出屏"；``screenAt`` 抛错由 ``broken=True`` 表达。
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


class _FakeOverlay(QObject):
    """替身覆盖层：只提供控制器要接的三个信号与 show/close。"""

    action_requested = Signal(str, object)   # (动作 id, SelectionRect)
    selection_cancelled = Signal(str)        # 取消理由

    def __init__(self, frame, screen) -> None:
        super().__init__()
        self.frame = frame
        self.screen = screen

    def show(self) -> None:  # noqa: D102
        pass

    def close(self) -> None:  # noqa: D102
        pass

    def pick(self, action, selection) -> None:  # noqa: D102
        self.action_requested.emit(action, selection)

    def cancel(self, reason: str = "esc") -> None:  # noqa: D102
        self.selection_cancelled.emit(reason)


def _frame(width: int = 240, height: int = 240) -> QImage:
    image = QImage(width, height, QImage.Format.Format_RGB32)
    image.fill(QColor(255, 255, 255))
    painter = QPainter(image)
    painter.fillRect(0, 0, width // 2, height // 2, QColor(220, 30, 30))
    painter.end()
    return image


class _Rig:
    """一套采集闭环 + 观测量：抓帧器、覆盖层、等帧器各自收到了哪块屏。"""

    def __init__(self, **kwargs) -> None:
        self.grabbed: list = []
        self.overlays: list[_FakeOverlay] = []
        self.settles: list = []
        self.captured: list[tuple] = []
        self.failed: list[str] = []
        self.controller = ScreenCaptureController(
            hider=_FakeHider(),
            grabber=self._grab,
            overlay_factory=self._overlay_factory,
            settler=lambda screen: self.settles.append(screen),
            **kwargs,
        )
        self.controller.captured.connect(self._on_captured)
        self.controller.failed.connect(self.failed.append)

    def _grab(self, screen):
        self.grabbed.append(screen)
        return _frame()

    def _overlay_factory(self, frame, screen):
        overlay = _FakeOverlay(frame, screen)
        self.overlays.append(overlay)
        return overlay

    def _on_captured(self, image, selection, action):
        self.captured.append((image, selection, action))

    @property
    def overlay(self) -> _FakeOverlay:
        return self.overlays[-1]


# ----------------------------------------------------- 从哪块屏发起就抓哪块屏


def test_the_capture_goes_to_the_screen_under_the_cursor(qapp, cursor_screen):
    """副屏上发起截屏就抓副屏（判据是发起位置，不是主屏）。

    冻结帧、覆盖层与等帧器必须是**同一块**屏：三者各拿一块时，冻结帧是 A 屏的内容、
    覆盖层却铺在 B 屏上，框出来的坐标与像素对不上。
    """
    secondary = _secondary()
    cursor_screen.screen = secondary

    rig = _Rig()
    assert rig.controller.start() is True

    assert rig.grabbed == [secondary], "抓帧必须落在发起截屏的那块屏上"
    assert rig.settles == [secondary], "等帧也必须在同一块屏上（刷新率取自它）"
    assert rig.overlay.screen is secondary, "覆盖层必须铺在被抓的那块屏上"
    assert rig.controller._screen is secondary
    assert rig.failed == []


def test_the_screen_lookup_is_keyed_on_the_cursor_position(qapp, cursor_screen):
    """查找键必须是**光标位置**：换成屏幕原点之类"看起来也行"的点就又是一次主屏截屏。"""
    cursor_screen.screen = _secondary()

    rig = _Rig()
    rig.controller.start()

    assert cursor_screen.asked == [QCursor.pos()], "必须拿 QCursor.pos() 去问 screenAt"


def test_the_real_cursor_seam_returns_a_real_qscreen(qapp):
    """真 Qt 路径（不替身）：单块屏的 offscreen 会话上也要问得出那块屏。"""
    assert controller_mod.screen_under_cursor() is QGuiApplication.screenAt(QCursor.pos())


# ------------------------------------------------------------- 换屏后不吃旧缓存


def test_every_capture_resolves_the_screen_again(qapp, cursor_screen):
    """换屏后缓存必须失效：同一次进程里第二张截图按**当刻**的发起位置重新判定。

    控制器是长期对象，把首轮结果留在 ``self._screen`` 里就等于首轮那块屏钉到进程
    退出——这条用例把两次采集之间的发起位置换成另一块屏，要求第二张完全不碰旧屏。
    """
    first = _primary()
    cursor_screen.screen = first

    rig = _Rig()
    assert rig.controller.start() is True
    rig.overlay.cancel("esc")
    assert rig.controller.phase is CapturePhase.IDLE

    second = _secondary()
    cursor_screen.screen = second
    assert rig.controller.start() is True

    assert [screen.name() for screen in rig.grabbed] == ["PRIMARY", "SECONDARY"]
    assert rig.grabbed[1] is second, "上一轮那块 QScreen 不许被复用"
    assert rig.settles == [first, second]
    assert rig.overlay.screen is second
    assert rig.controller._screen is second


def test_the_crop_takes_the_dpr_of_the_screen_that_was_captured(qapp, cursor_screen):
    """裁剪按**这块**屏的 DPR 换算：1.5 的屏上 20×20 逻辑选区必须落成 30×30 设备像素。

    复用旧屏的另一面：DPR 也跟着旧屏走时，副屏（1.5）上的选区会被按主屏（1.0）裁，
    截出来的图小一圈。
    """
    cursor_screen.screen = _secondary()          # dpr 1.5

    rig = _Rig()
    rig.controller.start()
    rig.overlay.pick(ACTION_OCR, SelectionRect(100, 100, 20, 20))

    image, _, _ = rig.captured[0]
    expected = SelectionRect(100, 100, 20, 20).device_rect(1.5)
    assert (image.width(), image.height()) == expected[2:]
    assert rig.controller.phase is CapturePhase.IDLE


# --------------------------------------------------------------- 回落与注入


def test_an_unresolvable_cursor_screen_falls_back_to_the_primary(qapp, cursor_screen):
    """光标问不出屏（两屏之间的缝、无桌面会话）时回落主屏——失败也要能截。"""
    cursor_screen.screen = None

    rig = _Rig()
    assert rig.controller.start() is True

    assert rig.grabbed == [QGuiApplication.primaryScreen()]
    assert rig.failed == []


def test_a_broken_screen_lookup_falls_back_to_the_primary_instead_of_failing(qapp, cursor_screen):
    """解析自身抛错同样只回落，不许把一次截图变成"点了没反应"。"""
    cursor_screen.broken = True

    rig = _Rig()
    assert rig.controller.start() is True

    assert rig.grabbed == [QGuiApplication.primaryScreen()]
    assert rig.failed == []


def test_an_injected_screen_stays_pinned(qapp, cursor_screen):
    """构造期注入 ``screen`` ＝钉死（真机探针与既有用例靠它），不受发起位置影响。"""
    fixed = _primary()
    cursor_screen.screen = _secondary()

    rig = _Rig(screen=fixed)
    assert rig.controller.start() is True
    rig.overlay.cancel("esc")
    assert rig.controller.start() is True

    assert rig.grabbed == [fixed, fixed]
    assert rig.controller._screen is fixed
