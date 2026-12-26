# -*- coding: utf-8 -*-
"""overlay 右键菜单避让（G1-11 门 C8 / U-01）：共享纯函数 + 真实 widget 接线。

背景：4.5 收口前 overlay 的两条右键入口都直接 ``menu.exec(event.globalPos())``
——菜单以右键点为左上角张开，正好压住被点的角色身体，贴边时还会伸出目标屏。
本文件锁三件事：

1. 纯函数（``pet/context_menus/placement.py``）：身体框 + 菜单 ``sizeHint``
   + 子菜单宽度 + 目标屏 ``availableGeometry`` 的判定优先级、夹取与兜底；
2. 屏的选择（``screen_for_anchor`` / ``available_rect_for``）：菜单只能用**锚点
   所在那块屏**的可用区——本机只有一块屏，用替身 app 验证"副屏可用区起点
   2560"这类跨屏口径，不伪造双屏实机结论；
3. 接线：``OverlayWindow.contextMenuEvent`` 与
   ``ShellOverlayWindow.contextMenuEvent``（全量菜单）两个真实入口弹出的坐标
   都必须避开身体框、落在可用区内，视觉方向仍是 LTR。
"""
from __future__ import annotations

import os
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QPoint, QRect, QSize, Qt
from PySide6.QtGui import QContextMenuEvent
from PySide6.QtWidgets import QApplication, QMenu

import tests.test_sprite_menu_facade as fac
from pet.context_menus import placement
from pet.overlay_window import OverlayWindow
from tests.test_overlay_window import FakeSprite

app = QApplication.instance() or QApplication([])

MARGIN = placement.MENU_MARGIN


class _Size:
    def __init__(self, width: int, height: int) -> None:
        self._w, self._h = width, height

    def width(self) -> int:
        return self._w

    def height(self) -> int:
        return self._h


class _FakeScreen:
    """屏替身：只提供菜单判定读到的两个矩形（可分别退化）。"""

    def __init__(self, geo: QRect, avail: QRect | None = None) -> None:
        self._geo = QRect(geo)
        self._avail = QRect(geo if avail is None else avail)

    def geometry(self) -> QRect:
        return QRect(self._geo)

    def availableGeometry(self) -> QRect:
        return QRect(self._avail)


class _FakeApp:
    """``QApplication`` 替身：只实现 ``screenAt`` / ``primaryScreen``。"""

    def __init__(self, screens, primary=None) -> None:
        self._screens = list(screens)
        self._primary = primary if primary is not None else (
            self._screens[0] if self._screens else None)

    def screenAt(self, point):
        for screen in self._screens:
            if screen.geometry().contains(point):
                return screen
        return None

    def primaryScreen(self):
        return self._primary


# ---------------------------------------------------------------- 纯函数
def test_menu_sits_right_of_body_when_there_is_room():
    body = QRect(500, 400, 180, 200)
    avail = QRect(0, 0, 1200, 800)
    pos, direction = placement.choose_menu_position(
        body, _Size(120, 220), 90, avail)
    assert direction == Qt.LayoutDirection.LeftToRight
    assert pos.x() == body.right() + MARGIN
    root = QRect(pos, QSize(120, 220))
    assert avail.contains(root)
    assert not root.intersects(body)


def test_menu_moves_left_without_mirroring_when_right_edge_blocks_it():
    body = QRect(950, 400, 180, 200)
    avail = QRect(0, 0, 1000, 800)
    pos, direction = placement.choose_menu_position(
        body, _Size(120, 220), 90, avail)
    assert direction == Qt.LayoutDirection.LeftToRight      # 不镜像文字/箭头
    assert pos.x() + 120 <= body.left() - MARGIN
    root = QRect(pos, QSize(120, 220))
    assert avail.contains(root)
    assert not root.intersects(body)


def test_root_gap_is_the_same_on_either_side():
    avail = QRect(0, 0, 1200, 800)
    left_body = QRect(20, 400, 180, 200)
    right_body = QRect(1000, 400, 180, 200)
    right_pos, _ = placement.choose_menu_position(
        left_body, _Size(120, 220), 90, avail)
    left_pos, _ = placement.choose_menu_position(
        right_body, _Size(120, 220), 90, avail)
    assert right_pos.x() == left_body.right() + MARGIN
    assert left_pos.x() + 120 == right_body.left() - MARGIN


