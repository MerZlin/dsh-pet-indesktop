# -*- coding: utf-8 -*-
"""宿主表与生命周期：每屏窗口的创建/接线/回收、屏热插拔与拓扑重排事务。

``host.py`` 里的 ``ScreenHost`` 是「一张合成窗 + 它那份仿真控制器组」这个**对象**；
本模块是「这些对象由谁建、谁拆、按什么顺序挂到壳上」的**规则**，以 mixin 形式被
``OverlayShell`` 继承。

归本层（4.5.0 C 线之前全部写在 ``overlay_shell.py`` 里）：

- 宿主表 ``_hosts`` 与它的建壳期初始化（``_init_host_state``）、访问器
  （``_main_host`` / ``hosts()`` / ``host_for_sprite`` / ``host_for_screen`` /
  ``_host_of`` / ``_host_of_screen``）；
- 每屏窗口的创建（``_create_host``）、壳侧回调接线（``_wire_host``）、
  运行期补窗（``_adopt_new_host``）、半成品撤回（``_discard_partial_host``）、
  拔屏与形态翻转的拆窗（``_dismantle_host``）；
- 屏信号订阅（``_connect_host_screen``：**每张**宿主订阅**全部**屏）、
  缩放变化的 DPR 重喂（``_feed_screen_dpr``）与刷新率重算
  （``_refresh_tick_interval``）；
- 三个热插拔入口（``handle_screen_added`` / ``handle_screen_removed`` /
  ``handle_primary_screen_changed``）与兜底屏/换家
  （``_fallback_screen`` / ``_migrate_to_screen``）；
- 拓扑重排事务（``_reconcile_hosts_for_dpi`` 的有界循环、``_run_topology_pass``、
  ``_reconcile_hosts_locked``、事务后补存 ``_flush_deferred_geometry_save``）。

不归本层：屏与几何的算式（``geometry.py``）、精灵生灭与跨屏调度
（``OverlayShell.move_sprite_to_screen``）、窗口上呈现什么
（``OverlayShell._wire_host_overlay``）。

两层的互相调用是刻意的：建宿主时壳提供窗口回调（``_wire_host_overlay``）、投喂与
气泡接线；拆宿主时把成员交回存活宿主并重挂位置监听。这些接缝留在壳里，因为它们
决定「呈现什么」；本层只决定「有哪张窗、窗在哪」。
"""

from __future__ import annotations

import logging

from PySide6.QtCore import QRect
from PySide6.QtGui import QGuiApplication

from .host import ScreenHost
from .host import screen_name as _screen_name

#: 屏拓扑重排一次调用最多跑几轮（事务期间到达的信号会触发重做；有界防抖动）
_TOPOLOGY_MAX_PASSES = 4


def mixed_dpr_notice(ratios, *, multi_window: bool) -> str:
    """混合缩放的一句话说明（一次启动只打一次）。

    「一张合成窗只能有一个 DPR」是 #307 的真因，但处理方式有两种，日志必须说实话：
    走多窗时每块屏各一张、跨屏照常拖；只有没开「允许桌宠跨屏」时才退化成启动屏
    那一张。v4.3.3 的旧文案两种情况都喊「跨屏本次不可用」——多窗已经生效时那是
    假警报（实机：125% 副屏下进程确实开了两张窗，日志却说跨屏不可用）。
    """
    shown = sorted({round(float(ratio or 1.0), 3) for ratio in ratios})
    if multi_window:
        return ("多屏缩放不一致（DPR {}）：每块屏一张合成窗，"
                "跨屏照常直接拖过去".format(shown))
    return ("多屏缩放不一致（DPR {}）：没开「允许桌宠跨屏」，"
            "只开一张窗并退化为启动屏".format(shown))


def mixed_cross_screen_notice(ratios, *, live: bool) -> str:
    """混合 DPI 跨屏（试验开关）的一句话说明（一次启动只打一次）。

    ``live`` = 能力真的生效；否则要说清**为什么**没生效——"这台机器的缩放组合
    暂不支持跨屏"是回退时唯一能让用户理解"开关明明打开着，为什么还是过不去"的
    信息（契约 §7）。两种没生效的原因（没达成每屏一窗 / 拿不到可信的原生坐标）
    在用户视角是同一件事（换算不可信），所以那句话把两者都括进去，不猜是哪一条；
    两支都不许出现"跨屏本次不可用"那种给多窗形态的假警报。
    """
    shown = sorted({round(float(ratio or 1.0), 3) for ratio in ratios})
    if live:
        return ("多屏缩放不一致（DPR {}）：试验性跨屏已开启，"
                "桌宠可以靠窗的原生坐标换算拖到/抛到别的屏上".format(shown))
    return ("多屏缩放不一致（DPR {}）：这台机器的缩放组合暂不支持跨屏"
            "（没达成每屏一窗，或拿不到跨窗换算所需的原生窗口坐标），"
            "桌宠仍只留在启动那块屏".format(shown))


