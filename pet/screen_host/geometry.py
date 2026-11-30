# -*- coding: utf-8 -*-
"""屏与几何：屏集合、窗口矩形、活动区与跨窗坐标换算的**唯一**归属。

宿主层的几何一半（宿主的存在与销毁见 ``hosts.py``，宿主对象本身见 ``host.py``）。
本模块以 mixin 形式被 ``OverlayShell`` 继承——不是新对象、也不搬状态：
``_hosts`` / ``_screen_list`` / ``_multi_mode`` 这些字段仍由壳持有，本层只拥有
读写它们的规则。

归本层（4.5.0 C 线之前全部写在 ``overlay_shell.py`` 里）：

- 屏集合与拓扑判定（``_seed_screens`` / ``_screens`` / ``_mixed_dpr`` /
  ``_scaled_multi_screen`` / ``_multi_window`` / ``_active_multi``）；
- 宿主窗矩形与活动区矩形集合（``_host_window_rect`` / ``_desktop_bounds`` /
  ``_screen_rect`` / ``_activity_rects`` / ``_host_activity``），以及喂行为/抛掷/
  探头的单矩形（``_probe_bounds``：整张虚拟桌面按同一换算基准并到本窗局部，
  没有第二套"逻辑并集"口径）；
- 跨窗坐标换算的唯一基准（``_frame_basis`` / ``_window_physical_origin`` /
  ``_window_scale`` / ``_window_frame`` / ``_sprite_pos_in`` /
  ``_host_rects_in_frame``）与逐只屏归属/DPR 对齐
  （``_screen_of_sprite`` / ``_screen_at_global`` / ``_advance_screen_sync`` /
  ``_throw_remembers_screen`` / ``_sync_sprite_screens``）；
- 精灵身体框 ↔ 宿主矩形比例（``_body_ratio`` / ``_place_body_ratio``）与默认
  右下角落位（``_default_corner_pos``：声明了 body_box 的角色按身体贴角，否则
  保持量整张画布的旧算式逐位不变）；
- 屏在宿主窗坐标系里的「上次已应用」矩形（``_compute_screen_rect_in_host`` /
  ``_screen_rect_in_host`` / ``_remember_applied_screen_rect``）与拓扑翻转前的
  比例快照/回位（``_capture_screen_ratios`` / ``_restore_screen_ratios``）；
- 几何应用（``_sync_host_geometry`` / ``_apply_geometry`` / ``_geometry_plan``）；
- 混合 DPI 跨屏这条**试验**能力的判据（``_mixed_cross_screen_live`` /
  ``_cross_screen_frames_trustworthy`` / ``_cross_screen_activity``）：开关打开
  且换算可信才允许跨屏，否则回退成今天「只留启动那块屏」的行为。契约见
  ``docs/MIXED-DPI-CROSS-SCREEN-CONTRACT-2026-10-26.md``（本机无混合缩放双屏，
  真实可见/可点未实机验证）。

不归本层：宿主的存在与销毁（``hosts.py``）、精灵生灭与跨屏调度、以及窗口上
呈现什么（``overlay_shell``）。跨层的两个调用口是壳的 ``_sync_bubble_origin`` /
``_end_drag``：几何换域之后气泡原点与在途拖拽必须跟着收，那属于呈现面。
"""

from __future__ import annotations

import logging

import shiboken6
from PySide6.QtCore import QPoint, QPointF, QRect, QRectF
from PySide6.QtGui import QGuiApplication

from .. import catalog, platform_facts
from ..pet_sprite import INTERACTION_THROWN
from .host import screen_name as _screen_name

logger = logging.getLogger(__name__)


def _screen_alive(screen: object) -> bool:
    """这个 QScreen 是否仍持有活的 C++ 对象（见 ``_screens``）。

    屏断开/驱动重置/全屏切换之后，Qt 可能先析构 QScreen 的 C++ 侧，
    ``screenRemoved`` 才姗姗到达，于是壳持有的字段里会短暂留着"包装还在、对象已死"
    的引用。``shiboken6.isValid`` 是 PySide6 给这种半死对象判生死的那一个判据；
    取不到结论时按"不可用"处理（失败关闭：宁可少一块屏，也不让一次
    ``availableGeometry()`` 把整条 showEvent→DPR 链打断）。
    """
    try:
        return bool(shiboken6.isValid(screen))
    except Exception:  # pragma: no cover - shiboken 不可用时按不可用处理
        return False


def _is_macos() -> bool:
    """当前是否走 macOS 分支。

    判据是 ``pet.platform_facts.is_macos()``——全仓唯一的平台事实来源，**每次现读**，
    不在本模块另存快照。原先这里按模块属性现读 ``pet.overlay_shell._IS_MACOS``
    （壳为此专门留着那个常量，只给本函数用），那份"每加一个模块就多一份快照"的
    写法已按 F5 收口删除；测试打桩点也随之变成
    ``monkeypatch.setattr(pet.platform_facts, "is_macos", lambda: True)``，
    与 ``platform_passthrough`` 等模块共用同一处 seam。
    """
    return platform_facts.is_macos()


