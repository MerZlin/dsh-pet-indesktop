# -*- coding: utf-8 -*-
"""右键根菜单弹出位置：overlay 唯一的避让算式（纯几何，可单测）。

为什么单独成模块：菜单避让是**纯几何**——身体框（manifest ``body_box``）+
菜单 ``sizeHint()`` + 子菜单宽度 + 目标屏 ``availableGeometry()``，与窗口
拓扑无关。4.5 收口时 overlay 一侧根本没有实现：两条入口
（``OverlayWindow.contextMenuEvent`` 的最小集菜单与
``ShellOverlayWindow.contextMenuEvent`` / ``_exec_full_menu_at`` 的全量菜单）
都直接 ``menu.exec(event.globalPos())``，菜单以右键点为左上角张开，正好压在
角色身上（G1-11 门 C8 / U-01 记为两案共同缺口）。本模块是 overlay 侧的唯一
实现；legacy ``PetWindow`` 仍走 ``pet/window.py::pick_context_menu_position``
（同一优先级的既有实现，R3 的文件范围不含 ``window.py``，两边合并留给下一批）。

优先级（与 legacy 逐位一致，便于将来纯移动式合并）：

1. 角色右侧（LTR 子菜单默认向右展开，远离角色）；
2. 角色左侧（视觉方向仍是 LTR，只按根菜单宽度避让）；
3. 屏幕内让整棵 LTR 菜单树与角色重叠面积最小的角落。

所有候选都先夹进 ``avail``（可用区）再判定，因此返回值**一定**落在目标屏的
可用区内；``avail`` 为空（无屏/退化）时本模块退回"身体框下方"，但调用方
应先判空并按旧行为弹在右键点（让 Qt 自己收口），见
``OverlayWindow._exec_sprite_menu``。
"""
from __future__ import annotations

from PySide6.QtCore import QPoint, QRect, Qt
from PySide6.QtWidgets import QMenu

#: 菜单与角色身体框之间的短间距（像素，逻辑坐标）。
MENU_MARGIN = 10


def clamp_menu_rect(rect: QRect, avail: QRect) -> QRect:
    """把菜单矩形夹进可用区（保持尺寸不变）。"""
    if avail.isEmpty():
        return QRect(rect)
    x = min(
        max(rect.x(), avail.left()),
        max(avail.left(), avail.right() - rect.width() + 1),
    )
    y = min(
        max(rect.y(), avail.top()),
        max(avail.top(), avail.bottom() - rect.height() + 1),
    )
    return QRect(x, y, rect.width(), rect.height())


def menu_size(menu: QMenu):
    """菜单自身尺寸：``sizeHint()`` 为准，退化时依次回退。

    为什么不是 ``geometry()``：菜单还没 show 过时 geometry 是残值；而
    ``sizeHint()`` 是 Qt 布局算出来的真实外框（含内边距），拿它做避让才不会
    「看着避开了、实际压住半条鱼」。极端情况下 sizeHint 仍可能为 0（空菜单、
    平台插件未结算），此时回退 ``minimumSizeHint()``，再退化到 1×1——避让退化
    为「紧贴身体框」，不会因为除零或 0 尺寸而算到屏外。
    """
    for getter in ("sizeHint", "minimumSizeHint"):
        method = getattr(menu, getter, None)
        if not callable(method):
            continue
        size = method()
        if size is not None and size.width() > 0 and size.height() > 0:
            return size
    return _FallbackSize()


class _FallbackSize:
    """``sizeHint`` 完全不可用时的 1×1 占位（避让仍有意义：紧贴身体框）。"""

    @staticmethod
    def width() -> int:
        return 1

    @staticmethod
    def height() -> int:
        return 1


def submenu_width(menu: QMenu) -> int:
    """整棵菜单树里最宽子菜单的宽度（根菜单右侧要多留这么多）。"""
    widths = []
    for child in menu.findChildren(QMenu):
        getter = getattr(child, "sizeHint", None)
        if callable(getter):
            widths.append(getter().width())
    return max(widths, default=0)


def apply_layout_direction(menu: QMenu, direction) -> None:
    """根菜单与所有子菜单统一视觉方向（避免子菜单箭头/文字被镜像）。"""
    menu.setLayoutDirection(direction)
    for child in menu.findChildren(QMenu):
        child.setLayoutDirection(direction)