class ScreenHosts:
    """宿主表与生命周期的规则集（mixin）：见模块 docstring 的归属清单。"""


    # ---------------------------------------------------------------- 宿主层状态
    def _init_host_state(self, screen) -> None:
        """建壳期一次性初始化宿主层的全部状态。

        这些字段由本层拥有并维护：``_hosts``（哪几张窗）、``_screen_list``（屏集合
        的真相源）、``_cross_screen_allowed``（跨屏开关的进程快照）、``_multi_mode``
        （**已应用**的形态）、``_applied_screen_rects``（比例定标的旧值）、
        ``_topology_txn`` / ``_topology_recheck`` / ``_geometry_save_after_txn``
        （事务闸与事务打断的补存）、``_mixed_dpr_logged``（混合缩放只提示一次）。

        调用点只有 ``OverlayShell.__init__`` 一处，位置在 ``self._config`` 之后、
        ``_build()`` 之前——``_cross_screen_allowed`` 要读配置，``_build()`` 要用
        屏集合与跨屏快照。顺序与搬出来之前逐行一致。
        """
        # 多屏宿主表（首位 = 主宿主 = slot0 的窗口；见 screen_host.ScreenHost）。
        # ``_initial_screen`` 只是构造期入参，建出主宿主后一切屏信息都从宿主读。
        self._hosts: list = []
        self._initial_screen = (screen if screen is not None
                                else self.app.primaryScreen())
        # 屏集合（屏热插拔的真相源）：建壳时按 Qt 枚举取一次，之后由
        # screenAdded/screenRemoved 维护。家那块屏不在枚举里时（Qt 已摘除的旧
        # wrapper、或建壳期直接传入的屏对象）以它为唯一屏：活动区塌成空集比
        # "少认一块屏"更糟。
        self._screen_list = self._seed_screens(self._initial_screen)
        # 允许桌宠跨屏（主配置全局键、**重启级**）：进程内快照一次，运行期不重读
        # ——设置页改的是磁盘，勾一下就让正在跑的进程多出/收掉一块活动区不是这个
        # 开关的语义（与 stream_capture_mode 同口径）。关闭时：窗仍铺满整个虚拟
        # 桌面，但活动区只剩启动时选定的那块屏（见 ``_activity_rects`` /
        # ``_restore_screen`` / ``move_sprite_to_screen``）。
        # 跨屏模块未激活（功能页）与配置关闭同义：活动区只剩家屏。
        from .. import feature_activation as _fa

        self._cross_screen_allowed = (
            bool(self._config.get("allow_cross_screen", False))
            and _fa.is_active("cross_screen")
        )
        # 混合 DPI 跨屏（**试验**开关、默认关、重启级）：多屏缩放不一致时是否允许
        # 桌宠离开自己那块屏。默认关 = 与今天逐位相同（本机无法验证真实双屏混合
        # 缩放下是否可见可点，见 docs/MIXED-DPI-CROSS-SCREEN-CONTRACT-2026-10-26.md）。
        # 与父开关相与：父开关关着时它不可能单独生效，也不留"开了没反应"的活开关。
        self._mixed_cross_screen_experimental = (
            bool(self._config.get("allow_cross_screen_mixed_dpr", False))
            and _fa.is_active("cross_screen")
        )
        self._mixed_dpr_logged = False  # 混合缩放退化只提示一次
        #: 混合 DPI 跨屏（试验）的说明也只提示一次（只在开关打开时才有词）
        self._mixed_cross_screen_logged = False
        #: 每块屏**上一次真正应用**的矩形（宿主窗局部坐标）。缩放变化时
        #: `screen.availableGeometry()` 已经变成**新**尺寸，而精灵坐标还是旧形态；
        #: 比例定标必须用这份旧值，否则会把 0.5 量成 1.0（见 _capture_screen_ratios）。
        self._applied_screen_rects: dict[str, tuple[object, QRect]] = {}
        #: 拓扑重排事务的重入闸：`_sync_host_geometry` 与 `_reconcile_hosts_for_dpi`
        #: 互相调用，靠它保证"一次事务只跑一层"，不会在一半状态上再开一层。
        self._topology_txn = False
        #: 事务打断的拖拽：收口后补存（见 `_flush_deferred_geometry_save`）
        self._geometry_save_after_txn = None
        #: **已应用**的宿主形态（True = 每屏一窗）。由建壳与拓扑事务维护，是几何 /
        #: 坐标 / 屏归属 / 落盘的唯一口径；`_multi_window()` 只是按平台、屏幕与
        #: 跨屏开关判定目标形态。两者不一致 = 需要重排（或重排失败后的降级态）。
        self._multi_mode = False
        #: 事务进行中被挡下的重排请求（收口后补做一次）
        self._topology_recheck = False

    # ------------------------------------------------------------ 宿主表与访问器
    # ``_hosts`` 是「进程里到底有哪几张合成窗」的唯一真相；下面的属性面就是
    # 家宿主（= 启动那块屏的窗）的窗口与三控制器，与 ``.host`` 里的宿主对象
    # 一一对应。
    @property
    def _main_host(self):
        """家宿主（``_hosts[0]``）。``self.overlay`` / ``_bounds`` / 三控制器都是它的面。

        它是**启动那块屏**的窗：单窗形态下它是唯一一张、铺满整个虚拟桌面（跨屏
        就是同一张窗内的自由移动）；每屏一窗形态（混合缩放 / 任一屏非 1 倍、
        macOS 多屏）下每块被占用的屏各有一张，家仍是启动那块。要"每只/每屏"时
        用 ``hosts()`` / ``host_for_sprite`` / ``host_for_screen``。
        """
        return self._hosts[0] if self._hosts else None

    @property
    def _screen(self):
        """家那块屏（关闭跨屏时唯一活动区、屏拔出时的兜底判据）。"""
        host = self._main_host
        return host.screen if host is not None else None

    @property
    def _bounds(self) -> QRect:
        """家宿主的边界（窗口局部坐标：单窗 = 整张合成窗，每屏一窗 = 该屏可用区）。"""
        host = self._main_host
        return QRect(host.bounds) if host is not None else QRect()

    @property
    def overlay(self):
        host = self._main_host
        return host.overlay if host is not None else None

    @property
    def behavior(self):
        host = self._main_host
        return host.behavior if host is not None else None

    @property
    def collision(self):
        host = self._main_host
        return host.collision if host is not None else None

    @property
    def physics(self):
        host = self._main_host
        return host.physics if host is not None else None

    @property
    def _probe(self):
        host = self._main_host
        return host.probe if host is not None else None

    @property
    def _throw_egg(self):
        host = self._main_host
        return host.throw_egg if host is not None else None

    def hosts(self) -> list:
        """当前全部宿主（只读副本；单窗下恒为一个元素）。"""
        return list(self._hosts)

    def host_for_sprite(self, sprite):
        """持有该 sprite 的宿主（单窗下恒为唯一宿主）。

        保留这一面是因为它同时是"这只宠画在哪"的公开回答：尚未落到窗上的
        sprite（spawn 建库期/已退出的对象）同样回落到唯一宿主，不会拿到 None。
        """
        if sprite is not None:
            for host in self._hosts:
                if sprite in host.overlay.sprites:
                    return host
        return self._main_host

    def host_for_screen(self, screen):
        """该屏的宿主；不在本次枚举里的屏（已拔出/未知）返回 None。

        单窗形态下任何**已连接**屏都在同一张窗里（家宿主）；每屏一窗形态下每块
        屏各有自己的宿主，没建起来（补窗失败）就是 None——调用方按"这块屏现在
        没有窗"处置，不许回落到家宿主。"""
        if screen is None:
            return None
        if screen not in self._screens():
            return None
        if self._active_multi():
            for host in self._hosts:
                if host.screen is screen:
                    return host
            return None
        return self._main_host

    def _host_of(self, sprite):
        """持有该 sprite 的宿主；不在窗上返回 None（不回落）。"""
        for host in self._hosts:
            if sprite in host.overlay.sprites:
                return host
        return None

    def _host_of_screen(self, screen):
        for host in self._hosts:
            if host.screen is screen:
                return host
        return self._main_host

    # ------------------------------------------------------------ 宿主创建与回收
    # 一张宿主窗从建到拆的全部步骤（建窗 → 挂控制器 → 接线 → 成员交回/并回）
    # 都在本节。壳侧要挂的窗口回调由 ``OverlayShell._wire_host_overlay`` 提供，
    # 本层不决定窗口上呈现什么。
    def _create_host(self, screen):
        """建该屏的宿主（合成窗 + 一份控制器组 + 活动区），并接线到壳。

        窗口矩形取各屏**可用工作区**的并集包围矩形（见 ``_desktop_bounds``）；
        ``screen`` 只是"家那块屏"的记录（关闭跨屏时它决定唯一活动区）。
        """
        if self._mixed_dpr() and not self._mixed_dpr_logged:
            self._mixed_dpr_logged = True
            multi_window = self._multi_window()
            notice = mixed_dpr_notice(
                [s.devicePixelRatio() for s in self._screens()],
                multi_window=multi_window)
            # 多窗是正解（正常路径），只作说明；退化才是需要用户注意的情况。
            (logging.info if multi_window else logging.warning)(notice)
        desktop = self._host_window_rect(screen)
        bounds = QRect(0, 0, desktop.width(), desktop.height())
        overlay = self._host_overlay_window(screen)
        # 窗口的几何来源必须是**它自己那块屏**：注入壳的并集时，任何屏信号
        # （改分辨率/任务栏/刷新率）都会让这张窗 `_desktop_rect()` 重算出整张
        # 桌面，把"每屏一窗"悄悄扩回横跨混合 DPI 的单窗（实机探针：
        # (-1920,0,1536,816) → (-1920,0,4480,1392)，#307 的显示错误原样复活）。
        overlay._desktop_bounds = (  # noqa: SLF001 - 宿主层与窗口的协作面
            lambda screen=screen: self._host_window_rect(screen))
        overlay._screen_of_sprite = self._screen_of_sprite  # noqa: SLF001
        overlay.setGeometry(desktop)
        host = ScreenHost(screen, overlay, bounds)
        self._hosts.append(host)
        # 活动区要在宿主进表之后算：家那块屏（关闭跨屏时唯一活动区）从宿主读
        host.set_activity(self._host_activity(host))
        self._remember_applied_screen_rect(screen, host)
        self._wire_host(host)
        return host

    def _host_overlay_window(self, screen):
        """为该宿主建那张合成窗。

        具体窗口类（``overlay_shell.ShellOverlayWindow``：右键菜单/拖放/单击与
        拖拽判别都在窗口上，属于呈现面）归壳层，本层只认 ``OverlayWindow`` 的
        窗口面，故从这里向壳取。**延迟导入是刻意的**：``overlay_shell`` 在模块级
        import 本层，反向依赖只能在调用期取（本方法只在建壳/补窗时跑，不在
        模块导入期）。
        """
        from ..overlay_shell import ShellOverlayWindow

        return ShellOverlayWindow(screen, driver=self.driver)

    def _wire_host(self, host) -> None:
        """宿主接线：控制器回调、屏信号、overlay 上的壳层钩子、投喂。

        这里是"哪些壳层面挂在窗口上"的唯一清单——漏挂哪个，那一路就静默丢失。

        三条碰撞监听是**壳自己的绑定方法**（与单世界时代同一对象、同一签名），
        属唯一世界的一份。
        """
        host.behavior.on_flight_changed = self._on_sprite_flight_changed
        # 唱歌续播判据（``window.py::PetWindow._on_anim_ended``）：行为层不查音频，只问这一面。缺它
        # 则唱歌 clip 播完走掷骰链——约 60% 概率被切到随机动作，唱歌循环碎裂。
        host.behavior.sing_continue_provider = lambda: self._music_sing_active
        # 动作专属音效（issue #344）：动画起播出口。未接线 = 无声（默认关闭）。
        host.behavior.on_clip_started = self._action_sound_started
        host.collision.add_collision_listener(self._on_collision_squash)
        host.collision.add_collision_listener(self._on_collision_probe)
        host.collision.add_collision_listener(self._on_collision_sound)
        # 边缘探头（edge_probe 移植）：tick 尾段（姿态最终写入口）；config 键
        # edge_probe_enabled（默认 False）世界内每次进入判定前热读，设置页即切即生效
        from ..sprite_edge_probe import create_edge_probe_world
        host.probe = create_edge_probe_world(self._config, self._probe_bounds(host))
        host.collision.on_probe_separation = host.probe.on_collision_separation
        # throw_egg 彩蛋：探头被撞飞头部跟随速度（extras 尾段，读物理结算后的
        # 速度——落地兜底依赖 physics 已切回 normal，顺序天然满足）
        from ..sprite_throw_egg import create_throw_egg_world
        host.throw_egg = create_throw_egg_world(
            QRect(host.bounds), probe=host.probe)
        host.extras = [host.probe, host.throw_egg]
        self._wire_host_overlay(host, host.overlay)
        self._connect_host_screen(host)
        self._bind_feeding(host)

    def _wire_sprite_removed_hooks(self, overlay, host=None) -> None:
        """挂 sprite-removed 三条注销监听（``_build`` 与宿主换屏共用）。

        ``overlay.remove_sprite`` 按这三条注销外部簿记：行为状态表
        （``behavior.forget``）、边缘探头 armed/预进入状态（``probe.forget``）、
        抛掷彩蛋角度（``throw_egg.forget``）。迁移重建 overlay 时漏挂，则
        屏热插拔/主屏切换之后再退出任意一只宠都不再注销——每退一只泄漏一份
        强引用（含 pixmap/命中图）与探头状态。
        """
        host = self._main_host if host is None else host
        overlay.add_sprite_removed_listener(host.behavior.forget)
        overlay.add_sprite_removed_listener(host.probe.forget)
        overlay.add_sprite_removed_listener(host.throw_egg.forget)

    def _adopt_new_host(self, screen, *, visible: bool) -> None:
        """运行期补一张宿主窗：建窗 + 下发窗口级配置 + **继承**当前显隐。

        两条入口共用（缩放翻转补窗、热插屏补窗）。漏了 caps 那张窗停在出厂默认
        （关了置顶它照样盖在最上面、锁定位在副屏不生效）；漏了显隐继承会在全屏
        避让隐藏中把宠放出来——而 `_on_fullscreen_changed` 见 `_auto_hidden` 已置位
        就不会再 hide，那一屏的宠会一直露在游戏上面。
        """
        try:
            host = self._create_host(screen)
            self._apply_host_window_caps(host)
            if visible:
                host.overlay.show()
                host.overlay.start()
        except Exception:
            # **半成品宿主必须撤干净**：`_create_host` 先把宿主登记进 `_hosts`，
            # 之后的接线/能力下发/显示任一失败都会留下"登记了但没初始化好"的窗。
            # 完整性判据只认"该屏有没有宿主"，不清掉就会被当成补齐成功——不再重试，
            # 而且回位时会把宠搬进一张没 show 过的窗。
            partial = host if "host" in locals() else next(
                (candidate for candidate in self._hosts if candidate.screen is screen), None)
            if partial is not None and partial in self._hosts:
                self._discard_partial_host(partial)
            raise

    def _discard_partial_host(self, host) -> None:
        """撤掉一张建到一半的宿主：摘表、断信号、**把成员交回主宿主**、关窗。

        顺序讲究：先把成员与岛桥交回存活宿主，再关窗——否则精灵会留在一张已关闭的
        窗里（``_host_of`` 之后就找不到它），气泡跟随器也还挂着旧 overlay。
        关窗失败要留日志继续收尾，不能因为 ``hide()`` 抛了就跳过 ``close()``。
        """
        if host is None:
            return
        survivor = next((other for other in self._hosts if other is not host), None)
        if survivor is not None:
            for sprite in list(host.overlay.sprites):
                try:
                    rx, ry = self._body_ratio(sprite, host.bounds)
                    host.overlay.remove_sprite(sprite, release_clip=False)
                    survivor.overlay.add_sprite(sprite)
                    survivor.apply_activity(sprite)
                    sprite.home_screen = survivor.screen
                    self._place_body_ratio(sprite, rx, ry, survivor.bounds)
                    self._bind_position_listener(sprite)
                    self._rebind_bubble_follower(sprite, survivor)
                except Exception:
                    logging.exception("overlay: 撤宿主时交回成员失败")
        try:
            self._disconnect_host_screen(host)
        except Exception:
            logging.debug("overlay: 摘半成品宿主的屏信号失败", exc_info=True)
        if self.driver is not None:
            try:
                self.driver.detach(host.overlay)
            except Exception:
                logging.debug("overlay: 从驱动器摘半成品宿主失败", exc_info=True)
        try:
            host.overlay.hide()
        except Exception:
            logging.debug("overlay: 隐藏半成品宿主窗失败", exc_info=True)
        try:
            host.overlay.close()
        except Exception:
            logging.debug("overlay: 关闭半成品宿主窗失败", exc_info=True)
        if host in self._hosts:
            self._hosts.remove(host)
        self._applied_screen_rects.pop(_screen_name(host.screen), None)
        # 岛墙若绑在这张窗上，撤掉后必须改绑，否则桥引用的是已关闭宿主的世界。
        if getattr(self, "_island_host", None) is host:
            self._island_host = None
            self._rebind_island_host()
        # 会话通知是"按 HWND 注册、新的会顶掉旧的"（见 session_watcher 的注册口径）：
        # 这张窗在能力下发时可能已经把注册抢过去，撤掉后必须把存活宿主**显式登记
        # 回来**。不能只调 `_apply_host_window_caps`——置顶标志没变化时它会早退，
        # 早退路径不碰通知注册（用户设了 on_top=False 时就是这条）。
        if survivor is not None:
            try:
                self._apply_host_window_caps(survivor)
            except Exception:
                logging.debug("overlay: 撤宿主后恢复存活宿主的窗口能力失败", exc_info=True)
            try:
                self._register_session_notifications(survivor)
            except Exception:
                logging.debug("overlay: 撤宿主后重新登记会话通知失败", exc_info=True)

    def _dismantle_host(self, dead, target_screen=None) -> None:
        """拆掉一张宿主窗：成员按比例并到存活宿主，再关窗、摘表、断信号。

        拔屏/模式翻转都走这里。少了它，被拔那块屏上的宠会留在**已失效的宿主**里
        ——窗口还在但屏没了，宠要么看不见，要么停在 Qt 自动搬去的错位置。
        """
        if dead is None or dead not in self._hosts or len(self._hosts) <= 1:
            return
        target = None
        if target_screen is not None:
            target = next((h for h in self._hosts if h.screen is target_screen
                           and h is not dead), None)
        if target is None:
            target = next((h for h in self._hosts if h is not dead), None)
        if target is None:
            return
        for sprite in list(dead.overlay.sprites):
            rx, ry = self._body_ratio(sprite, dead.bounds)
            dead.overlay.remove_sprite(sprite, release_clip=False)
            target.overlay.add_sprite(sprite)
            target.apply_activity(sprite)
            sprite.home_screen = target.screen
            self._place_body_ratio(sprite, rx, ry, target.bounds)
            # 换窗摘掉了位置监听（移除即 pop）：跟随面全部改挂到并进去的宿主。
            self._bind_position_listener(sprite)
            self._rebind_bubble_follower(sprite, target)
        self._disconnect_host_screen(dead)
        dead.overlay.hide()
        dead.overlay.close()
        if self.driver is not None:
            self.driver.detach(dead.overlay)
        self._hosts.remove(dead)

    # ------------------------------------------------------------ 屏事件 / 热插拔
    # 屏信号的订阅范围（**每张**宿主订阅**全部**屏）与拔插处置。入口是三个
    # ``handle_*``：``OverlayShell.__init__`` 把它们接到 QGuiApplication 的信号上。
    def _wire_screen_signals(self) -> None:
        self.app.screenAdded.connect(self.handle_screen_added)
        self.app.screenRemoved.connect(self.handle_screen_removed)
        self.app.primaryScreenChanged.connect(self.handle_primary_screen_changed)

    @staticmethod
    def _connect_screen_signal(screen, name: str, slot) -> None:
        """按名连接屏信号；假屏缺该信号/已销毁时静默跳过。"""
        signal = getattr(screen, name, None)
        if signal is None:
            return
        try:
            signal.connect(slot)
        except (TypeError, RuntimeError):
            pass

    @staticmethod
    def _disconnect_screen_signal(screen, name: str, slot) -> None:
        signal = getattr(screen, name, None)
        if signal is None:
            return
        try:
            signal.disconnect(slot)
        except (TypeError, RuntimeError):
            pass

    def _connect_host_screen(self, host) -> None:
        """把**全部**屏的几何/DPI/刷新率变化接到每一张合成窗上。

        注意两件事，别按单窗形态脑补：
        1. **订阅范围**：每个宿主都订阅**所有**屏，不只是自己承载的那一块——缩放/
           几何变化会让判定翻转（单窗 ↔ 每屏一窗），任何一块屏的变化都可能需要整组
           重排，回调驱动的是全局同步，不是"只动自己"；
        2. **承载范围**：单窗形态下这张窗确实铺满整张虚拟桌面（一片窗含多块屏），
           每屏一窗形态下每张窗只取**自己那块屏的工作区**（见 `_host_window_rect`）
           ——本方法对两种形态都成立。下面几行说的是单窗形态的几何口径，多窗下
           窗口不铺整个虚拟桌面。

        窗覆盖整个虚拟桌面，所以任何一块屏的几何、任务栏、缩放变化都要重算窗口
        矩形与活动区——只挂家那块屏的话，别的屏在窗里留下的那块矩形会停在旧值。

        刷新率同理：tick 间隔取**全部**屏的最高档（``TickDriver._refresh_rate``），
        失效通知就必须覆盖同一范围。整片窗只归属一块屏（Qt 按窗口左上角判），
        只挂那块屏的 ``refreshRateChanged`` 会让副屏升/降刷静默失效——升刷时
        宠物卡在旧频率，降刷时继续按高频空转唤醒。
        """
        if host is None:
            return
        self._disconnect_host_screen(host)
        geometry = host._geometry_slot = (
            lambda *args: self._sync_host_geometry())
        dpr = host._dpr_slot = lambda *args: self._feed_screen_dpr()
        refresh = host._refresh_slot = (
            lambda *args: self._refresh_tick_interval())
        screens = host._signal_screens = list(self._screens())
        for screen in screens:
            for name in ("geometryChanged", "availableGeometryChanged"):
                self._connect_screen_signal(screen, name, geometry)
            for name in ("logicalDotsPerInchChanged",
                         "physicalDotsPerInchChanged"):
                self._connect_screen_signal(screen, name, dpr)
            self._connect_screen_signal(screen, "refreshRateChanged", refresh)

    def _disconnect_host_screen(self, host) -> None:
        geometry = getattr(host, "_geometry_slot", None)
        dpr = getattr(host, "_dpr_slot", None)
        refresh = getattr(host, "_refresh_slot", None)
        screens = getattr(host, "_signal_screens", ())
        host._geometry_slot = None
        host._dpr_slot = None
        host._refresh_slot = None
        host._signal_screens = ()
        for screen in screens:
            for name in ("geometryChanged", "availableGeometryChanged"):
                self._disconnect_screen_signal(screen, name, geometry)
            for name in ("logicalDotsPerInchChanged",
                         "physicalDotsPerInchChanged"):
                self._disconnect_screen_signal(screen, name, dpr)
            self._disconnect_screen_signal(screen, "refreshRateChanged", refresh)

    def _feed_screen_dpr(self) -> None:
        """某块屏的显示缩放变了：逐只按自己那块屏重喂 DPR + 配图缓存换尺寸。

        逐**宿主**喂：多窗（混合缩放）下每张窗的 DPR 各自不同，只喂主宿主时副屏
        那张窗里的精灵不会立刻换 DPI（几何变化的路径已经逐 host 喂过了，这里补齐
        缩放信号这条）。
        """
        if not self._hosts:
            return
        for each in list(self._hosts):
            each.overlay._feed_dpr()  # noqa: SLF001 - 宿主层与窗口的协作面
        self._refresh_self_talk_image_cache_for_dpr()
        self._reconcile_hosts_for_dpi()

    def _refresh_tick_interval(self) -> None:
        """某块屏的刷新率变了（或屏集合变了）：重读刷新率重算 tick 间隔。

        QTimer 只是改间隔，不新增定时器、不轮询：通知到即重算，与驱动器
        ``refresh_tick_interval`` 的 M-1 语义（只改满速档，不打回降档）一致。
        """
        driver = self.driver
        if driver is not None:
            driver.refresh_tick_interval()

    # ------------------------------------------------------------ 混合 DPI 跨屏（试验）
    # 契约：docs/MIXED-DPI-CROSS-SCREEN-CONTRACT-2026-10-26.md（issue #360/#361）。
    # 判据与算式在 `geometry.py`（`_mixed_cross_screen_live` / `_cross_screen_activity`），
    # 本层只负责"什么时候补一次"与"对用户说一句话"。
    def _settle_mixed_cross_screen(self) -> None:
        """建壳收口（**全部**宿主窗就位之后）：重挂可站立域 + 探头域 + 一次性说明。

        必须在所有宿主建完之后补一次，两处都是同一个原因——``_create_host`` 里算
        它们时后面的窗还不存在：

        - 混合 DPI 跨屏的可站立域要含**别的屏**换算到本窗的矩形（第一张宿主建出来
          的时候那些窗还没有，``set_activity`` 只能拿到自己那块）；
        - 探头域（``_probe_bounds``）是同一套换算基准下的整张桌面并集：家窗建出来
          时它只含自己那块屏，缝会被当成屏幕边缘（宠在缝上探头/被拉直）。真实机器
          上这第一拍就有人在看，不能等下一次几何事务（宠停在原位时根本没有下一次）。

        运行期的补窗/拆窗走 ``_sync_host_geometry``，那边本来就逐宿主重算，不需要
        再调这里。混合 DPI 关着时（默认）活动区与日志一个字节都不动，但探头域照样
        要补——"哪块是屏幕边缘"与跨屏开关无关，缝在开关关着时同样是缝。
        """
        if self._mixed_dpr():
            if self._mixed_cross_screen_live():
                for host in list(self._hosts):
                    host.set_activity(self._host_activity(host))
            self._notice_mixed_cross_screen()
        self._refresh_probe_bounds()

    def _refresh_probe_bounds(self) -> None:
        """按当前宿主集合给每张窗重挂探头域（建壳收口一次；单窗形态是空操作）。"""
        for host in list(self._hosts):
            probe = getattr(host, "probe", None)
            if probe is not None:
                probe.set_bounds(self._probe_bounds(host))

    def _notice_mixed_cross_screen(self) -> None:
        """混合 DPI 跨屏（试验）的一次性说明：生效说生效，回退说清原因。

        **开关关着时一个字都不打**：默认关必须与今天逐位一致，连日志都不许多一行
        （今天那条 ``mixed_dpr_notice`` 照旧，它讲的是多窗/单窗的形态）。
        """
        if self._mixed_cross_screen_logged:
            return
        if not bool(getattr(self, "_mixed_cross_screen_experimental", False)):
            return
        if not self._cross_screen_allowed:
            # 父开关关着：这不是"这台机器不支持"，而是"你没开跨屏"。既有那条
            # `mixed_dpr_notice` 已经把话说完了，这里不再补一句会误导的。
            return
        if not self._mixed_dpr():
            return
        self._mixed_cross_screen_logged = True
        live = self._mixed_cross_screen_live()
        notice = mixed_cross_screen_notice(
            [screen.devicePixelRatio() for screen in self._screens()], live=live)
        (logging.info if live else logging.warning)(notice)

    # ------------------------------------------------------------ 拓扑事务
    # 「单窗 ↔ 每屏一窗」翻转时把宿主集合与几何对齐成一个事务：先记屏归属 +
    # 屏内比例，改完再回位。有界循环，不是递归（见 ``_reconcile_hosts_for_dpi``）。
    def _topology_needs_reconcile(self) -> bool:
        """宿主集合是否与当前拓扑判定不一致（**看集合，不只数数量**）。

        只判 ``len(hosts) > 1`` 会漏掉"补齐到一半"的状态：三屏补窗时第二张宿主
        创建失败，hosts 是 2、判定要 3，数量判据却认为"已经是多窗"而永久不再补。
        """
        want_multi = self._multi_window()
        if want_multi != self._active_multi():
            return True
        if not want_multi:
            return False
        return any(screen is not None
                   and not any(host.screen is screen for host in self._hosts)
                   for screen in self._screens())

    def _reconcile_hosts_for_dpi(self) -> None:
        """缩放变化会翻转「单窗 ↔ 每屏一窗」：把宿主集合与新拓扑对齐。

        ``_multi_window()`` 按平台、当前屏幕与跨屏开关判定目标形态。
        运行中改显示缩放（控制面板把副屏从 100% 拖到 125%）会让判定翻转，只喂
        DPR 会留下错位：单窗却按多窗算几何（副屏没有窗，那边的宠被按主宿主重新
        落位）、多窗却按单窗算（旧副屏宿主仍挂着成员，主窗又按整桌面铺开）。

        两个方向共用一套"先记归属屏 + 屏内比例，改完再回位"的事务：只回位被搬动
        的那几只是不够的——留在主宿主的宠会被 `_sync_host_geometry` 用**旧**主宿主
        的整桌面 bounds 量比例，再落进新主屏的单屏 bounds，位置直接跑偏。

        **有界循环，不是递归**：事务期间到达的信号会置 ``_topology_recheck``，
        这里循环重做；每轮都重新用**集合判据**判断，并且"这一轮有没有真推进"
        作为退出条件——递归会在每层重新拿到预算，遇到持续翻转能一路递归下去。
        循环结束仍有缺口时留一次 pending 并留日志（不静默吞掉）。
        """
        if self._main_host is None:
            return
        if self._topology_txn:
            # 同一事务已经在上层跑：不在一半状态（宿主建了/拆了但几何还没同步）
            # 上再开一层，否则 capture 会量到中间态的矩形。记一笔，上层收口时补做。
            self._topology_recheck = True
            return
        try:
            for _attempt in range(_TOPOLOGY_MAX_PASSES):
                if not self._topology_needs_reconcile() and not self._topology_recheck:
                    return
                self._topology_recheck = False
                if not self._run_topology_pass():
                    break  # 没推进就别空转
        finally:
            # 无论是"对齐完就 return"还是"跑满预算"，都要把事务里被拒写的那次拖拽
            # 位置补存掉（`finally` 保证早退路径不漏）。
            self._flush_deferred_geometry_save()
        if self._topology_needs_reconcile():
            # 收敛不了（例如某块屏的宿主建不起来）：留 pending 等下一次信号重试，
            # 并且**留一条日志**——静默失败会让"副屏没有窗"变成查不出原因的现象。
            self._topology_recheck = True
            logging.warning("overlay: 屏拓扑未能对齐（宿主 %d 张 / 需要 %s），下次屏信号再试",
                            len(self._hosts),
                            "每屏一张" if self._multi_window() else "一张")

    def _run_topology_pass(self) -> bool:
        """跑一轮拓扑事务；返回**这一轮有没有真的推进**（宿主集合变了）。"""
        want_multi = self._multi_window()
        before = [(host, host.screen) for host in self._hosts]
        # 先按**目标**形态置标志：建窗期 `_host_window_rect` 就要按目标算几何。
        # 这一轮若没做到（补窗失败），finally 里回落到实际张数——降级态必须让
        # 窗口、活动区、归属、落盘四者口径一致。
        self._multi_mode = bool(want_multi)
        self._topology_txn = True
        try:
            self._reconcile_hosts_locked(want_multi)
        finally:
            self._topology_txn = False
            applied = len(self._hosts) > 1
            changed = applied != self._multi_mode
            self._multi_mode = applied
            if changed:
                # 这一轮没达成目标（例如补窗失败）：按**实际**形态把几何重算一遍，
                # 否则会留下"窗口按多窗、活动区按单窗"的混合口径。直接调
                # `_apply_geometry` 而不是 `_sync_host_geometry`——后者会再次进入
                # 拓扑对齐，和本循环互相递归。
                self._apply_geometry()
        after = [(host, host.screen) for host in self._hosts]
        return before != after

    def _reconcile_hosts_locked(self, want_multi: bool) -> None:
        """拓扑重排事务本体（调用方已置 ``_topology_txn`` 闸）。"""
        # 先记下"正被拖的那只"：下面的几何事务会调 `_end_drag`，它会把
        # `_drag_relaxed_sprite` 清掉，之后再记就永远是 None。
        dragged = self._drag_relaxed_sprite
        plan = self._capture_screen_ratios()
        if want_multi:
            was_visible = any(host.overlay.isVisible() for host in self._hosts)
            missing = [screen for screen in self._screens()
                       if screen is not None
                       and not any(host.screen is screen for host in self._hosts)]
            for screen in missing:
                # 单块屏建窗失败不许把整次重排（以及调用它的屏信号）打崩：记下来、
                # 跳过，剩下的交给调用方的有界循环与"未能对齐"日志。
                try:
                    self._adopt_new_host(screen, visible=was_visible)
                except Exception:
                    logging.exception("overlay: 为 %s 建宿主窗失败",
                                      _screen_name(screen))
        else:
            home = self._main_host
            for host in list(self._hosts):
                if host is home:
                    continue
                self._dismantle_host(host, home.screen)
        self._sync_host_geometry()
        self._restore_screen_ratios(plan)
        # 宿主集合变了 ⇒ 岛墙绑的那张窗可能已经不在了（岛自己没有几何事件就不会
        # 自己重绑）。所有重排事务收口都补一次。
        self._rebind_island_host()
        # 事务里的 `_end_drag` 走过一次拖拽收尾，但那时拒写（防错误比例）。记下这只，
        # 事务收口后补存——"这次不写"是为了不写错，不是永远不写。
        if dragged is not None and self._geometry_save_after_txn is None:
            # 已有待补存记录时不覆盖：多轮事务里第一轮就记下了，而 `_drag_relaxed_sprite`
            # 在几何事务里已被清掉——这一轮的 `dragged` 是 None，覆盖会把它丢掉。
            self._geometry_save_after_txn = dragged

    def _flush_deferred_geometry_save(self) -> None:
        """拓扑事务收口后，把被拒写的拖拽位置补存一次（拓扑已对齐时才有意义）。

        **记录只在"真的存上"或"对象已经不存在"时才消费**：未对齐就原样留着等下一次
        信号——先清记录再判条件，会把"这次没对齐"变成"这次没存过"，补窗成功后也没人
        再补。
        """
        sprite = getattr(self, "_geometry_save_after_txn", None)
        if sprite is None or self._topology_txn:
            return
        if sprite not in self._all_sprites():
            self._geometry_save_after_txn = None   # 这只已经被关掉：记录作废
            return
        if self._topology_needs_reconcile():
            return                                 # 仍未对齐：留着，不消费
        try:
            saved = self._save_child_geometry(sprite)
        except Exception:
            logging.debug("overlay: 拓扑事务后补存拖拽位置失败", exc_info=True)
            return
        if saved:
            self._geometry_save_after_txn = None
        else:
            logging.debug("overlay: 拖拽位置补存未落盘（会被下次事务或关闭时再试）")

    def handle_geometry_changed(self, *args) -> None:
        """屏几何变化入口（真信号与测试直调共用）：几何同步 + DPR 重喂。"""
        self._sync_host_geometry()

    def handle_screen_added(self, screen) -> None:
        """屏插入：窗口矩形与活动区重算，并补做归属屏晚到的恢复。

        "不迁宠"只对**用户已经摆好**的宠成立（位置记忆归各宠的 ``screen_name``）；
        启动时归属屏不在线、被记了待恢复记号的那几只，正是要在这里搬回档案位置。
        """
        logging.info("overlay: screen added (%s)", _screen_name(screen))
        if not any(candidate is screen for candidate in self._screen_list):
            self._screen_list.append(screen)
        if (self._multi_window() and screen is not None
                and not any(h.screen is screen for h in self._hosts)):
            # 多窗：新插进来的屏也要有自己的窗，否则拖不过去。caps 与显隐两条
            # 继承口径与缩放翻转补窗完全一致（见 `_adopt_new_host`）。
            was_visible = any(host.overlay.isVisible() for host in self._hosts)
            self._adopt_new_host(screen, visible=was_visible)
        for each in list(self._hosts):
            self._connect_host_screen(each)
        self._sync_host_geometry()
        self._refresh_tick_interval()  # 屏集合变了，刷新率取数范围跟着变
        self._settle_awaiting_screens()

    def handle_screen_removed(self, screen) -> None:
        """屏拔出：收尾在途拖拽 → 家那块屏没了就换家 → 重算窗口与活动区。

        拔掉的那块屏上的宠由几何同步按比例搬进仍在用的屏；连兜底屏都没有时
        活动区不变（它们本来就该跟着那块屏一起消失）。
        """
        logging.info("overlay: screen removed (%s)", _screen_name(screen))
        host = self._main_host
        if host is None:
            return
        self._end_drag()  # 拖拽中拔屏处置（v1.1 §10）
        self._screen_list = [s for s in self._screen_list if s is not screen]
        dead = next((h for h in self._hosts if h.screen is screen), None)
        if dead is not None:
            self._dismantle_host(dead, self._fallback_screen(screen))
        if host.screen is screen or host.screen not in self._screen_list:
            self._migrate_to_screen(self._fallback_screen(screen))
        for each in list(self._hosts):
            self._connect_host_screen(each)
        self._sync_host_geometry()
        self._refresh_tick_interval()  # 拔掉的那块屏不再参与刷新率取数
        # 岛的墙可能挂在刚被拆掉的那块屏的宿主世界里：拔屏后主动重绑一次，不等岛
        # 自己下一次几何事件（否则拔屏到岛下一次移动之间，宠撞不到岛）。
        self._rebind_island_host()

    def handle_primary_screen_changed(self, screen) -> None:
        """主屏变更：**不迁宠**（用户把哪块屏设成主屏是系统级操作，与桌宠落位无关；
        宠的位置由各自的 ``screen_name`` 记忆与拖拽决定）。只记日志。"""
        logging.info("overlay: primary screen changed -> %s", _screen_name(screen))

    def _fallback_screen(self, removed):
        """屏被拔除后的兜底屏：当前主屏；它也被拔了就取任一存活屏。"""
        screens = [s for s in self._screens() if s is not removed]
        primary = QGuiApplication.primaryScreen()
        if primary is not None and primary in screens:
            return primary
        return screens[0] if screens else None

    def _migrate_to_screen(self, new_screen) -> None:
        """把"家"挪到另一块屏（主宠的记忆指向别的屏、或家那块屏被拔掉）。

        单窗铺满整个虚拟桌面，换家**不重建窗口**：HWND、正在显示的气泡、岛墙与
        在途会话都留在原地，只换家的记录（关闭跨屏时它决定唯一活动区）再同步一次
        几何。
        """
        host = self._main_host
        if host is None or new_screen is None or new_screen is host.screen:
            return
        host.screen = new_screen
        self._sync_host_geometry()
