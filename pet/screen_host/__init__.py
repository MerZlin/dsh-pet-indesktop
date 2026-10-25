# -*- coding: utf-8 -*-
"""宿主层（4.5.0 C 线）：合成窗宿主的对象、生命周期与几何归属。

本包取代原来的单文件 ``pet/screen_host.py``，公开面不变：``from pet.screen_host
import ScreenHost`` 照旧成立，``ScreenHost`` 仍是「一张合成窗 + 它那份仿真控制器
组」那个类。4.5.0 C 线新加的两个 mixin 由 ``OverlayShell`` 继承，故
``shell.overlay`` / ``shell.hosts()`` / ``shell._create_host`` 这些公开与半公开名
一字未改——搬的是**归属**（代码与文档的家），不是接口。

模块分工：

- ``host.py``：``ScreenHost`` —— 一张合成窗 + 行为/碰撞/物理控制器 + 活动区
  （overlay 反查宿主、contextMenuEvent 查表都挂在它身上）；``screen_name`` ——
  屏的档案名（持久化身份，唯一实现）。
- ``hosts.py``：``ScreenHosts`` —— 宿主表与生命周期：建窗/接线/运行期补窗/
  半成品撤回/拆窗、屏信号订阅、三个热插拔入口、拓扑重排事务。
- ``geometry.py``：``ScreenGeometry`` —— 屏集合与拓扑判定、窗口矩形与活动区、
  跨窗坐标换算、逐只屏归属与 DPR 对齐、比例换算与几何应用。

边界（4.5.0 C 线口径）：宿主层决定「有哪张窗、窗在哪、成员落在哪个坐标系」；
``OverlayShell`` 只留精灵编排与跨宿主调度——精灵生灭、跨屏落位
（``move_sprite_to_screen``）、拖拽移交，以及窗口上呈现什么（气泡/菜单/托盘/
自言自语/音乐/聊天/岛桥）。所以本包里没有任何一条规则会去建气泡、弹菜单或
决定某只宠该显示什么。
"""

from .host import ScreenHost, screen_name
from .hosts import ScreenHosts, mixed_cross_screen_notice, mixed_dpr_notice
from .geometry import ScreenGeometry

__all__ = [
    "ScreenGeometry",
    "ScreenHost",
    "ScreenHosts",
    "mixed_cross_screen_notice",
    "mixed_dpr_notice",
    "screen_name",
]
