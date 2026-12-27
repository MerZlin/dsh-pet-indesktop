"""Keep the pet on the screen's bottom line, and hand off to the existing fall physics."""

import random

from PySide6.QtCore import QPointF

from . import catalog, movement, physics
from .config import floor_line_enabled
from .pet_sprite import INTERACTION_NORMAL, INTERACTION_THROWN


def bounce_stop_vy(returning, default=physics.GROUND_BOUNCE_STOP_VY):
    return float("inf") if returning else default


def ground_line(bounds, height, margin):
    """这条开关开着时唯一的纵向目标：地面线（`movement.ground_y`）。

    早先这里是一条"底部活动带"（band）——纵向还给一点余量。用户的口径比那更硬：
    **关掉纵向就行**，它只在屏幕底下那一条线上走。所以纵向目标现在是**一个值**，
    不随机、不上下摆动；横向仍按既有漫游走。
    """
    return movement.ground_y(bounds.top(), bounds.bottom(), height, margin)


def target_y(config, bounds, start_y, height, margin, rnd=random):
    """漫游的纵向目标：开关开着 → 地面线；关着 → 原来的整屏随机（逐值不变）。

    工作区连身体都放不下时（例如任务栏占掉大半的极小区域），**保持当前 y 不动**：
    那时任何"地面线"都会把它往上弹一格，比不动更像 bug。
    """
    if floor_line_enabled(config):
        if bounds.bottom() - height - margin < bounds.top() + margin:
            return int(start_y)
        return ground_line(bounds, height, margin)
    return movement.wander_target_y(
        start_y, bounds.top(), bounds.bottom(), height, margin, rnd)


def _above_line(bounds, y, height, margin):
    return y < ground_line(bounds, height, margin)


def return_sprite(controller, sprite) -> bool:
    if not floor_line_enabled(controller.config) or controller.config.get("lock_position", False):
        return False
    if sprite.interaction_state != INTERACTION_NORMAL or getattr(sprite, "probe_active", False):
        return False
    _, offset_y, _, height = controller._body_geometry(sprite)
    if not _above_line(controller._bounds_of(sprite), sprite.pos.y() + offset_y, height, controller.margin):
        return False
    sprite.set_velocity(QPointF())
    sprite.floor_returning = True
    sprite.interaction_state = INTERACTION_THROWN
    return True


def return_window(window):
    if not floor_line_enabled(window.cfg) or window.lock_position:
        return False
    if window._dragging or window._physics_mode is not None or window._effects_probe_active():
        return False
    space = window._move_space()
    if space is None or not _above_line(space.avail, space.vp.y() + space.sbr.y(),
                                       space.sbr.height(), catalog.MOVE_MARGIN):
        return False
    window._phys_pos[:] = [float(space.vp.x()), float(space.vp.y())]
    window._phys_vel[:] = [0.0, 0.0]
    window._enter_physics_mode("throw")
    window._floor_returning = True
    # 自己回落不走用户抛掷的跨屏通道（上下叠放的显示器也止于本屏）。
    window._interaction_area = None
    window._last_physics_tick_time = None
    window._physics_timer.start()
    return True
