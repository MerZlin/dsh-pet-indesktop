# -*- coding: utf-8 -*-
"""非 Windows 逐像素输入穿透 —— Qt 属性 + 原生输入穿透标志的轮询实现。

背景（发布阻断级）：新架构默认拓扑是全屏 overlay（``pet/overlay_window.py``：
一个全屏透明窗承载全部 sprite）。逐像素穿透此前只有 Windows 实现
（``pet/platform_win.py`` 的 ``WindowsPerPixelInputController``：WS_EX_TRANSPARENT
扩展样式位 + 光标轮询）；Linux/macOS 上整屏 overlay 就是一个整屏输入区，桌面
点击被整块吞掉。本模块把**同一套轮询协议**落到非 Windows 平台：

- **轮询档位 / 判定真值表 / 拖拽降频 / 停表恢复**：与 Windows 控制器共用
  ``pet/per_pixel_input.py`` 的同一份控制流（曾经各一份逐字副本，F5 R5）；
- **落点**不同：Windows 写扩展样式位，这里写 Qt 窗口的
  ``WA_TransparentForMouseEvents`` 属性 + ``Qt::WindowTransparentForInput`` 标志，
  X11 上还写窗口**输入区域**。

为什么两处都要写（Qt 6.8 源码证据 + 本机 offscreen 实测）：

1. ``QWidget::setAttribute(WA_TransparentForMouseEvents)`` 只翻 QWidget 自己的
   属性位（qwidget.cpp:11516 的 case 是空实现）。属性转成窗口标志的
   ``QWidgetPrivate::adjustFlags``（qwidget.cpp:933）只在**窗口创建**时
   （``QWidgetPrivate::init``，qwidget.cpp:995）与 ``setWindowFlags``
   （qwidget.cpp:11020）各跑一次——窗口已创建后再设属性**不会**下发到平台层
   （本机 offscreen 实测：``windowHandle().flags()`` 不变）；属性本身只保证
   应用内事件不再投给该窗口（qapplication.cpp:744-760 ``pickMouseReceiver``）。
2. 跨应用穿透由平台层执行，入口都是窗口标志 ``Qt::WindowTransparentForInput``：
   X11 在 ``QXcbWindow::create`` / ``setWindowFlags`` 里翻成 XFixes 输入形状
   （qxcbwindow.cpp:978、943、1278），macOS 在 ``QCocoaWindow::setWindowFlags``
   里翻成 ``[NSWindow setIgnoresMouseEvents:]``（qcocoawindow.mm:733-742）。
   两条路径都支持 ``QWindow::setFlag`` **原地更新**（qwindow.cpp:979-988 →
   ``platformWindow->setWindowFlags``），不重建原生窗口——这正是 10ms 级切换
   能用的原因（``QWidget::setWindowFlag`` 走 ``setParent`` 会重建原生窗口，
   全屏 overlay 上必然频闪）。

分层：**该不该穿透**是纯函数 ``passthrough_decision``（在 ``pet/per_pixel_input.py``，
离线可穷举），Qt 层只负责把窗口事实摊平喂进去、把结论落到窗口上。

**显示契约**（三拍，少一拍就会有一段「状态读起来对、平台侧其实没生效」）：

1. ``showEvent`` 里 ``resume()`` 同步收敛一次——``show()`` 返回时穿透态已经正确，
   不必等 10ms 首拍定时器；
2. ``resume()`` 的最后一步（钩子 ``_after_resume``）排一次延迟对账
   ``_reconcile_after_show``（``singleShot(0)``）：
   X11 上置顶标志触发的原生重建发生在 ``QXcbWindow::show()``，**晚于** showEvent；
   新窗口沿用旧的 ``m_transparent`` 缓存会让 ``setTransparentForMouseEvents(True)``
   早退、空输入区域不重建，而属性/标志/句柄可能全都读起来「已一致」。对账因此不看
   缓存，直接对当前目标态做一次**先清再立**的真重放；
3. 之后轮询表按光标位置 10/50ms 接管常规收敛。

未在本机验证（诚实登记）：X11/macOS 的真实跨应用穿透行为本机（Windows）无法
执行。已知边界：X11 缺 XFixes 扩展时 ``QXcbWindow::setTransparentForMouseEvents``
会静默早退（qxcbwindow.cpp:1279-1281）；Wayland 原生会话（非 XWayland）下
Qt 是否处理该标志未验证。见交付报告「未实测项」。
"""

