# -*- coding: utf-8 -*-
"""逐像素输入穿透的**平台无关控制流**：判定真值表 + 轮询档位 + 拖拽降频。

两条平台实现（``platform_win.WindowsPerPixelInputController`` 写
``WS_EX_TRANSPARENT`` 扩展样式位；``platform_passthrough.QtPerPixelInputController``
写 Qt 属性 + 原生输入穿透标志，X11 上写输入区域）此前各揣一份逐字相同的
``_cursor_inside_window`` / ``_cursor_near_pet`` / ``_sync_poll_interval`` /
``set_drag_active`` / ``refresh``：改一处档位必须记得改两处，漏一处就是
"一个平台跟手、另一个平台掉帧"的静默分叉（F5 R5）。本模块收走那一份。

分层（**只共用控制流，不共用落点**）：

- **本模块**：窗口事实 → 目标穿透态（纯函数 ``passthrough_decision``）、
  光标位置 → 轮询档位、拖拽 ↔ 档位的唯一一份实现，以及定时器的生命周期
  （``refresh`` / ``set_drag_active`` / ``stop`` / ``resume``）；
- **适配层**（两个控制器）：只留平台落点——怎么读光标（``_cursor_pos``）、
  怎么把目标态落到窗口（``_apply_through``）、怎么作废各自的落点缓存
  （``_invalidate_through_cache``）、显示后要不要额外对账（``_after_resume``）。

不为"共用控制流"付行为代价：两边的落点语义差别是结构性的（Windows 读扩展
样式位有低频校正窗口；X11 有输入区域形状重建、判死回退、显示后延迟对账），
所以合并的边界画在"该不该穿透 / 多久问一次"这一层——那里的答案天生与平台无关。

**seam 不变**：光标读取留在适配层的 ``_cursor_pos``（函数体读该模块自己的全局
``QCursor``），因此对 ``pet.platform_win.QCursor`` /
``pet.platform_passthrough.QCursor`` 的 monkeypatch 仍然生效——测试替换的是
操作系统边界，不是本模块。
"""

from __future__ import annotations

import logging

from PySide6.QtCore import QPoint, QRect, QTimer


def passthrough_decision(*, mouse_through: bool, press_active: bool,
                         visible: bool, inside_bounds: bool,
                         transparent_pixel: bool) -> bool:
    """该不该把窗口设成输入穿透（纯函数：两个控制器共用同一张真值表）。

    分支顺序即语义：

    1. ``mouse_through``（用户手动穿透开关）→ 恒穿透；
    2. 拖拽中（``_press_global`` 非 None）或窗口不可见 → 恒不穿透
       （拖拽期必须持续收到鼠标事件；隐藏窗口不收事件）；
    3. 光标在窗口包围盒外 → 不穿透（那里的样式没有意义，且盒内判定要付
       逐像素命中查询的钱）；
    4. 否则看逐像素命中：光标处没有任何 sprite 的不透明像素 = 穿透到下层应用。

    ``pet/input_region.py`` 的区域语义按同一顺序折叠这三条强制分支——两处
    顺序必须一致，否则"区域"与"整窗开关"在同一个窗口事实上给出不同结论。
    """
    if mouse_through:
        return True
    if press_active or not visible:
        return False
    if not inside_bounds:
        return False
    return bool(transparent_pixel)