class ScreenGeometry:
    """屏与几何的规则集（mixin）：见模块 docstring 的归属清单。"""

    # ------------------------------------------------------------ 屏集合与拓扑判定
    # ``_screen_list`` 是屏集合的真相源（建壳取一次，之后由屏事件维护）。
    # 两个判定的分工必须分清：``_multi_window()`` 是**想要**什么形态，
    # ``_active_multi()`` 是**此刻已应用**的形态（见两者各自的注释）。
    @staticmethod
    def _seed_screens(home) -> list:
        """建壳期的屏集合：Qt 枚举为准；枚举里没有家那块屏时就只认它。"""
        screens = list(QGuiApplication.screens())
        if home is None:
            return screens
        if not any(candidate is home for candidate in screens):
            return [home]
        return screens

    def _screens(self) -> list:
        """当前屏集合（窗口矩形、活动区与屏归属的取数源）。

        **只返回仍然活着的 QScreen。** 屏断开、驱动重置、全屏切换这类拓扑变化里，
        Qt 可能先把 QScreen 的 C++ 对象析构掉，而 ``screenRemoved`` 晚一步到达
        （``hosts.py`` 才据此剪 ``_screen_list``）。残留的失效对象一旦被
        ``availableGeometry()`` / ``devicePixelRatio()`` 取数就抛
        ``libshiboken: Internal C++ object (PySide6.QtGui.QScreen) already deleted``
        ——实机 2026-11-21 00:58:50 抓到的正是这条：全屏切换 →
        ``_show_all_hosts`` → ``showEvent`` → ``_feed_dpr`` → ``_sprite_screen``
        → ``_screen_of_sprite`` → ``_screen_at_global`` 当场中断，几何与夹取整条
        链随之失效（表现是探头姿态把角色放到屏幕外）。

        修复只做"读时过滤"、**不改 ``_screen_list``**：那张表与 ``_hosts`` 是一对
        一的，剪掉一项而宿主还在会让 ``host.screen`` 变成悬垂引用，屏的增删仍由
        ``hosts.py`` 的 ``screenAdded``/``screenRemoved`` 单点负责。过滤后为空时
        回退到 Qt 当前的活屏枚举，再空就返回空列表（调用方已有"不在任何屏上"
        的兜底分支，不会造出一个假屏）。
        """
        live = [screen for screen in self._screen_list if _screen_alive(screen)]
        if len(live) == len(self._screen_list):
            return live
        logger.warning(
            "屏集合里有 %d 个已被销毁的 QScreen（残留 %d 个活屏）；本次取数跳过它们，"
            "屏增删仍等 hosts 的 screenRemoved 收口",
            len(self._screen_list) - len(live), len(live))
        if live:
            return live
        return [screen for screen in QGuiApplication.screens() if _screen_alive(screen)]

    def _mixed_dpr(self) -> bool:
        """各屏设备像素比是否不一致（混合缩放）。

        一张合成窗只有一个 DPR：混合缩放下按并集铺窗，绘制会按**单一** DPR 缩放，
        与实际屏位置错位——实机表现是桌宠完全不可见、点不到（issue #307：主屏
        1920×1080@100% + 副屏 3200×2000@200%，把副屏调成 100% 就正常）。
        """
        ratios = {round(float(screen.devicePixelRatio() or 1.0), 3)
                  for screen in self._screens()}
        return len(ratios) > 1

    def _scaled_multi_screen(self) -> bool:
        """多屏且**任意一块**屏的 DPR ≠ 1（单窗坐标系在这种机器上不可靠）。

        Qt 6.12 在 Windows 上对**负原点屏**报的是混合坐标系：原点是原生像素、宽高
        是逻辑像素（本机实测，左侧副屏 1920×1080@125%：Win32 原生
        ``(-1920,0,1920,1080)``，Qt 报 ``(-1920,0,1536,864)``——x 差 384）。把这些
        矩形放进同一张窗的坐标空间时，屏与屏之间会凭空多出一段"无显示器空洞"、
        屏自己的外侧边缘反而没有边界：宠被钳在半块屏里、或走到看不见的地方
        （issue #310：双 4K@150%，A 在左）。
        """
        screens = self._screens()
        if len(screens) < 2:
            return False
        for screen in screens:
            if abs(round(float(screen.devicePixelRatio() or 1.0), 3) - 1.0) > 1e-6:
                return True
        return False

    def _active_multi(self) -> bool:
        """**此刻已经应用**的是每屏一窗形态吗（``_multi_mode`` 模型标志）。

        与 :meth:`_multi_window` 的分工必须分清：那个是"**想要**什么形态"（按当前
        平台、屏幕与跨屏开关算出的目标），这个是"现在实际有几张窗"。拓扑重排的**决定**用前者，
        **坐标 / 几何 / 屏归属 / 落盘**一律用后者。

        混用的后果不是理论问题：补窗失败时（想要多窗、实际一张）窗口自己按单窗铺整张
        桌面，活动区却按多窗给 `(0,0,w,h)`——宠被算到别的屏，落盘还会把 1.5 这种
        错误比例写进档案。
        """
        return bool(self._multi_mode)

    def _multi_window(self) -> bool:
        """判断目标拓扑是否采用每屏一窗（须开启允许跨屏）。

        多屏时，混合 DPR 或任一屏 DPR 非 1 都使用每屏一窗，避免单窗的绘制倍率
        或坐标映射错位；各屏缩放相同但非 1 也属于此条件（见两个缩放判据）。
        macOS 多屏即使全部 DPR 为 1 也采用此拓扑，避免跨显示器的大窗口在副屏
        缓冲区有内容、桌面上却不可见；其它平台的全 1 倍缩放多屏仍使用单窗。
        """
        return self._cross_screen_allowed and (
            (_is_macos() and len(self._screens()) > 1)
            or self._mixed_dpr() or self._scaled_multi_screen())

    # ------------------------------------------------------------ 跨窗坐标换算
    # 窗口局部 → 全局的唯一基准（``_window_frame``）。跨 DPI 换算错一位就是
    # 实机上的「瞬移」，这一节的注释都是修过的故障记录，不许简化。
    @staticmethod
    def _window_physical_origin(overlay):
        """窗口的**原生（物理）**左上角；拿不到（非 Windows / 无原生窗）返回 None。

        混合 DPI 下逻辑原点不能当物理用：Qt 官方文档的 islands-of-screens ——
        屏的位置不随缩放变，逻辑桌面不是连续平面。跨窗换算必须走物理坐标。

        **返回 None 是语义的一部分**：调用方必须经 :meth:`_window_frame` 取基准，
        不能把这个值直接当物理原点用（macOS 退回逻辑原点却仍乘 DPR，双 2x 屏上
        原点被放大一倍——issue #354：副屏一半不可用、宠被判到主屏并瞬移）。
        """
        try:
            import ctypes
            from ctypes import wintypes

            rect = wintypes.RECT()
            ctypes.windll.user32.GetWindowRect(int(overlay.winId()), ctypes.byref(rect))
        except Exception:  # noqa: BLE001 - 非 Windows / 无原生窗：没有物理基准
            return None
        if rect.right <= rect.left and rect.bottom <= rect.top:
            return None
        return QPoint(rect.left, rect.top)

    @staticmethod
    def _window_scale(overlay) -> float:
        """窗口的局部→物理换算系数（Qt 的 devicePixelRatioF；读不到按 1.0）。"""
        try:
            ratio = float(overlay.devicePixelRatioF())
        except Exception:  # noqa: BLE001 - 窗口已销毁/替身无该接口
            return 1.0
        return ratio if ratio > 0 else 1.0

    def _frame_basis(self, overlay) -> tuple[str, QPointF, float]:
        """跨窗换算的**唯一**基准及其来源：``(basis, origin, k)``。

        ``basis`` 是 ``"physical"``（拿得到原生窗口矩形）或 ``"logical"``（拿不到）。
        :meth:`_window_frame` 只是它的两元组视图，两个读者不许各算一份——基准一
        漂，跨屏坐标就是实机上的「瞬移」。

        判据与取舍见 :meth:`_window_frame`：物理基准 = 原生左上角 + 该窗 DPR；
        逻辑基准 = Qt 逻辑原点 + **k = 1**（macOS/无原生窗，多乘一次 DPR 就是 #354）。
        """
        origin = self._window_physical_origin(overlay)
        if origin is not None:
            return "physical", QPointF(origin), self._window_scale(overlay)
        return "logical", QPointF(overlay.geometry().topLeft()), 1.0

    def _window_frame(self, overlay) -> tuple[QPointF, float]:
        """跨窗换算的**唯一基准**：``(origin, k)``，满足 ``global = origin + local*k``。

        两种基准各自自洽，选哪种由"能不能拿到原生矩形"决定——混用就是坐标链
        断开的那一环：

        - **物理基准**（Windows 且拿得到原生矩形）：origin = GetWindowRect 原生
          左上角（物理像素），k = 该窗 DPR。
        - **逻辑基准**（非 Windows / 拿不到原生矩形）：origin = Qt 逻辑全局原点，
          **k = 1**。macOS 的逻辑桌面是连续平面（每屏逻辑尺寸 = 物理 / DPR），
          跨窗只是纯平移；再乘一次 DPR 会把原点放大一倍——双 2x 屏（主
          (0,0)、副 (-1920,0) 逻辑）上副屏局部 1500 会被算成主屏局部 540
          （应为 3420），落点吸附随即把宠判到主屏并瞬移（#354）。

        算式在 :meth:`_frame_basis`（基准来源也在那儿），这里只取两个数。
        """
        _basis, origin, k = self._frame_basis(overlay)
        return origin, k

    def _host_rects_in_frame(self, host) -> list[tuple]:
        """每块屏的宿主窗在 ``host`` 窗局部坐标里的矩形 ``((screen, QRectF) ...)``。

        唯一算式（同一套基准）：``x = (o_S - o_H) / k_H``、``宽 = w_S * k_S / k_H``，
        其中 ``w_S`` 是该屏窗的**逻辑**宽。物理基准下这是同一个物理平面上的换算
        （先乘目标窗的 DPR 换成物理宽，再除源窗的 DPR 换回源窗逻辑）；逻辑基准下
        k 恒 1、退化为纯平移。

        **负原点屏的 x 是负数**，原样保留（#310：把它当"无效屏"或钳零，那块屏就
        永远接不到宠）。拖拽放宽域与混合缩放跨屏的可站立域共用这一份，不许各算
        一份（同一段换算写两遍必然漂）。
        """
        if not self._hosts or host is None:
            return []
        p_src, k_src = self._window_frame(host.overlay)
        rects = []
        for other in self._hosts:
            origin, k_dst = self._window_frame(other.overlay)
            geometry = other.overlay.geometry()
            rects.append((other.screen, QRectF(
                (origin.x() - p_src.x()) / k_src,
                (origin.y() - p_src.y()) / k_src,
                geometry.width() * k_dst / k_src,
                geometry.height() * k_dst / k_src)))
        return rects

    def _sprite_pos_in(self, sprite, source_overlay, target_overlay) -> QPointF:
        """这只的左上角换算到 ``target_overlay`` 的局部逻辑坐标（跨 DPI 正确）。

        源窗局部 →（``_window_frame`` 的基准）→ 目标窗局部。基准的两端必须同源：
        物理基准下两处 DPR 比例都要有（少了就位移几百像素——实机的"瞬移"）；
        逻辑基准下两端都是逻辑点，任何 DPR 乘法都会把原点放大一倍（#354）。
        """
        p_src, k_src = self._window_frame(source_overlay)
        p_dst, k_dst = self._window_frame(target_overlay)
        shared = QPointF(p_src.x() + sprite.pos.x() * k_src,
                         p_src.y() + sprite.pos.y() * k_src)
        return QPointF((shared.x() - p_dst.x()) / k_dst,
                       (shared.y() - p_dst.y()) / k_dst)

    # ------------------------------------------------------------ 窗口矩形与活动区
    # 宿主窗矩形（单窗 = 整桌面并集 / 多窗 = 本屏可用区）与活动区矩形集合，
    # 以及喂行为/抛掷/探头的单矩形边界——两者必须一起换。
    def _host_window_rect(self, screen) -> QRect:
        """该宿主窗口的全局矩形（多窗模式 = 该屏可用区）。"""
        if self._active_multi() and screen is not None:
            return QRect(screen.availableGeometry())
        return self._desktop_bounds(screen)

    def _probe_bounds(self, host) -> QRect:
        """边缘探头世界的边界：整张虚拟桌面换算到**本窗局部**（同一套换算基准）。

        单窗：就是本窗（覆盖整桌面）。**多窗（混合缩放）：必须是整张虚拟桌面
        换算到本窗局部**——否则窗的左缘会被当成"屏幕边缘"，而那里其实是与相邻屏
        相接的缝：探头的进入判定会在缝上触发，把宠物推到窗外、切成静止站姿
        （实机："那只子宠不动了、没有动画"）。

        算式 = :meth:`_host_rects_in_frame` 的并集（契约 §3 的唯一基准：
        ``x = (o_S - o_H)/k_H``、``宽 = w_S*k_S/k_H``），与拖拽放宽域、混合缩放
        跨屏的可站立域共用同一份。**不许**退回"各屏 ``availableGeometry()`` 的逻辑
        并集减本窗逻辑原点"：Windows 的逻辑桌面在混合 DPI 下是"屏的孤岛"（#310），
        各屏逻辑矩形拼起来不是一块平面，减出来的矩形既没按本窗 DPR 收放、也与
        平移/交接用的那套基准对不上。实测（1x + 2x、副屏在右）主窗的右缘被算到
        本地 3840——那是副屏**正中**，宠在副屏中间就被判成"贴右边"；副窗的左缘被
        算到 -1920，真实值（主屏左缘）是 -960。
        """
        if not self._active_multi():
            return QRect(host.bounds)
        rects = []
        for _screen, rect in self._host_rects_in_frame(host):
            aligned = rect.toAlignedRect()
            if aligned.width() <= 0 or aligned.height() <= 0:
                continue
            rects.append(aligned)
        if not rects:
            return QRect(host.bounds)
        union = rects[0]
        for rect in rects[1:]:
            union = union.united(rect)
        return union

    def _host_activity(self, host) -> list:
        """该宿主自己的活动区（多窗模式只有它那块屏，局部原点即本窗原点）。

        混合 DPI 跨屏（试验开关）生效时改为"本屏 + 其它各屏换算到本窗"（见
        :meth:`_cross_screen_activity`）：可站立域里没有邻屏那块矩形，抛掷物理
        与拖拽放宽域就永远够不到缝的另一侧（甩过去只是画到窗外、看不见）。
        """
        if self._active_multi():
            if self._mixed_cross_screen_live():
                return self._cross_screen_activity(host)
            bounds = host.bounds
            return [(host.screen, QRect(0, 0, bounds.width(), bounds.height()))]
        return self._activity_rects()

    # ------------------------------------------------------------ 混合 DPI 跨屏（试验）
    # 契约：docs/MIXED-DPI-CROSS-SCREEN-CONTRACT-2026-10-26.md（issue #360/#361）。
    # 一句话：开关打开 **且** 换算所需的量全都拿得到，才允许宠离开自己那块屏；
    # 任何一项拿不到立刻回退成"只留启动那块屏"。本机没有混合缩放的物理双屏，
    # 真实可见/可点由用户在自己的双屏上开试验开关实测。
    def _mixed_cross_screen_live(self) -> bool:
        """混合 DPI 跨屏此刻是否生效（试验开关 + 每屏一窗 + 换算可信）。

        逐条对应契约 §6 的回退条件，顺序即判据：
        ``_mixed_dpr()`` 为假 = 能力没有对象（全 1 倍多屏本来就同窗自由移动）；
        ``_active_multi()`` 为假 = 没达成每屏一窗 —— 单窗跨混合 DPR 正是 #307/#310
        的错渲染（一张窗只能一个 DPR），那条路上允许跨屏等于把宠放到看不见的地方；
        最后才问换算所需的量（:meth:`_cross_screen_frames_trustworthy`）。

        调用点都在几何事务里（建宿主、几何同步、活动区取值），不在每 tick 的路径上
        ——`_cross_screen_frames_trustworthy` 会去问原生窗口矩形。
        """
        if not bool(getattr(self, "_mixed_cross_screen_experimental", False)):
            return False
        if not self._cross_screen_allowed:
            return False
        if not self._mixed_dpr():
            return False
        if not self._active_multi():
            return False
        return self._cross_screen_frames_trustworthy()

    def _cross_screen_frames_trustworthy(self) -> bool:
        """跨窗换算所需的量是否齐全可信（任何一项不成立就回退，见契约 §6）。

        判据只有两类，都是"换算能不能算准"，不是"功能好不好用"：

        - **窗与屏一一对上**：每块屏都有自己的宿主窗、窗矩形非空、``k > 0``——
          缺窗或空窗时那张窗的原点与宽高没有意义，换算结果必然是错的；
        - **基准可信**：非 macOS 平台必须是物理基准。Windows 的逻辑桌面是"屏的
          孤岛"（负原点屏报的是原生 x + 逻辑宽高，#310），拿不到原生窗口矩形就
          没有可信的跨窗换算；macOS 的逻辑桌面是连续平面，逻辑基准本身就是准的
          （#354 的修法）。
        """
        screens = self._screens()
        hosts = list(getattr(self, "_hosts", ()) or ())
        if len(screens) < 2 or len(hosts) < 2:
            return False
        if any(host.screen is None or host.overlay is None for host in hosts):
            return False
        for screen in screens:
            if not any(host.screen is screen for host in hosts):
                return False
        for host in hosts:
            geometry = host.overlay.geometry()
            if geometry.width() <= 0 or geometry.height() <= 0:
                return False
            basis, _origin, k = self._frame_basis(host.overlay)
            if k <= 0.0:
                return False
            if basis != "physical" and not _is_macos():
                return False
        return True

    def _cross_screen_activity(self, host) -> list:
        """本宿主窗的可站立域：本屏 ``(0,0,bounds)`` + 其它各屏换算到本窗的矩形。

        别的屏那几块只做"过缝通行"用：宠真的跨到缝的另一侧之后，
        ``_place_sprite_in_physical_screen`` 会按同一套基准把它连同位置交给目标窗，
        这里的矩形不会让宠停在窗外。取整用 ``toAlignedRect()``（向外取整），宁可
        多半个像素也不把邻屏的边缘削掉——削掉的那一条又是一堵墙。
        """
        rects = [(host.screen, QRect(0, 0, host.bounds.width(), host.bounds.height()))]
        for screen, rect in self._host_rects_in_frame(host):
            if screen is host.screen:
                continue
            aligned = rect.toAlignedRect()
            if aligned.width() <= 0 or aligned.height() <= 0:
                continue
            rects.append((screen, aligned))
        return rects

    def _desktop_bounds(self, home=None) -> QRect:
        """窗口全局矩形 = 各屏**可用工作区**的并集包围矩形。

        用 availableGeometry 而不是 virtualGeometry：后者含每屏任务栏，窗口铺满
        它就是以"全屏矩形"存在，Wallpaper Engine / TrafficMonitor 这类按窗口矩形
        自判全屏的软件会把桌宠当成全屏应用（WE 暂停壁纸、TM 隐藏悬浮窗，#302）。

        **混合 DPR 时退化为家屏可用区**：宁可失去跨屏，也不能看不见（#307）。
        """
        # ``home`` 参数只为建壳期（宿主还没建、``self._screen`` 还是 None）
        if home is None:
            home = self._screen
        # 多屏且缩放不是 1:1、又没开跨屏：退化到启动那块屏。单窗在这种机器上
        # 铺整张虚拟桌面会把 Qt 那个混合坐标系（负原点屏的原生 x + 逻辑宽高，
        # 见 _scaled_multi_screen）当成真实桌面，宠被画到屏外（issue #310）。
        if home is not None and self._scaled_multi_screen() and not self._multi_window():
            return QRect(home.availableGeometry())
        rect = None
        for screen in self._screens():
            avail = QRect(screen.availableGeometry())
            rect = avail if rect is None else rect.united(avail)
        return rect if rect is not None else QRect()

    def _screen_rect(self, screen, *, multi=None) -> QRect:
        """某屏可用工作区在窗口局部坐标里的矩形（活动区的一块；比例/落位同源）。

        ``multi``：**几何事务**里要按"实际有几张窗"传，不能让它自己读判定——
        拓扑对齐失败时（某块屏的宿主建不起来）判定说多窗、实际只有一张窗，两套
        坐标系混用会把家屏的活动区写成窗口原点，(位置直接算坏)。
        """
        avail = QRect(screen.availableGeometry())
        if self._active_multi() if multi is None else multi:
            return QRect(0, 0, avail.width(), avail.height())
        desktop = self._desktop_bounds()
        return QRect(avail.translated(-desktop.x(), -desktop.y()))

    def _activity_rects(self, *, multi=None) -> list:
        """活动区（精灵可站立域）：``((screen, 局部矩形) ...)``。

        各屏可用工作区平移到窗口局部坐标后是**一组**矩形而不是并集：错位拼接
        的屏间空洞没有显示器，单矩形会让宠走进看不见的地方。关闭跨屏时只留家那
        块屏——窗仍铺满全桌面，但宠出不去；混合 DPR 时同样只留家那块（窗口本身
        已退化为家屏，见 ``_desktop_bounds``），**除非**混合 DPI 跨屏（试验开关）
        真的生效（``_mixed_cross_screen_live``）：那时这条过滤让位，可站立域由
        ``_host_activity`` 按每张窗给出。
        """
        screens = self._screens()
        home = self._screen
        mixed = self._mixed_dpr() and not self._mixed_cross_screen_live()
        rects = []
        for screen in screens:
            if screen is not home and (not self._cross_screen_allowed or mixed):
                continue
            rects.append((screen, self._screen_rect(screen, multi=multi)))
        return rects

    def _screen_at_global(self, point):
        """全局坐标落在哪块屏的可用区上（不在任何屏上返回最近的那块）。"""
        x, y = int(point.x()), int(point.y())
        screens = self._screens()
        for screen in screens:
            if screen.availableGeometry().contains(x, y):
                return screen
        if not screens:
            return None
        return min(screens, key=lambda s: self._center_distance(s, x, y))

    @staticmethod
    def _center_distance(screen, x: int, y: int) -> float:
        """点到某屏可用区中心距离的平方（不在任何屏上时的兜底取屏）。"""
        avail = screen.availableGeometry()
        cx = avail.x() + avail.width() / 2.0
        cy = avail.y() + avail.height() / 2.0
        return (cx - x) ** 2 + (cy - y) ** 2

    def _screen_of_sprite(self, sprite):
        """这只身体中心所在的屏（屏归属/逐只 DPR 的唯一判据）。"""
        host = self._host_of(sprite) or self._main_host
        if host is None or sprite is None:
            return self._live_screen_or_none(self._initial_screen)
        if self._active_multi():
            screen = host.screen
            if _screen_alive(screen):
                return screen
            # 多窗形态下 host.screen 也可能是"包装还在、C++ 已析构"的那一个
            # （屏断开/驱动重置时 screenRemoved 晚到）。绝不把它交给下游——
            # 下游第一件事就是 devicePixelRatio()/availableGeometry()，会当场抛
            # 并中断整条 DPR/几何链。退回按身体中心在活屏里重新归属。
            if getattr(host, "overlay", None) is None:
                return self._live_screen_or_none(None)
        origin = host.overlay.geometry().topLeft()
        body = sprite.body_rect()
        return self._screen_at_global(
            QPointF(origin.x() + body.x() + body.width() / 2.0,
                    origin.y() + body.y() + body.height() / 2.0))

    def _live_screen_or_none(self, preferred):
        """优先返回 ``preferred``，但它已死时退回当前活屏；全死时返回 None。

        这个兜底只服务"没有宿主可按身体中心归属"的入口（host/sprite 缺失、
        多窗宿主自己的屏已失效）。读时过滤而不是剪 ``_screen_list``，理由同
        :meth:`_screens`。
        """
        if preferred is not None and _screen_alive(preferred):
            return preferred
        live = self._screens()
        return live[0] if live else None

    def _advance_screen_sync(self, _dt=None) -> None:
        """每 tick 一次（advance 之后）：多屏时才逐只对齐屏归属与 DPR。

        单屏没有信息量（屏归属恒定、DPR 由屏信号重喂），故整段跳过——110Hz 下
        这是绝大多数用户的形态。
        """
        if len(self._screen_list) < 2:
            return
        self._sync_sprite_screens()
        # 拖拽中：弹簧每拍都在动，投影必须跟着刷新，否则缝上的另一半会定格；
        # 多窗的放宽域也跟着身体走（屏带变了地板线就跟着换）
        if self._drag_relaxed_sprite is not None:
            self._refresh_drag_domain()
            self._sync_drag_projection()
        if self._active_multi():
            # **每只每拍只判一次**（先收快照，宿主取判定当刻的归属）：按宿主遍历
            # 会把刚交接出去的那只在目标宿主里再判一次——身体正跨在缝上时两次
            # 判定的中心分属两屏，于是同一拍内 A→B→A，位置被 `add_sprite` 的单矩形
            # 钳回 A 的左缘（实测：物理 x 从 −180 跳到 0，看上去就是过缝瞬移，
            # 而且永远过不去）。混合 DPI 跨屏（试验）把可站立域扩到邻屏之后这条
            # 路径才真的会被走到；关着时身体中心恒在自己那块窗内，逐位不变。
            pending = [sprite for host in list(self._hosts)
                       for sprite in list(host.overlay.sprites)]
            for sprite in pending:
                if getattr(sprite, "_dragging", False):
                    continue
                if self._place_sprite_in_physical_screen(
                        sprite, self._host_of(sprite)):
                    self._throw_remembers_screen(sprite)
        else:
            # 单合成窗（全 1x 多屏）：没有"换窗"可判，跨屏只是同一张窗内移动，
            # 于是抛掷过缝永远走不到上面那条交接。归属的记账必须与多窗同口径：
            # 用户甩过去就是换屏（否则退出时 `_save_child_geometry` 仍按"临时
            # 承载"整段跳过，重启回原屏），机械搬迁一律不记——判据都在
            # `_throw_remembers_screen` 里，两条分支共用同一份。
            for host in list(self._hosts):
                for sprite in list(host.overlay.sprites):
                    if getattr(sprite, "_dragging", False):
                        continue
                    self._throw_remembers_screen(sprite)

    def _throw_remembers_screen(self, sprite) -> bool:
        """用户抛掷过缝后补记新屏归属，返回是否记了。

        两种拓扑共用的唯一判据：多窗是"交接刚换过窗"（
        ``_place_sprite_in_physical_screen`` 返真），单合成窗是"这一拍它在抛掷里"
        （跨屏只是同一张窗内移动，没有交接可判）。

        每拍兜底交接自己**不**改归属（``persist=False``）：拔屏、缩放/几何变化这些
        机械搬迁只搬位置，改归属会让「拔屏 → 插回来」回不到用户记住的那块屏。但
        抛掷是用户动作——这只真的被甩到另一块屏上了，归属必须跟着走。不记的后果是
        实机那条回归：甩到副屏、退出重启回主屏，退出日志里还留一条「几何未落盘」
        （退出时的几何自存看到「承载屏 ≠ 档案归属」，按临时承载整段跳过）。

        只有用户发起的抛掷才记归属；碰撞同样进 ``INTERACTION_THROWN``，但它只搬位置。
        守卫与拖拽收尾（``OverlayShell._restore_drag_domain``）逐条一致
        ——**关闭跨屏时不算换屏**（那时活动区只剩家那块屏，这只只是被临时摆在启动
        那块屏上；拖拽收尾同样在这条路上直接返回，见 ``_relax_drag_domain``）、原
        归属那块屏还活着（拔屏后的承载屏不是有意换屏），且这只不欠一次等屏恢复。
        只记一笔待写（磁盘写在退出/下一次几何自存里，见
        ``_remember_sprite_screen``）：这条路径跑在每 tick 上，不许在这里停 3 ms 写盘。
        单窗分支每拍都会调到这里，所以"当前屏已经是已记归属"必须早返回——否则
        每拍都要读一次槽档案判"原归属屏是否在线"（本机 ``read_slot_profile`` 实测
        中位 ≈0.19 ms；一次 300 拍的抛掷就是 300 次 JSON 读）。早返回只跳过一次
        **不会改变归属**的重复记账，槽档案留给真正换屏的那一拍读。
        """
        if (getattr(sprite, "interaction_state", None) != INTERACTION_THROWN
                or not getattr(sprite, "user_throw", False)):
            return False
        if not self._cross_screen_allowed:
            return False
        if getattr(sprite, "_awaiting_screen", None):
            return False
        slot = self._spawned_slots.get(sprite)
        if slot is None and sprite is getattr(self, "sprite", None):
            slot = 0
        if slot is None:
            return False
        screen = self._screen_of_sprite(sprite)
        if screen is None:
            return False
        name = _screen_name(screen)
        if getattr(sprite, "_pending_screen_assignment", None) == name:
            # 这一拍没有新信息：归属已经是这块屏，不重复记账，也不读槽档案。
            # 返回 False = 本次调用没有产生新的归属记录（返回值语义仍是"记了没有"）。
            return False
        stored = self._stored_screen_name(self._spawn_config_dir(), slot)
        if stored is not None:
            online = {_screen_name(screen) for screen in self._screens()}
            if stored not in online:
                return False
        self._remember_sprite_screen(sprite, screen)
        return True

    def _sync_sprite_screens(self) -> None:
        """每 tick 一次：把每只宠的屏归属与渲染 DPR 对齐到它的实际位置。

        跨屏不产生任何"移交"（同一张窗内自由移动），但两件事必须跟着走：
        ``sprite.home_screen``（档案 ``screen_name`` 的来源）与逐只 DPR（一张窗
        只有一个 DPR，每只的 pixmap/命中图按自己那块屏重建）。
        """
        keep_size = self._cross_screen_size_mode() == "keep"
        for host in self._hosts:
            sprites = list(host.overlay.sprites)
            for sprite in sprites:
                screen = self._screen_of_sprite(sprite)
                if screen is None:
                    continue
                sprite.home_screen = screen
                if not keep_size:
                    continue
                # 跨屏尺寸策略（4.5 小项）：**保持大小**在"每只的屏归属/DPR 即将
                # 变化"的这一处统一换算——拖拽过缝、抛掷过缝、拔屏搬移都走这条，
                # 所以不需要第二条几何链。换算幂等（同一目标 DPR 只做一次），
                # 与 `move_sprite_to_screen` 的显式调用不会叠加。
                try:
                    new_dpr = float(screen.devicePixelRatio() or 1.0)
                except (AttributeError, TypeError, ValueError):
                    continue
                old_dpr = float(getattr(sprite, "dpr", 1.0) or 1.0)
                if old_dpr <= 0 or new_dpr <= 0 or abs(new_dpr - old_dpr) < 1e-9:
                    continue
                apply_keep = getattr(self, "_apply_keep_size_scale", None)
                if callable(apply_keep):
                    apply_keep(sprite, old_dpr / new_dpr, new_dpr)
            host.overlay._feed_dpr()  # noqa: SLF001 - 宿主层与窗口的协作面

    # ------------------------------------------------------------ 精灵身体框 ↔ 宿主矩形
    # 比例取数与按比例落位的唯一算式：档案里的 rx/ry、换域回位、拆/并宿主的
    # 成员交接都走这两条（顺序契约见 ``OverlayShell._remap_sprite_ratio``）。
    @staticmethod
    def _body_ratio(sprite, rect: QRect) -> tuple:
        """身体框中心相对 ``rect`` 的比例（= 档案里 rx/ry 的口径）。"""
        body = sprite.body_rect()
        cx = body.x() + body.width() / 2.0
        cy = body.y() + body.height() / 2.0
        return ((cx - rect.x()) / rect.width(), (cy - rect.y()) / rect.height())

    @staticmethod
    def _place_body_ratio(sprite, rx: float, ry: float, rect: QRect) -> bool:
        """按比例落位（身体框中心落在 ``rect`` 的同比例点上）；位置是否真的变了。"""
        before = QPointF(sprite.pos)
        body = sprite.body_rect()
        offset_x = body.x() - sprite.rect().x()
        offset_y = body.y() - sprite.rect().y()
        sprite.set_pos(QPointF(
            rect.x() + rx * rect.width() - body.width() / 2.0 - offset_x,
            rect.y() + ry * rect.height() - body.height() / 2.0 - offset_y))
        return QPointF(sprite.pos) != before

    @staticmethod
    def _default_corner_pos(bounds: QRect, rect: QRect, sprite=None) -> QPointF:
        """默认右下角（sprite 左上角，overlay 局部坐标）：有身体框就按身体框落位。

        给了 ``sprite`` 且它声明了 body_box（``body_rect()`` 与 ``rect()`` 不等价）
        就按角色语义落位：**身体**右缘距可用区右缘 ``CORNER_MARGIN``、**身体**脚底
        贴可用区底。不传 ``sprite``、它没有 ``body_rect``、或身体框等于整张画布
        （未声明 body_box 的角色包与旧假 sprite）时保持旧算式（量整张画布）**逐位
        不变**——素材透明边距不许把没有身体框的路径挪动一个像素。

        为什么不能只量画布：画布含素材自身的透明边距，用户看到的是「宠没贴到角
        上」（shenshen 默认档身体右缘距边差出 100+px，而 ``CORNER_MARGIN`` 的意图
        只有 24px）。legacy 路径 ``window_placement._default_corner_pos`` 早已按
        body_box 修过，这里是它的 overlay 同口径实现：算式逐项一致，只把
        ``avail.right()`` 换成 ``bounds.x() + bounds.width() - 1``、身体偏移取
        ``body_rect() - rect()``（两者只差 sprite 当前 pos，偏移本身与 pos 无关）。
        """
        body = None
        getter = getattr(sprite, "body_rect", None) if sprite is not None else None
        if callable(getter):
            body = getter()
        if body is not None:
            off_x, off_y = body.x() - rect.x(), body.y() - rect.y()
            if (off_x, off_y, body.width(), body.height()) != (
                    0, 0, rect.width(), rect.height()):
                return QPointF(
                    bounds.x() + bounds.width() - catalog.CORNER_MARGIN
                    - off_x - body.width(),
                    bounds.y() + bounds.height() - off_y - body.height())
        return QPointF(bounds.x() + bounds.width() - 1 - rect.width()
                       - catalog.CORNER_MARGIN,
                       bounds.y() + bounds.height() - 1 - rect.height())

    # ------------------------------------------------------------ 屏在宿主窗里的矩形
    # 「上一次真正应用」的矩形是比例定标的唯一旧值来源：缩放信号到达时
    # ``availableGeometry()`` 已经是新尺寸，而精灵坐标还是旧形态。
    @staticmethod
    def _compute_screen_rect_in_host(screen, host) -> QRect:
        """现算：某块屏在指定宿主窗坐标系里的矩形（只看那张窗的原点，不看拓扑判定）。"""
        if screen is None or host is None:
            return QRect()
        origin = host.overlay.geometry().topLeft()
        return QRect(screen.availableGeometry()).translated(-origin.x(), -origin.y())

    def _screen_rect_in_host(self, screen, host) -> QRect:
        """某块屏在**指定宿主窗**坐标系里的矩形。

        取**上次已应用**的那份（``_applied_screen_rects``）：缩放信号到达时
        ``availableGeometry()`` 已经是新尺寸，而精灵坐标还是旧形态，现算会把旧坐标
        除以新宽高（实测 0.5 → 1.0，宠被扔到屏边）。缓存没有时才现算。
        """
        if screen is None or host is None:
            return QRect()
        # 首选**宿主当前活动区**里那块屏的矩形：它就是"上一次真正应用"的局部矩形
        # （物理/碰撞都在用它），缩放信号到达时它还是旧值，而 availableGeometry()
        # 已经变新了 —— 这正是比例定标需要的那份旧状态。
        for candidate, rect in getattr(host, "activity", ()) or ():
            if candidate is screen:
                return QRect(rect)
        cached = self._applied_screen_rects.get(_screen_name(screen))
        # 缓存要连**宿主身份**一起对：同名屏、或宿主被拆掉重建后，旧条目属于另一个
        # 坐标系原点，直接拿来量比例会错位。
        if cached is not None and cached[0] is host and not cached[1].isEmpty():
            return QRect(cached[1])
        return self._compute_screen_rect_in_host(screen, host)

    def _remember_applied_screen_rect(self, screen, host=None) -> None:
        """登记某块屏**此刻真正被应用**的宿主窗局部矩形（比例定标的唯一旧值来源）。"""
        if screen is None:
            return
        name = _screen_name(screen)
        if host is None:
            host = self._host_of_screen(screen)
        if host is None:
            return
        self._applied_screen_rects[name] = (host, self._compute_screen_rect_in_host(screen, host))

    def _capture_screen_ratios(self) -> list[tuple]:
        """记下每只的（屏归属，该屏内比例）；拓扑变化前调用，变化后按它回位。

        比例按**归属屏**的矩形算，不按宿主 ``bounds`` 算：单窗下 ``bounds`` 是整个
        虚拟桌面，多窗下才是单块屏——同一只宠在拓扑翻转前后用这两种口径量出来的
        比例不是一回事，直接拿宿主 bounds 会在拆窗时把它挪到主屏中间（实测
        1920 屏 + 1920 屏、身体中心 x=960，翻转后落到 x≈480）。
        """
        plan: list[tuple] = []
        for sprite in self._all_sprites():
            host = self._host_of(sprite)
            if host is None:
                continue
            assigned = self._assigned_screen(sprite) or host.screen
            if assigned is None or assigned not in self._screens():
                continue
            # 比例必须在**这只所在宿主的坐标系**里量。两种形态不能混用：
            # - 每屏一窗时，那张窗的原点就是该屏原点 → 归属屏在当地是 (0,0,w,h)；
            # - 单窗时所有屏共用一张窗，归属屏在当地是"可用区相对窗原点的平移"。
            # 而且这里不能读 `_multi_window()`：缩放信号到达时判定已经翻转，而
            # 精灵的坐标还是**旧**形态的（实测：拆窗时按新判定量出 0.25 而不是 0.5，
            # 宠从主屏正中掉到 25% 处）。
            rect = self._screen_rect_in_host(assigned, host)
            if rect.width() <= 0 or rect.height() <= 0:
                continue
            rx, ry = self._body_ratio(sprite, rect)
            plan.append((sprite, assigned, rx, ry))
        return plan

    def _restore_screen_ratios(self, plan: list[tuple]) -> None:
        """按 :meth:`_capture_screen_ratios` 的结果把每只放回自己那块屏的同一位置。"""
        for sprite, assigned, _rx, _ry in plan:
            host = self.host_for_screen(assigned)
            if host is None or host is self._host_of(sprite):
                continue
            # 先交出宿主（这一步只保证"在哪块屏"，精确位置下一步写）
            self.move_sprite_to_screen(sprite, assigned)
        for sprite, assigned, rx, ry in plan:
            host = self.host_for_screen(assigned)
            if host is None:
                continue
            self._place_body_ratio(
                sprite, rx, ry, self._screen_rect_in_host(assigned, host))

    # ------------------------------------------------------------ 几何应用
    # ``_sync_host_geometry`` 是几何变化的唯一入口（拓扑对齐 → ``_apply_geometry``），
    # 顺序不能变，每一步都是一个已修过的实机缺陷（见各自 docstring）。
    def _geometry_plan(self, host, *, multi=None) -> list:
        """(sprite, rx, ry, 新矩形)：几何变化前的**一次性取数**，必须在换域之前。

        比例取自换域之前的身体位置（换域会就地钳一次，那时旧比例已经没了）；新
        矩形按**同一块屏**认——旧活动区里含身体中心的那一块认定屏，那块屏没了
        （拔屏）就落到家那块屏，家也没了就落到整张窗。
        """
        desktop = self._desktop_bounds()
        new_rects = {screen: rect for screen, rect in self._activity_rects(multi=multi)}
        fallback = new_rects.get(self._screen, QRect(0, 0, desktop.width(),
                                                     desktop.height()))
        plan = []
        for sprite in list(host.overlay.sprites):
            body = sprite.body_rect()
            cx = body.x() + body.width() / 2.0
            cy = body.y() + body.height() / 2.0
            source = None
            target = fallback
            for screen, rect in host.activity:
                if QRectF(rect).contains(cx, cy):
                    source = QRect(rect)
                    target = new_rects.get(screen, fallback)
                    break
            if source is None:
                source = QRect(host.bounds)
            rx, ry = self._body_ratio(sprite, source)
            plan.append((sprite, rx, ry, target))
        return plan

    def _apply_geometry(self) -> None:
        """按**已应用形态**重算几何（``_sync_host_geometry`` 的对齐前置之后）。

        分支取 `_active_multi()`（模型标志），不取 `_multi_window()`（目标）：拓扑
        对齐失败时两者会不一致，按目标选分支会拿整桌面 bounds 当单屏分母，把位置
        算坏。
        """
        host = self._main_host
        if host is None:
            return
        multi = self._active_multi()
        if multi:
            # 多窗：每张窗跟**自己那块屏**的可用区走；探头边界同样用虚拟桌面
            # 拖拽中的会话先收尾：拖拽域（放宽到虚拟桌面）、投影、弹簧目标全是
            # 按旧几何算出来的，换域之后它们指向窗外，松手会把这只丢在无显示器的
            # 空洞里。
            for each in list(self._hosts):
                self._end_drag(each)
            for each in list(self._hosts):
                rect = QRect(each.screen.availableGeometry())
                if rect.isEmpty():
                    continue
                # 比例必须在换域**之前**取：``set_bounds`` 会就地按新域钳一次，
                # 那时旧比例已经没了（实测宽 1920→1600：比例被钳成绝对位置的比例）
                old_bounds = QRect(each.bounds)
                plan = [(sprite, *self._body_ratio(sprite, old_bounds))
                        for sprite in list(each.overlay.sprites)]
                old_origin = each.overlay.geometry().topLeft()
                each.overlay.setGeometry(rect)
                each.set_bounds(QRect(0, 0, rect.width(), rect.height()))
                self._remember_applied_screen_rect(each.screen, each)
                each.set_activity(self._host_activity(each))
                if each.probe is not None:
                    each.probe.set_bounds(self._probe_bounds(each))
                # 落点必须在换域**之后**写（``set_pos`` 受当前域钳制）
                for sprite, rx, ry in plan:
                    self._place_body_ratio(sprite, rx, ry, QRect(each.bounds))
                # 气泡跟随器/岛墙把窗原点缓存在自己身上：原点变了不同步就会留在
                # 旧全局坐标上（屏平移后气泡停在原地）
                self._sync_bubble_origin(each, old_origin)
                each.overlay._feed_dpr()  # noqa: SLF001 - 宿主层与窗口的协作面
            self._sync_sprite_screens()
            self._refresh_self_talk_image_cache_for_dpr()
            self._notice_mixed_cross_screen()
            return
        desktop = self._desktop_bounds()
        if desktop.isEmpty():
            # 一块屏都不剩（屏全拔了/会话收尾中）：没有几何可算，保持现状等屏回来
            # ——按空矩形同步会把每只宠钳到 (0,0)。
            return
        old_origin = host.overlay.geometry().topLeft()
        plan = self._geometry_plan(host, multi=multi)
        host.overlay.setGeometry(desktop)
        host.set_bounds(QRect(0, 0, desktop.width(), desktop.height()))
        host.set_activity(self._activity_rects(multi=multi))
        # 单窗下每块屏在窗里的位置也是"已应用状态"，同样要刷新给下一次比例定标用。
        for screen in self._screens():
            self._remember_applied_screen_rect(screen, host)
        for sprite, rx, ry, target_rect in plan:
            self._place_body_ratio(sprite, rx, ry, target_rect)
        self._sync_bubble_origin(host, old_origin)
        host.overlay._feed_dpr()  # noqa: SLF001 - 宿主层与窗口的协作面（几何变化常连带 DPR）
        self._sync_sprite_screens()
        self._refresh_self_talk_image_cache_for_dpr()
        self._notice_mixed_cross_screen()

    def _sync_host_geometry(self) -> None:
        """屏几何/可用区/拓扑变化：窗口矩形、活动区、成员位置与 DPR 一起换。

        顺序不能变（每一步都是一个已修过的实机缺陷）：

        1. **先按旧活动区取每只的比例**——换域会就地钳一次，旧比例当场消失；
        2. 再换窗口矩形与活动区（控制器与成员一起换域）；
        3. 最后按新矩形写落点——``set_pos`` 受当前域钳制，先写会被旧域截断
           （实测宽 1000→1600：比例落点 x≈1230 被旧边界钳成 744）；
        4. 原点真变时同步气泡跟随器与岛墙原点——重建跟随器会丢正在显示的气泡，
           不同步则气泡/墙停在旧全局坐标上。

        拔掉的那块屏上的宠落到家那块屏（同比例）；家也没了才落到整桌面。
        """
        host = self._main_host
        if host is None:
            return
        # 拓扑与判定不一致（缩放变化时几何信号可能先到、DPI 信号后到）：先把宿主
        # 集合补齐/拆掉，再由那次调用按新拓扑算几何。不先对齐就按**判定**选分支，
        # 单窗的整桌面 bounds 会被当成单屏比例分母——主屏正中的宠直接掉到 25%
        # 处，而且这次错误结果还会把活动区一起覆盖掉，后面的重排再也救不回原比例。
        if not self._topology_txn and self._topology_needs_reconcile():
            self._reconcile_hosts_for_dpi()
            return
        self._apply_geometry()