def test_corner_fallback_minimises_overlap_with_body():
    """两侧都放不下（窄屏）：落到与身体重叠面积最小的远角，且仍在屏内。"""
    body = QRect(100, 100, 180, 200)
    avail = QRect(0, 0, 400, 400)
    size = _Size(120, 220)
    pos, direction = placement.choose_menu_position(body, size, 90, avail)
    assert direction == Qt.LayoutDirection.LeftToRight
    root = QRect(pos, QSize(120, 220))
    assert avail.contains(root)
    left_overlap = root.intersected(body)
    right = QRect(avail.right() - 120 - 90 + 1 - MARGIN, pos.y(), 120, 220)
    assert (left_overlap.width() * left_overlap.height()
            <= right.intersected(body).width() * right.intersected(body).height())


def test_tall_menu_is_clamped_inside_the_available_rect():
    """贴底的身体 + 高位菜单：纵向必须被夹回可用区内（不因超高而掉出屏外）。"""
    body = QRect(100, 150, 60, 40)
    avail = QRect(0, 0, 400, 200)
    pos, _ = placement.choose_menu_position(body, _Size(120, 190), 0, avail)
    assert pos.x() == body.right() + MARGIN
    assert pos.y() == avail.bottom() - 190 + 1
    assert avail.contains(QRect(pos, QSize(120, 190)))


def test_empty_available_rect_falls_back_below_the_body():
    body = QRect(50, 60, 100, 100)
    pos, direction = placement.choose_menu_position(
        body, _Size(120, 220), 0, QRect())
    assert direction == Qt.LayoutDirection.LeftToRight
    assert pos.x() == body.left()
    assert pos.y() == body.bottom() + MARGIN


def test_menu_size_falls_back_to_minimum_size_hint():
    class _Menu:
        def sizeHint(self):  # noqa: N802 - Qt 命名
            return QSize(0, 0)

        def minimumSizeHint(self):  # noqa: N802 - Qt 命名
            return QSize(90, 70)

    size = placement.menu_size(_Menu())
    assert (size.width(), size.height()) == (90, 70)


def test_menu_size_degrades_to_one_pixel_instead_of_zero():
    class _Menu:
        pass

    size = placement.menu_size(_Menu())
    assert size.width() >= 1 and size.height() >= 1


def test_submenu_width_reserves_room_for_the_widest_child():
    menu = QMenu()
    child_a = menu.addMenu("a")
    child_a.addAction("x" * 40)
    child_b = menu.addMenu("b")
    child_b.addAction("y")
    assert placement.submenu_width(menu) == max(
        child_a.sizeHint().width(), child_b.sizeHint().width())


def test_place_menu_sets_layout_direction_on_the_whole_tree():
    menu = QMenu()
    child = menu.addMenu("子菜单")
    child.addAction("条目")
    body_rect = QRect(500, 400, 180, 200)
    pos = placement.place_menu(menu, body_rect, QRect(0, 0, 1200, 800))
    assert menu.layoutDirection() == Qt.LayoutDirection.LeftToRight
    assert child.layoutDirection() == Qt.LayoutDirection.LeftToRight
    assert pos.x() == body_rect.right() + MARGIN


# ---------------------------------------------------------------- 屏的选择（跨屏口径）
def test_anchor_screen_wins_over_window_screen():
    """宠在副屏时菜单按副屏算：本窗屏（合成窗常恒为主屏）不能把它拽回来。"""
    primary = _FakeScreen(QRect(0, 0, 1920, 1080), QRect(0, 0, 1920, 1040))
    second = _FakeScreen(QRect(1920, 0, 2560, 1440), QRect(1920, 0, 2560, 1400))
    fake_app = _FakeApp([primary, second], primary=primary)
    center = QPoint(1920 + 2500, 700)                       # 副屏最右侧身体中心

    screen = placement.screen_for_anchor(fake_app, center, window_screen=primary)
    assert screen is second
    avail = placement.available_rect_for(screen)
    assert avail == QRect(1920, 0, 2560, 1400)

    body = QRect(1920 + 2420, 600, 100, 200)
    pos, _ = placement.choose_menu_position(body, _Size(160, 400), 80, avail)
    assert avail.contains(QRect(pos, QSize(160, 400)))
    assert not QRect(pos, QSize(160, 400)).intersects(body)