class PerPixelInputController:
    """逐像素输入穿透控制流（Windows / X11 / macOS 共用一份）。

    子类只提供平台落点（见模块 docstring 的四个钩子）；本类持有：

    - 轮询三档常量（靠近 10ms / overlay 远处 25ms / legacy 远处 50ms / 拖拽 100ms）；
    - 「该不该穿透」的窗口事实摊平（``should_click_through``）；
    - 「多久问一次」的定档（``_cursor_near_pet`` / ``_sync_poll_interval``）；
    - 拖拽降频与停表/恢复的对称收发（``set_drag_active`` / ``stop`` / ``resume``）。
    """

    NORMAL_POLL_INTERVAL_MS = 10
    #: 光标在**窗口包围盒外**的低频档（legacy 小窗）：逐像素判定必然无命中。
    IDLE_POLL_INTERVAL_MS = 50
    #: overlay 形态里光标远离所有可见宠物时的低频档（C3F）。Astra P2：50ms
    #: 在 2000px/s 快速移动下可能跨过整个"靠近"边距；25ms 把窗口缩到一半，
    #: 同时仍比 100Hz 常开少 75% 的轮询。legacy 小窗仍用 50ms。
    OVERLAY_IDLE_POLL_INTERVAL_MS = 25
    DRAG_POLL_INTERVAL_MS = 100
    #: 「靠近宠物」的定档边距（逻辑像素）：光标落在任一可见 sprite 的
    #: ``paint_bounds()`` 外扩这么多以内 → 10ms 档。
    #:
    #: 25ms 档下光标每次轮询最多移动 ``25ms × 速度``：2000px/s = 50px，
    #: 4000px/s = 100px；128px 让常规快速移动在进身前一个档位内切回 10ms。
    #: 任何有限边距都不构成数学保证（极快甩动仍可能跨过），这里是工程折中，
    #: 不回退成 100Hz 常开。
    NEAR_PET_MARGIN_PX = 128

    #: 日志里的平台名（``更新 <平台名> 逐像素鼠标穿透失败``）：两个适配层各自
    #: 一行的诊断可读性照旧，控制流仍只有一份。
    _LOG_NAME = ""

    def __init__(self, window) -> None:
        self._window = window
        self._timer = QTimer(window)
        self._timer.setInterval(self.NORMAL_POLL_INTERVAL_MS)
        self._timer.timeout.connect(self.refresh)
        self._timer.start()

    # ------------------------------------------------------------ 平台落点（子类实现）
    def _cursor_pos(self) -> QPoint:
        """当前全局光标位置。

        **平台适配点**：子类用自己模块里的 ``QCursor`` 读，测试对该模块全局名
        的 monkeypatch 才继续有效（见模块 docstring 的 seam 段）。
        """
        raise NotImplementedError

    def _apply_through(self, enabled: bool):
        """把目标穿透态落到窗口；返回该平台的落点结果（未落盘时按平台约定）。"""
        raise NotImplementedError

    def _invalidate_through_cache(self) -> None:
        """作废子类自己的落点缓存（停表/恢复/显示后对账共用这一处入口）。"""
        raise NotImplementedError

    def _after_resume(self) -> None:
        """``resume()`` 的最后一步：默认无动作（需要显示后对账的平台覆盖）。"""
        return None

    # ---------------------------------------------------------------- 判定（协议入口）
    def should_click_through(self, global_pos: QPoint) -> bool:
        win = self._window
        mouse_through = bool(getattr(win, "mouse_through", False))
        press_active = getattr(win, "_press_global", None) is not None
        visible = bool(win.isVisible())
        # 廉价事实先短路：命中判定要遍历全部 sprite 的粗筛+alpha 查询，只在
        # 前三条都不短路时才算。
        inside_bounds = False
        transparent_pixel = False
        if not mouse_through and not press_active and visible:
            local = win.mapFromGlobal(global_pos)
            inside_bounds = QRect(0, 0, win.width(), win.height()).contains(local)
            if inside_bounds:
                transparent_pixel = bool(win._is_transparent_at(local))
        return passthrough_decision(
            mouse_through=mouse_through, press_active=press_active,
            visible=visible, inside_bounds=inside_bounds,
            transparent_pixel=transparent_pixel)

    def _cursor_inside_window(self, global_pos: QPoint) -> bool:
        """光标是否落在窗口包围盒内（legacy 窗口的定档判据）。"""
        win = self._window
        local = win.mapFromGlobal(global_pos)
        return QRect(0, 0, win.width(), win.height()).contains(local)

    def _cursor_near_pet(self, global_pos: QPoint) -> bool:
        """定档判据（C3F）：光标是否靠近任一**可见** sprite 的绘制外接矩形。

        overlay 铺满整屏时窗口包围盒恒为真，用它定档等于 10ms 档常开——光标在
        屏幕另一角也在每 10ms 跑一遍全部 sprite 的 alpha 判定（剖析：refresh +
        包围盒判定 + ``should_click_through`` 占主线程 8-12%）。改成"靠近宠物"：
        任一可见 sprite 的 ``paint_bounds()`` 外扩 ``NEAR_PET_MARGIN_PX`` 内
        → 10ms（逐像素跟手语义不变），否则 25ms；光标朝宠物移动时最迟一个
        距离档间隔内切回高频。

        没有 ``sprites`` 字段的窗口（legacy ``PetWindow`` / 测试替身）**退回窗口
        包围盒语义**：那种窗口本身就只有宠物大小，用"靠近宠物"判会把常驻的
        10ms 误降频。有 ``sprites`` 字段但一只可见的都没有（空窗/全藏起来）
        → 25ms：屏幕上没有任何像素需要逐像素判定。

        **Astra P2**：任何一只 sprite 的 ``paint_bounds()`` 抛
        ``AttributeError/RuntimeError`` 时按"靠近"处理（保快档）并返回 True，
        让 ``refresh`` 继续走 ``should_click_through``——不能因为定档失败就把
        穿透决策整段跳过（``mouse_through=True`` 这类本来能立即收敛的状态会停在旧样式）。

        **只定档、不改判定**：``should_click_through`` 的命中真值表一字未动。
        """
        win = self._window
        sprites = getattr(win, "sprites", None)
        if sprites is None:
            return self._cursor_inside_window(global_pos)
        local = win.mapFromGlobal(global_pos)
        margin = self.NEAR_PET_MARGIN_PX
        try:
            for sprite in list(sprites):
                if not getattr(sprite, "visible", True):
                    continue
                bounds = getattr(sprite, "paint_bounds", None)
                rect = bounds() if callable(bounds) else None
                if rect is None:
                    rect_of = getattr(sprite, "rect", None)
                    rect = rect_of() if callable(rect_of) else None
                if rect is None or rect.isNull():
                    continue
                if rect.adjusted(-margin, -margin, margin, margin).contains(local):
                    return True
        except (AttributeError, RuntimeError):
            # 定档失败不能阻断穿透决策：保快档，交给 should_click_through 收敛。
            return True
        return False

    def _sync_poll_interval(self, near: bool) -> None:
        """按光标是否靠近宠物切档：靠近 10ms；overlay 远处 25ms；legacy 远处 50ms。

        拖拽中（``_press_global`` 非 None）不参与定档：100ms 档由
        ``set_drag_active`` 独占（拖拽期 ``should_click_through`` 恒 False，
        轮询只是保活）。
        """
        if getattr(self._window, "_press_global", None) is not None:
            return
        if near:
            target = self.NORMAL_POLL_INTERVAL_MS
        elif getattr(self._window, "sprites", None) is None:
            target = self.IDLE_POLL_INTERVAL_MS           # legacy 小窗：50ms
        else:
            target = self.OVERLAY_IDLE_POLL_INTERVAL_MS   # overlay 远处：25ms
        if self._timer.interval() != target:
            self._timer.setInterval(target)

    def refresh(self) -> None:
        try:
            pos = self._cursor_pos()
            self._sync_poll_interval(self._cursor_near_pet(pos))
            self._apply_through(self.should_click_through(pos))
        except (AttributeError, OSError, RuntimeError):
            logging.debug(f"更新 {self._LOG_NAME} 逐像素鼠标穿透失败",
                          exc_info=True)

    # ---------------------------------------------------------------- 轮询表生命周期
    def set_drag_active(self, active: bool) -> None:
        """拖拽按下/松手时切换轮询频率。

        拖拽（``_press_global`` 非 None）期间 ``should_click_through`` 恒返回
        False，每 10ms 轮询纯属空转：降频到 100ms 减少平台调用。松手后立即按
        光标位置重新定档（盒内 10ms / 盒外 50ms）并强制刷新一次穿透状态；
        非拖拽状态重复调用是 no-op。
        """
        if active:
            if self._timer.interval() != self.DRAG_POLL_INTERVAL_MS:
                self._timer.setInterval(self.DRAG_POLL_INTERVAL_MS)
            return
        if self._timer.interval() == self.NORMAL_POLL_INTERVAL_MS:
            return
        self._timer.setInterval(self.NORMAL_POLL_INTERVAL_MS)
        self.refresh()

    def stop(self) -> None:
        """停表（隐藏/关闭），并清掉穿透态（``mouse_through`` 除外）。

        缓存作废的理由：停表期间窗口可能被外部改写/重建，下次 refresh 必须重新
        读一遍真实状态。清穿透态是让「未显示」与「未穿透」对齐：隐藏窗口留着
        穿透位没有意义，重新显示时由 ``resume``（同步收敛）与延迟对账重新建立
        正确状态；用户手动穿透开关（``mouse_through``）是用户意愿，保留。
        """
        self._timer.stop()
        self._invalidate_through_cache()
        if not bool(getattr(self._window, "mouse_through", False)):
            try:
                self._apply_through(False)
            except (AttributeError, OSError, RuntimeError):
                pass

    def resume(self) -> None:
        """隐藏后恢复（与 ``stop()`` 对称）：重开轮询表并立即收敛一次穿透态。

        停表期间窗口样式可能被外部改写、原生窗口也可能被重建，故先作废缓存
        再 refresh —— 「显示即立刻写正确穿透态」是硬要求：显示后不能有一段
        时间按陈旧样式吞掉点击。平台特有的显示后对账挂在 ``_after_resume``。
        """
        self._invalidate_through_cache()
        self.refresh()
        self._timer.start()
        self._after_resume()
