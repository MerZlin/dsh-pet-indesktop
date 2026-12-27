# -*- coding: utf-8 -*-
"""合成窗的产品右键菜单入口（``ShellOverlayWindow`` 的 mixin）。

为什么单独成模块：这两个职责（菜单手势 → 建树 → 避让弹出 → 收口派发）与窗口
的拖拽/输入路由是**两条正交的责任**，而 ``overlay_shell.py`` 有单向行数预算
（``tests/test_architecture.py::test_c_line_structural_line_budgets``）。4.5 收口
给菜单补"避开角色身体框 + 按目标屏可用区收口 + 原位重开取点口径"时，先按规则
把这块表面整体搬出来，而不是压行/删注释过线。

避让算式本身在 ``context_menus/placement.py``（纯几何，可单测），执行点在
``OverlayWindow._exec_sprite_menu``（基类：身体框 + 目标屏）。本模块只做三件事：

1. 右键命中 → 建树 → 调避让执行点 → 菜单关闭后派发 ``close_on_trigger`` 命令；
2. 记下**右键点**与**被点的宠**（避让后 ``menu.pos()`` 已不在身体上，重开不能
   再用它反查目标）；
3. 菜单树用完即释放（``release_menu_tree``），不留 QMenu/QAction 残留。
"""
from __future__ import annotations

from PySide6.QtCore import QPoint, QTimer

from .context_menus.shared import release_menu_tree, take_deferred_menu_callbacks


class ContextMenuHostMixin:
    """``ShellOverlayWindow`` 的右键菜单表面（与输入路由解耦）。"""

    #: 右键那一刻的全局点与被点中的精灵（``reopen_context_menu`` 的取点口径；
    #: 与 ``window.py::PetWindow.reopen_context_menu`` 同语义）。
    _context_menu_anchor = None
    _context_menu_target = None

    def contextMenuEvent(self, event) -> None:  # noqa: N802 (Qt 命名)
        """有全量菜单建造器（产品壳）走 facade 菜单，否则退回基类最小集。

        D13：把**被点中的 sprite** 透传给建造器——菜单里的设置入口要按它自己的
        config 身份打开（否则右击子肥鱼的「桌宠设置」会静默打开主宠配置）。

        close_on_trigger 动作在菜单可见时会被 ``connect_action`` 挂起
        （``shared.defer_menu_callback`` → 根菜单 ``_deferred_callbacks``），
        window.py 在 ``menu.exec()`` 返回后统一派发；overlay 此前没人派发 →
        所有 close_on_trigger 条目（AI 对话/桌宠设置/隐藏桌宠/退出…）点下去
        静默无反应。这里补上同一条收口。
        """
        builder = getattr(self, "_full_menu_builder", None)
        if builder is None:
            super().contextMenuEvent(event)
            return
        target = self.sprite_at(event.pos())
        if target is None:
            event.ignore()
            return
        # 记住**被点的宠**与**右键点**：菜单按身体框避让，弹出点不再压在身体上
        # ⇒ 原位重开不能拿 ``menu.pos()`` 反查目标（那个点已落在身体之外）。
        self._context_menu_anchor = QPoint(event.globalPos())
        self._context_menu_target = target
        menu = builder(target)
        self._exec_sprite_menu(menu, target, event.globalPos())
        self._dispatch_deferred_menu_callbacks(menu)
        release_menu_tree(menu)
        event.accept()

    def _dispatch_deferred_menu_callbacks(self, menu) -> None:
        """菜单关闭后派发挂起命令（window.py ``_show_context_menu`` 尾部等价物）。

        定时器 context 绑**本窗**（长寿命）而不是菜单：菜单在事件返回后即无
        Python 引用，绑定菜单会让 0ms 定时器随对象一起消失、命令永远不执行。
        """
        callbacks = take_deferred_menu_callbacks(menu)
        if not callbacks:
            return

        def dispatch() -> None:
            for callback in callbacks:
                callback()

        QTimer.singleShot(0, self, dispatch)

    def reopen_context_menu(self, menu) -> None:
        """按原位置重开右键菜单（菜单树重建后立即生效；window.py 同名方法等价物）。

        **取点口径**：优先用右键时记下的 ``_context_menu_anchor``（真正被点的
        那个全局点），``menu.pos()`` 只是没有记录时的兜底——菜单按身体框避让后
        左上角已经离开身体，用它能反查到"哪只宠被点了"纯属巧合。
        """
        if menu is None:
            return
        anchor = getattr(self, "_context_menu_anchor", None)
        global_pos = QPoint(anchor) if anchor is not None else QPoint(menu.pos())
        menu.close()
        QTimer.singleShot(
            10, self, lambda: self._exec_full_menu_at(global_pos))

    def _exec_full_menu_at(self, global_pos: QPoint) -> None:
        builder = getattr(self, "_full_menu_builder", None)
        if builder is None:
            return
        target = self.sprite_at(self.mapFromGlobal(global_pos))
        if target is None:
            # 避让后的菜单位置可能不再压在身体上（重开点是菜单左上角时）：
            # 退回右键时记下的那只宠，但仍要求它眼下确实属于本窗。
            remembered = getattr(self, "_context_menu_target", None)
            target = remembered if remembered in self.sprites else None
        if target is None:
            return
        menu = builder(target)
        # 原位重开同样走避让出口（按身体框重新定方向与坐标）
        self._exec_sprite_menu(menu, target, global_pos)
        self._dispatch_deferred_menu_callbacks(menu)
        release_menu_tree(menu)