def test_window_screen_is_used_when_no_screen_holds_the_anchor():
    primary = _FakeScreen(QRect(0, 0, 1920, 1080))
    fake_app = _FakeApp([primary], primary=primary)
    hole = QPoint(5000, 5000)                                # 屏间空洞
    assert placement.screen_for_anchor(fake_app, hole, primary) is primary
    assert placement.screen_for_anchor(fake_app, hole, None) is primary
    assert placement.screen_for_anchor(None, hole, None) is None


def test_empty_available_geometry_falls_back_to_screen_geometry():
    screen = _FakeScreen(QRect(0, 0, 1280, 720), QRect())
    assert placement.available_rect_for(screen) == QRect(0, 0, 1280, 720)
    assert placement.available_rect_for(None) == QRect()


def test_sprite_body_rect_global_uses_body_box_offset():
    class _Sprite:
        def rect(self):
            return QRect(10, 20, 640, 360)

        def body_rect(self):
            return QRect(10 + 200, 20 + 50, 240, 300)        # body_box×scale

    assert placement.sprite_body_rect_global(
        _Sprite(), QPoint(100, 200)) == QRect(310, 270, 240, 300)

    class _NoBodyBox:
        def rect(self):
            return QRect(0, 0, 100, 100)

    assert placement.sprite_body_rect_global(
        _NoBodyBox(), QPoint(0, 0)) == QRect(0, 0, 100, 100)


# ---------------------------------------------------------------- 接线：两个真实入口
def _stub_exec(menu, sink):
    """实例级 exec 桩：offscreen 下真 ``QMenu.exec`` 会进模态嵌套循环（挂死）。

    记录 ``(弹出点, 菜单对象)``——几何断言要按菜单自己的 ``sizeHint`` 算外框。
    """
    menu.exec = lambda *args: sink.append((args[0], menu)) or 0
    return menu


def _assert_avoids_body(pos, menu, body: QRect, label: str, avail=None) -> None:
    if avail is None:
        avail = QApplication.primaryScreen().availableGeometry()
    root = QRect(QPoint(pos), menu.sizeHint())
    assert avail.contains(root), f"{label}: 菜单越出可用区 {root} / {avail}"
    assert not root.intersects(body), f"{label}: 菜单压住身体框 {root} / {body}"


def test_overlay_base_menu_avoids_the_body_at_the_right_edge():
    overlay = OverlayWindow()
    sprite = FakeSprite((660, 300), (100, 100))            # 屏幕 800 宽：右侧放不下
    overlay.add_sprite(sprite)
    origin = overlay.geometry().topLeft()
    body = QRect(origin.x() + 660, origin.y() + 300, 100, 100)

    execs: list = []
    menu = _stub_exec(QMenu(), execs)
    menu.addAction("戳一下")
    overlay._exec_sprite_menu(menu, sprite, QPoint(body.right(), body.center().y()))

    assert len(execs) == 1
    pos, shown = execs[0]
    _assert_avoids_body(pos, shown, body, "base menu")
    assert pos.x() + shown.sizeHint().width() <= body.left() - MARGIN
    assert shown.layoutDirection() == Qt.LayoutDirection.LeftToRight


def test_overlay_base_menu_clamps_inside_the_screen_at_the_top_edge():
    overlay = OverlayWindow()
    sprite = FakeSprite((300, 0), (100, 100))              # 贴屏顶
    overlay.add_sprite(sprite)
    origin = overlay.geometry().topLeft()
    body = QRect(origin.x() + 300, origin.y(), 100, 100)

    execs: list = []
    menu = _stub_exec(QMenu(), execs)
    for index in range(12):                                # 让菜单比屏顶空间更高
        menu.addAction(f"条目{index}")
    overlay._exec_sprite_menu(menu, sprite, QPoint(body.center()))

    pos, shown = execs[0]
    _assert_avoids_body(pos, shown, body, "top edge")
    assert pos.y() >= QApplication.primaryScreen().availableGeometry().top()


