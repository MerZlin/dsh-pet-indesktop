# -*- coding: utf-8 -*-
"""一张合成窗的宿主：overlay + 一份仿真控制器组 + 这张窗的可站立域。

一张 ``ScreenHost`` 对应**一张** ``OverlayWindow``。形态有两种（目标形态的判定见
``hosts.ScreenHosts._multi_window``）：单窗形态下这张窗铺满整个虚拟桌面（= 各屏
可用工作区的并集包围矩形），跨屏就是同一张窗内的自由移动；每屏一窗形态（混合
缩放 / 任一屏非 1 倍、macOS 多屏）下每块被占用的屏各有一张窗、各带一份控制器组
——两块屏上局部坐标相同的两只宠在桌面几何上相距上千像素，混进同一个世界就会被
判成接触。建窗/拆窗/换家由宿主层负责（``hosts.py``），本类只管这一张窗自己的
边界、活动区与成员。

sprite 坐标是 **窗口局部坐标**（= 全局 - 窗口原点，见
``OverlayShell._desktop_bounds``）。活动区（精灵可站立域）是**矩形集合**：各屏
可用工作区平移到窗口局部坐标后的那些矩形——错位拼接的屏间空洞不是可站立区，
所以：

- ``bounds`` 是并集包围矩形，喂行为/抛掷物理/边缘探头这些"单矩形"控制器；
- ``activity`` 是矩形集合，喂 ``PetSprite.set_clamp_rects``（逐点落在并集内才
  合法，空洞里没有合法位置）；两者必须一起换，只换前者会让第一次几何变化把多
  矩形语义吃掉（``set_bounds`` 会就地按单矩形钳一次）；
- 关闭跨屏（``allow_cross_screen``）时集合只留家那块屏——窗仍覆盖全桌面，宠出
  不去。

窗口能力、气泡、菜单、托盘、音效、联动、监视器、素材库等进程级面仍归
``OverlayShell``。
"""

from __future__ import annotations

from PySide6.QtCore import QRect, QRectF

from ..sprite_behavior import BehaviorController
from ..sprite_collision import SpriteCollisionWorld
from ..sprite_physics import ThrowPhysicsController


class ScreenHost:
    """一张合成窗的宿主：overlay、单矩形边界、活动区矩形集合与控制器组。"""

    def __init__(self, screen, overlay, bounds: QRect) -> None:
        # ``screen`` = 家那块屏（关闭跨屏时唯一活动区、屏拔出时的兜底判据）。
        self.screen = screen
        self.overlay = overlay
        self.bounds = QRect(bounds)
        # ((screen, QRect) ...)：活动区矩形集合 + 它属于哪块屏，几何同步按屏对齐
        self.activity: tuple = ()
        # 仿真：行为（漫游/落位边界）→ 碰撞（全桌成员）→ 抛掷物理（窗口边界）
        self.behavior = BehaviorController(self.bounds)
        # 行为的单矩形口径按**这只自己那块屏**算（多矩形活动区里离它最近的一块）：
        # 整桌面并集包围矩形把屏间空洞也算成可站立区，异高屏上漫游目标会落进
        # 没有显示器的带里，宠走到边界就顶住不动（实机「像有堵墙/黏住又弹回」）。
        self.behavior.bounds_for = self._sprite_standing_rect
        self.collision = SpriteCollisionWorld()
        self.physics = ThrowPhysicsController(self.bounds)
        # 附加仿真控制器（tick 尾段，顺序即列表序：边缘探头先、抛掷彩蛋后）
        self.extras: list = []
        self.probe = None
        self.throw_egg = None
        self.feeding = None
        # overlay 反查宿主：驱动器的分组仿真与鼠标路由都从这里取
        overlay.host = self
        overlay.behavior = self.behavior  # contextMenuEvent 查表点

    @property
    def sprites(self) -> list:
        """当前承载的 sprite（overlay 有序表即 z-order）。"""
        return list(self.overlay.sprites)

    def tick(self, dt: float) -> None:
        """一轮仿真：行为 → 碰撞 → 物理 → 附加控制器（顺序协议同 M-2）。"""
        sprites = list(self.overlay.sprites)
        self.behavior.tick(sprites, dt)
        self.collision.tick(sprites, dt)
        self.physics.tick(sprites, dt)
        for ctrl in list(self.extras):
            ctrl.tick(sprites, dt)

    def set_bounds(self, bounds: QRect) -> None:
        """换窗口边界（并集包围矩形变化）：控制器与全部成员一起换域。

        单矩形边界只服务于控制器；成员的可站立域由 ``set_activity`` 的矩形集合
        决定，故这里换完必须把集合重挂回每只成员——``sprite.set_bounds`` 会就地
        按单矩形钳一次，不重挂的话第一次几何变化就把多矩形语义吃掉了。
        """
        self.bounds = QRect(bounds)
        self.behavior.bounds = QRect(bounds)
        self.physics.set_bounds(bounds)
        for sprite in self.overlay.sprites:
            sprite.set_bounds(QRect(bounds))
            self.apply_activity(sprite)
        for ctrl in (self.probe, self.throw_egg):
            if ctrl is not None:
                ctrl.set_bounds(QRect(bounds))

    def set_activity(self, rects) -> None:
        """换活动区矩形集合（``((screen, QRect) ...)``，窗口局部坐标）。"""
        self.activity = tuple((screen, QRect(rect)) for screen, rect in rects)
        for sprite in self.overlay.sprites:
            self.apply_activity(sprite)

    def apply_activity(self, sprite) -> None:
        """把活动区集合挂到一只成员身上（``None`` = 没有活动区时退回单矩形）。"""
        if not self.activity:
            sprite.set_clamp_rects(None)
            return
        sprite.set_clamp_rects(tuple(QRectF(rect) for _screen, rect in self.activity))

    def _sprite_standing_rect(self, sprite):
        """行为控制器的逐只边界：这只自己那块屏的活动区矩形。

        取 sprite 侧的唯一实现（``standing_rect``：多矩形域里离身体最近的那块），
        缺该接口的替身返回 None → 行为层退回宿主 bounds（单屏语义不变）。
        """
        provider = getattr(sprite, "standing_rect", None)
        if not callable(provider):
            return None
        try:
            return provider()
        except RuntimeError:  # 窗口已随进程销毁 / 替身已死：退回本宿主 bounds
            return None

    def __repr__(self) -> str:  # pragma: no cover - 诊断用
        try:
            name = str(self.screen.name())
        except Exception:
            name = "?"
        return (f"<ScreenHost {name} bounds={self.bounds.x()},{self.bounds.y()}"
                f",{self.bounds.width()}x{self.bounds.height()}"
                f" activity={len(self.activity)}"
                f" sprites={len(self.overlay.sprites)}>")


def screen_name(screen) -> str:
    """屏的档案名（``"?"`` = 拿不到名字的替身）。

    这个字符串是**持久化身份**而不只是日志标签：档案与活跃宠清单里的
    ``screen_name``、几何自存的落地键、以及"这块屏是不是记忆里那块"的判据都读它
    （见 ``OverlayShell._assigned_screen`` / ``_save_child_geometry``）。故实现只有
    这一份，宿主层的日志与簿记都从它取。
    """
    try:
        return str(screen.name())
    except Exception:
        return "?"