from __future__ import annotations

import logging
import time
from typing import TYPE_CHECKING

from PySide6.QtCore import QPoint, QRect, QTimer, Qt
from PySide6.QtGui import QCursor

from . import input_region
from . import platform_facts
from . import platform_x11_input
from .per_pixel_input import PerPixelInputController
from .per_pixel_input import passthrough_decision as passthrough_decision

if TYPE_CHECKING:
    from .overlay_window import OverlayWindow

_TRANSPARENT_ATTR = Qt.WidgetAttribute.WA_TransparentForMouseEvents
_TRANSPARENT_FLAG = Qt.WindowType.WindowTransparentForInput


class QtPerPixelInputController(PerPixelInputController):
    """非 Windows 逐像素输入穿透：Qt 属性 + 原生输入穿透标志 + 光标轮询。

    判定 / 定档 / 拖拽 / 轮询表生命周期在 ``pet/per_pixel_input.py``（两个平台
    唯一一份）；本类只留 Qt 落点：Qt 属性 + 原生标志的读写、原生窗口句柄变化
    的重放、X11 输入区域，以及显示后的延迟对账。跨平台一致性仍由
    ``tests/test_platform_passthrough.py`` / ``tests/test_poll_near_pet.py`` 钉住。
    """

    _LOG_NAME = "Qt"

    #: 显示后延迟对账的延迟拍数：0 = 下一事件循环拍，此时平台显示（X11 的
    #: ``QXcbWindow::show()`` 里可能还有一次置顶标志触发的原生重建）已完成。
    RECONCILE_DELAY_MS = 0

    #: X11 输入区域的**形状重建**节拍（毫秒，A1）。形状是逐格采样 alpha 得来的
    #: （``pet/input_region.py``），全屏 overlay 上每次重建随精灵数量线性增长，
    #: 10ms 档没必要重算；区域一旦设上由 X 服务器原子命中，本拍不重建只是让
    #: "刚出现的新像素"最多晚 100ms 变可点——比整窗开关的误判小得多。
    REGION_REBUILD_MS = 100

    # 类级默认值：测试可以 ``object.__new__`` 绕过 __init__ 拼控制器（同
    # platform_win 惯例）。记的是上一次真写时用的**原生窗口句柄**（见
    # ``_handle_win_id``）：None = 还没写过，句柄变化 = 平台重建过原生窗口，
    # 两种情况都必须真重放（不能信「属性/标志读起来已一致」）。
    _applied_win_id: int | None = None
    #: 上一次真写的**目标态**（macOS 专用短路，见 ``_apply_through``）。
    _applied_state: bool | None = None
    #: X11 输入区域（A1）：上一次落盘的穿透目标态（None = 还没写）。
    _region_state: bool | None = None
    #: X11 输入区域**判死**标志：探测失败或落盘失败后为真，之后每拍直接走整窗
    #: 开关（回退是终态，不在死路上反复试）。
    _region_unavailable: bool = False
    #: 上一次重建形状的时刻（``time.monotonic()``，秒）。
    _region_built_at: float = 0.0

    # ---------------------------------------------------------------- Qt 落点
    def __init__(self, window: "OverlayWindow") -> None:
        super().__init__(window)

    def _cursor_pos(self) -> QPoint:
        """当前光标位置（真 ``QCursor`` 读取点：测试 patch 的就是本模块的它）。"""
        return QCursor.pos()

    def _invalidate_through_cache(self) -> None:
        """作废三种落点缓存：整窗落盘态、macOS 自记态、X11 输入区域态。"""
        self._applied_win_id = None
        self._applied_state = None
        # 区域同样作废：显示阶段平台可能重建原生窗口，新 XID 上没有输入形状。
        self._region_state = None

    def _after_resume(self) -> None:
        """显示后延迟对账：兜住「平台显示阶段又重建了原生窗口」。

        由 ``per_pixel_input.PerPixelInputController.resume`` 在重开轮询表之后
        调用——对账只在"显示完成"这一拍有意义，与停表/恢复的对称性写在一处。
        """
        QTimer.singleShot(self.RECONCILE_DELAY_MS, self._window,
                          self._reconcile_after_show)

    # ---------------------------------------------------------------- 落点（薄 Qt 层）
    @staticmethod
    def _handle_win_id(win, handle) -> int:
        """当前原生窗口句柄：优先 QWindow 的 winId（活读），退到 QWidget 的值。

        ``QWidget::winId()`` 返回 widget 侧缓存；平台在 ``QXcbWindow::show()`` 里
        重建原生窗口时它不会更新，用它判「句柄是否变化」会漏检——漏掉的正好是
        X11 置顶重建这一类。``QWindow::winId()`` 是 ``platformWindow->winId()``
        的活读，重建后立刻是新值（X11 上是新 XID）。
        """
        if handle is not None:
            return int(handle.winId())
        return int(win.winId())

    def _apply_through(self, enabled: bool, *, force: bool = False) -> bool:
        """把目标穿透态落到窗口：Qt 属性 + 原生输入穿透标志。

        状态已是目标态时直接跳过（返回 False）——10ms 档下这必须是纯内存比较，
        否则每 tick 都要改一次窗口。跳过条件三条同时成立：属性是目标态、原生
        标志是目标态、**原生窗口句柄未变**（判据见 ``_handle_win_id``）。

        「真重放」（先清再立：``False`` 写一次再写目标值）在两种情况下必须做：

        1. ``force=True``——show 之后的延迟对账（见 ``_reconcile_after_show``）：
            X11 上置顶标志触发的原生重建发生在 ``QXcbWindow::show()``，晚于
            ``QWidget::showEvent`` 的第一次收敛；重建后的新窗口沿用旧的
            ``m_transparent`` 缓存，``setTransparentForMouseEvents(True)`` 早退、
            **空输入区域不重建**，而属性/标志/句柄可能全都读起来「已一致」，正常
            轮询于是永久跳过。只有真写一遍（先清缓存再立）才能把状态压回平台。
        2. 检测到原生窗口重建（句柄变化）——同款平台缓存风险（``platform_win``
           对扩展样式位有同款防御）。

        读属性/读标志都是纯 Qt 内存读（无系统调用），所以不需要 Windows 侧那种
        「每 N 次 refresh 才校正一次」的低频窗口：属性被外部改写会在一个 tick
        内被收敛回来。
        """
        win = self._window
        if self._apply_region(enabled, force=force):
            return True
        handle = win.windowHandle()
        win_id = self._handle_win_id(win, handle)
        recreated = self._applied_win_id is not None and self._applied_win_id != win_id
        if not force:
            # macOS 专用短路（issue #314）：QCocoaWindow 读不回
            # ``WindowTransparentForInput``（下面的 ``flag_ok`` 在 macOS 恒为
            # False），于是每个轮询 tick 都重设窗口 flags——而
            # ``QCocoaWindow::setWindowFlags`` 伴随原生窗口重建并把本 App
            # **激活**，用户的前台窗口被踢成失活。macOS 上以本控制器自记的
            # 落窗状态为准：已是目标态且句柄未变就什么也不做。
            # 但属性侧（``WA_TransparentForMouseEvents``）在 macOS 同样可读
            # （纯 Qt 内存读），外部改写属性仍然走读回收敛——自记状态只替
            # 读不回的标志侧背书，不替读得回的属性侧背书。
            if platform_facts.is_macos() and not recreated:
                if (self._applied_state is not None
                        and bool(self._applied_state) == enabled
                        and bool(win.testAttribute(_TRANSPARENT_ATTR)) == enabled):
                    return False
            attribute_ok = bool(win.testAttribute(_TRANSPARENT_ATTR)) == enabled
            flag_ok = (handle is None
                       or bool(handle.flags() & _TRANSPARENT_FLAG) == enabled)
            if attribute_ok and flag_ok and not recreated:
                return False
        pair = force or recreated
        if pair:
            # 先清：同名写入会被 QWidget::setAttribute / QWindow::setFlag 早退吃掉，
            # 而平台侧缓存可能仍认为「已是目标态」。
            win.setAttribute(_TRANSPARENT_ATTR, False)
        win.setAttribute(_TRANSPARENT_ATTR, enabled)
        if handle is not None:
            if pair:
                handle.setFlag(_TRANSPARENT_FLAG, False)
            handle.setFlag(_TRANSPARENT_FLAG, enabled)
        self._applied_win_id = win_id
        self._applied_state = enabled
        return True

    # ---------------------------------------------------------------- X11 输入区域（A1）
    def _sprite_bounds(self, sprite) -> QRect | None:
        """精灵绘制矩形（粗筛口径与 ``overlay_window.sprite_at`` 相同）。"""
        getter = getattr(sprite, "paint_bounds", None)
        rect = getter() if callable(getter) else getattr(sprite, "rect", None)
        if callable(rect):
            rect = rect()
        if rect is None or rect.isNull() or rect.width() <= 0 or rect.height() <= 0:
            return None
        return rect

    def _sample_region(self) -> tuple[tuple[int, int, int, int], ...]:
        """无 ``sprites`` 的窗口（legacy 单窗）：按窗口**自己的**逐像素判据采样。

        复用 ``window._is_transparent_at``——**同一份判据**，所以区域与既有命中测试
        不会分叉（"点得到的地方"与"画出来的地方"永远是同一个定义）。窗口是宠物
        大小（几百像素），stride 4 下每拍几千次内存读，与 overlay 的逐精灵采样同量级。

        判据缺失时按整窗可点处理：一个读不出形状的窗口多半就是不透明的小窗，此时
        "整窗可点"与今天的行为最接近；反过来（整窗穿透）会让宠物彻底点不到。
        """
        win = self._window
        width, height = int(win.width()), int(win.height())
        if width <= 0 or height <= 0:
            return ()
        probe = getattr(win, "_is_transparent_at", None)
        if not callable(probe):
            return ((0, 0, width, height),)
        stride = input_region.DEFAULT_STRIDE
        shape = input_region.sprite_shape(
            lambda x, y, _probe=probe: 0 if _probe(QPoint(x, y)) else 255,
            x=0, y=0, width=width, height=height, stride=stride)
        return input_region.scaled_region(
            input_region.input_region(shape), stride=stride, dx=0, dy=0)

    def _shape_region(self) -> tuple[tuple[int, int, int, int], ...]:
        """当前不透明区域（窗口局部像素坐标）：精灵逐个粗采样、并起来。

        没有 ``sprites`` 的窗口（legacy 单窗 / 测试替身）见 :meth:`_sample_region`。
        """
        win = self._window
        sprites = getattr(win, "sprites", None)
        if sprites is None:
            return self._sample_region()

        stride = input_region.DEFAULT_STRIDE
        rects: list[tuple[int, int, int, int]] = []
        for sprite in list(sprites):
            if not getattr(sprite, "visible", True):
                continue
            bounds = self._sprite_bounds(sprite)
            if bounds is None:
                continue
            alpha_at = getattr(sprite, "alpha_at", None)
            if not callable(alpha_at):
                continue
            # alpha_at 的坐标系是帧绘制矩形（与 overlay_window.sprite_at 同口径：
            # 逆旋转以它为轴），所以采样前要把窗口坐标换算过去。
            frame_rect = getattr(sprite, "rect", None)
            frame_rect = frame_rect() if callable(frame_rect) else bounds
            dx, dy = int(bounds.x()), int(bounds.y())
            try:
                shape = input_region.sprite_shape(
                    lambda x, y, _a=alpha_at, _r=frame_rect: _a(
                        QPoint(x - int(_r.x()), y - int(_r.y()))),
                    x=dx, y=dy, width=int(bounds.width()),
                    height=int(bounds.height()), stride=stride)
            except (AttributeError, RuntimeError, ValueError):
                # 单只精灵读不出来就跳过它：整块区域失败会让全屏变不可点。
                continue
            rects.extend(input_region.scaled_region(
                input_region.input_region(shape), stride=stride, dx=dx, dy=dy))
        return tuple(rects)

    def _apply_region(self, enabled: bool, *, force: bool = False) -> bool:
        """X11/XWayland：把目标态落成窗口**输入区域**。返回 True 表示已接管。

        为什么区域比整窗开关好：命中测试在 X 服务器里做，没有"轮询还没落"的窗口期，
        粒度也从不透明像素开始而不是整个窗口。代价是形状要采样（按
        ``REGION_REBUILD_MS`` 节流），以及像素级边界有 ``DEFAULT_STRIDE`` 的量化。

        返回 False 的两种情况，调用方会继续走整窗开关（今天的行为）：

        - 不是 Linux / 已判死 / 扩展不可用——**回退是终态**，不再每拍重试；
        - 本拍落盘失败或窗口 XID 过期——退回整窗开关**立刻**恢复安全态。

        安全方向是单向的：整屏吞点击是发布阻断级问题，短暂多穿透一次只是少点一下。
        """
        if not platform_facts.is_linux() or self._region_unavailable:
            return False

        win = self._window
        win_id = self._handle_win_id(win, win.windowHandle())
        # 与整窗路径同款防御（见 ``_apply_through`` 的 ``recreated``）：平台重建原生
        # 窗口时新 XID 上**没有**输入形状，而形状缺失 = 整窗可点 = 吞掉桌面点击。
        # 所以句柄一变就必须真重放，不能信 ``_region_state``。
        recreated = self._applied_win_id is not None and self._applied_win_id != win_id
        now = time.monotonic()
        stale = (now - self._region_built_at) * 1000.0 >= self.REGION_REBUILD_MS
        if not force and not recreated and self._region_state == enabled:
            # 穿透态（空区域）不随形状变化；不穿透态在节拍内沿用上一份形状。
            if enabled or not stale:
                return True

        rects = () if enabled else self._shape_region()
        result = platform_x11_input.apply_input_region(win_id, rects)
        if not result.applied:
            self._region_state = None
            if result.reason != "window-gone":
                # 真失败：判死，永久退回整窗开关（日志由 platform_x11_input 记一行）。
                self._region_unavailable = True
            return False

        self._region_state = enabled
        self._region_built_at = now
        # 区域接管后 Qt 侧的整窗开关必须让位：属性/标志为真会把区域内的事件
        # 也一并挡掉（那不是"穿透到桌面"，是"这只宠物点不到"）。
        if bool(win.testAttribute(_TRANSPARENT_ATTR)):
            win.setAttribute(_TRANSPARENT_ATTR, False)
        handle = win.windowHandle()
        if handle is not None and bool(handle.flags() & _TRANSPARENT_FLAG):
            handle.setFlag(_TRANSPARENT_FLAG, False)
        self._applied_win_id = win_id
        return True

    def _reconcile_after_show(self) -> None:
        """显示完成后的强制对账：不看缓存，把当前目标态真重放一遍（见 ``_apply_through``）。

        已经隐藏/关闭（``stop()`` 停过表）时早退：那条路径刚把穿透态清掉，迟到的
        对账不能又写回去。整个体包 try：这是异步投递（singleShot），投递方不知道
        窗口/控制器是否已被销毁，死包装器上的 Qt 调用会以 RuntimeError 冒成
        unraisable（同 overlay_window._alive 的处置口径）。
        """
        try:
            if not self._timer.isActive():
                return
            pos = self._cursor_pos()
            self._apply_through(self.should_click_through(pos), force=True)
        except (AttributeError, OSError, RuntimeError):
            logging.debug("显示后对账 Qt 逐像素穿透失败", exc_info=True)