def test_overlay_context_menu_event_uses_the_shared_seam():
    """真实事件入口：命中后 exec 的坐标必须来自避让算式（不是右键点）。

    以前这里是 ``menu.exec(event.globalPos())``，菜单左上角 = 右键点，
    正好压住被点的身体（U-01）。
    """
    overlay = OverlayWindow()
    sprite = FakeSprite((200, 200), (100, 100))
    sprite.scale = 0.72                                     # 菜单最小集读 scale
    overlay.add_sprite(sprite)
    import pet.overlay_window as overlay_mod

    execs: list = []
    real_build = overlay_mod.build_sprite_menu

    def spy_build(overlay_, sprite_, *, behavior=None):
        return _stub_exec(real_build(overlay_, sprite_, behavior=behavior), execs)

    overlay_mod.build_sprite_menu = spy_build
    try:
        click_global = QPoint(265, 265)                    # 落在身体中心
        event = QContextMenuEvent(QContextMenuEvent.Reason.Mouse,
                                  QPoint(250, 250), click_global)
        overlay.contextMenuEvent(event)
    finally:
        overlay_mod.build_sprite_menu = real_build

    assert event.isAccepted()
    assert len(execs) == 1
    pos, shown = execs[0]
    origin = overlay.geometry().topLeft()
    body = QRect(origin.x() + 200, origin.y() + 200, 100, 100)
    assert pos != click_global
    _assert_avoids_body(pos, shown, body, "contextMenuEvent")


def test_shell_full_menu_path_uses_the_same_seam(tmp_path):
    """全量菜单入口（``ShellOverlayWindow.contextMenuEvent``）同样避让。"""
    shell, _lib = fac._make_shell(tmp_path)
    try:
        sprite = shell.sprite
        sprite.bind_clip("idle1")
        sprite._rebuild_pixmap()
        execs: list = []
        builder = shell.overlay._full_menu_builder
        shell.overlay._full_menu_builder = (
            lambda target: _stub_exec(builder(target), execs))
        click_local = sprite.rect().center()
        click_global = shell.overlay.mapToGlobal(click_local)
        body_local = sprite.body_rect()
        origin = shell.overlay.geometry().topLeft()
        body = QRect(origin.x() + body_local.x(), origin.y() + body_local.y(),
                     body_local.width(), body_local.height())
        event = QContextMenuEvent(
            QContextMenuEvent.Reason.Mouse, click_local, click_global)
        shell.overlay.contextMenuEvent(event)
        assert event.isAccepted()
        assert len(execs) == 1
        pos, shown = execs[0]
        assert pos != click_global
        assert shown.layoutDirection() == Qt.LayoutDirection.LeftToRight
        _assert_avoids_body(
            pos, shown, body, "shell full menu",
            avail=shell.overlay.sprite_menu_available_rect(body))
    finally:
        shell._delete_runtime_marker()


def test_reopen_after_avoidance_still_targets_the_clicked_pet(tmp_path):
    """原位重开不能靠 ``menu.pos()`` 反查被点的宠（避让后那个点已不在身体上）。

    这是避让带来的连带缺口：菜单左上角从「右键点」挪到「身体旁边」以后，
    ``sprite_at(mapFromGlobal(menu.pos()))`` 必然落空，重开会静默失效。
    产品把右键点与被点的宠记在窗口上（``_context_menu_anchor`` /
    ``_context_menu_target``），本用例锁这条记录链。
    """
    shell, _lib = fac._make_shell(tmp_path)
    try:
        sprite = shell.sprite
        sprite.bind_clip("idle1")
        sprite._rebuild_pixmap()
        execs: list = []
        targets: list = []
        builder = shell.overlay._full_menu_builder

        def recording_builder(target):
            targets.append(target)
            return _stub_exec(builder(target), execs)

        shell.overlay._full_menu_builder = recording_builder
        click_local = sprite.rect().center()
        click_global = shell.overlay.mapToGlobal(click_local)
        event = QContextMenuEvent(
            QContextMenuEvent.Reason.Mouse, click_local, click_global)
        shell.overlay.contextMenuEvent(event)
        assert targets == [sprite]
        first_pos = execs[0][0]

        # 避让后的点确实不再命中这只宠（旧反查路径会在这里落空）
        assert shell.overlay.sprite_at(
            shell.overlay.mapFromGlobal(first_pos)) is not sprite

        class _Shown:
            """重开时被关掉的旧菜单：位置就是避让后的弹出点。"""

            def pos(self):
                return QPoint(first_pos)

            def close(self):
                return None

        shell.overlay.reopen_context_menu(_Shown())
        assert shell.overlay._context_menu_anchor == click_global
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and len(targets) < 2:
            app.processEvents()
            time.sleep(0.005)
        assert targets == [sprite, sprite]      # 重开仍打给同一只宠
        assert len(execs) == 2
    finally:
        shell._delete_runtime_marker()