def choose_menu_position(
    body_rect: QRect,
    size,
    submenu: int,
    avail: QRect,
    margin: int = MENU_MARGIN,
) -> tuple[QPoint, Qt.LayoutDirection]:
    """选出根菜单左上角与视觉方向（``avail`` 为空时退回身体框下方）。"""
    direction = Qt.LayoutDirection.LeftToRight
    menu_w = max(1, size.width())
    menu_h = max(1, size.height())
    submenu = max(0, int(submenu))
    if avail.isEmpty():
        return QPoint(body_rect.left(), body_rect.bottom() + margin), direction

    # 1) 右侧：根菜单整体在身体右侧，且子菜单向右也有空间
    root = clamp_menu_rect(
        QRect(body_rect.right() + margin, body_rect.top(), menu_w, menu_h), avail
    )
    if (
        root.left() >= body_rect.right() + margin
        and root.right() + submenu <= avail.right()
        and avail.contains(root)
    ):
        return root.topLeft(), direction

    # 2) 左侧：只按根菜单宽度避让身体；子菜单弹出侧交给 Qt
    root = clamp_menu_rect(
        QRect(body_rect.left() - margin - menu_w, body_rect.top(), menu_w, menu_h),
        avail,
    )
    if root.right() <= body_rect.left() - margin and avail.contains(root):
        return root.topLeft(), direction

    # 3) 远角兜底：按整棵菜单树占位，取与身体重叠面积最小的角
    tree_w = menu_w + submenu
    right_x = max(avail.left() + margin, avail.right() - tree_w + 1 - margin)
    bottom_y = max(avail.top() + margin, avail.bottom() - menu_h + 1 - margin)
    corners = (
        QPoint(avail.left() + margin, avail.top() + margin),
        QPoint(right_x, avail.top() + margin),
        QPoint(avail.left() + margin, bottom_y),
        QPoint(right_x, bottom_y),
    )
    best: QPoint = corners[0]
    best_area: int | None = None
    for point in corners:
        tree = QRect(point.x(), point.y(), tree_w, menu_h)
        overlap = tree.intersected(body_rect)
        area = overlap.width() * overlap.height()
        if best_area is None or area < best_area:
            best = point
            best_area = area
    return best, direction


def place_menu(
    menu: QMenu,
    body_rect: QRect,
    avail: QRect,
    margin: int = MENU_MARGIN,
) -> QPoint:
    """按身体框与目标屏可用区给菜单定方向，返回应执行的弹出点。

    调用方只负责 ``menu.exec(place_menu(...))``：方向与坐标出自同一次判定，
    不会出现「坐标按右侧算、方向按别的分支设」的错配。
    """
    pos, direction = choose_menu_position(
        body_rect, menu_size(menu), submenu_width(menu), avail, margin
    )
    apply_layout_direction(menu, direction)
    return pos


def sprite_body_rect_global(sprite, origin: QPoint) -> QRect:
    """精灵**身体框**的全局矩形（``body_box``；未声明时退化为 sprite 矩形）。

    ``sprite.body_rect()`` 是含 ``pos`` 的精灵局部绝对矩形（见
    ``pet/pet_sprite.py``），加窗口原点即全局坐标。用身体框而不是画布：透明
    边不算角色，按画布避让会在贴边时把菜单推到半屏之外。
    """
    body = sprite.body_rect() if hasattr(sprite, "body_rect") else sprite.rect()
    return QRect(
        QPoint(origin.x() + body.x(), origin.y() + body.y()), body.size()
    )


def screen_for_anchor(app, center: QPoint, window_screen=None):
    """右键那一刻"目标屏"的判定顺序：``screenAt(身体中心)`` → 本窗屏 → 主屏。

    为什么不能只问本窗屏：合成窗覆盖**整个虚拟桌面**（``OverlayWindow`` 的
    ``screen`` 是 Qt 按窗口位置归属的那一块，多屏时往往恒为主屏），按它取
    可用区会把副屏上的宠的菜单拽回主屏；身体中心所在的屏才是菜单该待的地方。
    ``app`` 只需要 ``screenAt`` / ``primaryScreen``（测试可传替身）。
    """
    if app is not None:
        probe = getattr(app, "screenAt", None)
        if callable(probe):
            screen = probe(center)
            if screen is not None:
                return screen
    if window_screen is not None:
        return window_screen
    if app is not None:
        primary = getattr(app, "primaryScreen", None)
        if callable(primary):
            return primary()
    return None


def available_rect_for(screen) -> QRect:
    """一块屏的菜单可用区：``availableGeometry``，空则回退整块屏几何。

    平台没报任务栏/坞区时 ``availableGeometry`` 可能是空矩形，直接拿它做
    边界会把菜单算到 (0,0) 并压住角色。
    """
    if screen is None:
        return QRect()
    getter = getattr(screen, "availableGeometry", None)
    avail = getter() if callable(getter) else QRect()
    if avail is not None and not avail.isEmpty():
        return QRect(avail)
    getter = getattr(screen, "geometry", None)
    geo = getter() if callable(getter) else QRect()
    return QRect(geo) if geo is not None else QRect()
