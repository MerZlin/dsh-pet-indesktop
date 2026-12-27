from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QMenu, QSystemTrayIcon, QWidget

from . import autostart as autostart_mod, catalog
from . import feature_activation as feature_activation_mod
from . import platform_facts
from .context_menus.icons import vector_menu_icon
from .context_menus.shared import add_tray_action, open_deepseek_web
from .harness_launcher import launch_harness_gui

if TYPE_CHECKING:
    from .window import PetWindow


class TrayAssembly:
    def assemble_tray(self) -> None:
        # 托盘本体（属性访问器在下方：overlay 拓扑回退到壳持有的托盘）
        self._tray: QSystemTrayIcon | None = None
        # 托盘上下文菜单所有权（F5）：_build_tray 每次构建的 QMenu 必须由进程侧
        # 强引用保活——PySide6 下仅靠 tray.setContextMenu 持有 C++ 指针时，Python
        # wrapper 一旦被回收，之后的 act.menu()/contextMenu() 会命中 shiboken 缓存里
        # 已失效的 wrapper（RuntimeError: Internal C++ object already deleted）。
        # 除菜单本体外还必须保活其 QAction wrapper：子菜单的 menuAction 挂在父菜单的
        # actions 列表里，这些 QAction wrapper 被回收会让仍存活且被强引用的 QMenu
        # wrapper 连带失效（_install_tray_menu 会一并快照保活）。
        # 新菜单接管后旧菜单经 _install_tray_menu 显式 deleteLater 释放，不累积泄漏。
        self._tray_menu: QMenu | None = None
        self._tray_submenus: list[QMenu] = []
        self._tray_actions: list = []
        self.dock_menu: QMenu | None = None

    @property
    def tray(self):
        """托盘对象：legacy = 本进程建的 QSystemTrayIcon；overlay = 壳的托盘。

        overlay 拓扑进程级托盘由 OverlayShell 持有（``self._tray`` 为 None），
        不看向壳则「隐藏桌宠 → 点托盘恢复」提示与 Dock 隐藏指路都读不到托盘。
        """
        tray = getattr(self, '_tray', None)
        if tray is not None:
            return tray
        return getattr(getattr(self, '_overlay_shell', None), 'tray', None)

    @tray.setter
    def tray(self, value) -> None:
        self._tray = value

    def _build_empty_pet_tray(self) -> None:
        """零宠物的可见兜底：托盘（无托盘时另开恢复窗）。

        **必须留一条 WARN**：legacy 拓扑下走这条路径意味着"进程活着、但桌面上没有
        任何顶层窗口"，而调用方不区分它与正常启动——没有日志时用户侧只能报出
        「启动后什么都没有」，连是不是启动失败都无从自查（issue #286）。
        """
        logging.warning(
            "legacy: slot0 未活跃，没有捕获窗（活跃集合=%s，配置目录=%s）："
            "托盘/恢复窗的「生成 / 恢复 slot0」可重建",
            sorted(getattr(self, "_active_pet_slots", None) or ()),
            getattr(self.instance.config, "dir", None))
        tray = self.tray
        if tray is None:
            tray = QSystemTrayIcon(self._tray_placeholder_icon())
            self.tray = tray
        menu = QMenu()
        menu.addAction("slot0 未活跃：没有捕获窗").setEnabled(False)
        menu.addAction("生成 / 恢复 slot0", self.spawn_pet)
        menu.addAction("slot0 设置", self.instance.open_modern_settings)
        menu.addAction("退出应用", self.request_app_quit)
        self._install_tray_menu(menu, [menu])
        tray.setContextMenu(menu)
        # 托盘提示同样说实话：默认的通用 tooltip 会让"桌面上什么都没有"看起来像
        # 悬停没反应，而不是"这只宠物当前没有捕获窗"。
        tray.setToolTip("dsh-pet：没有可显示的桌宠（slot0 未活跃）")
        tray.show()
        if not QSystemTrayIcon.isSystemTrayAvailable():
            from PySide6.QtWidgets import QWidget, QVBoxLayout, QPushButton

            recovery = getattr(self, "_pet_recovery_window", None)
            if recovery is None:
                recovery = QWidget()
                recovery.setWindowTitle("桌宠恢复")
                layout = QVBoxLayout(recovery)
                for label, callback in (("生成 / 恢复 slot0", self.spawn_pet),
                                        ("slot0 设置", self.instance.open_modern_settings),
                                        ("退出应用", self.request_app_quit)):
                    button = QPushButton(label)
                    button.clicked.connect(callback)
                    layout.addWidget(button)
                self._pet_recovery_window = recovery
            recovery.show()

    def _refresh_tray_menu(self) -> None:
        """重建单托盘的菜单，逐窗列出「显示/隐藏」「退出这只」（批5.2 spike 聚合）。

        多窗时不新建托盘，只复用主窗托盘并刷新菜单；聚合美化留到 5.2a。
        """
        if self.tray is None:
            return
        primary = self._instances[0] if self._instances else None
        win = primary.win if primary is not None else None
        if win is None:
            return
        self._build_tray(win, tray=self.tray)

    def _toggle_primary_pet_visible(self) -> None:
        """双击托盘图标：切换主窗（instances[0]）可见性（按当前主窗）。"""
        primary = self._instances[0] if self._instances else None
        win = primary.win if primary is not None else None
        if win is None:
            return
        if win.isVisible():
            win.hide()
        else:
            win.show()
        if getattr(self, "island", None) is not None:
            self.island.set_pet_visible(self._aggregate_pet_visible())

    def _install_macos_dock_menu(self) -> QMenu | None:
        """Install the native Dock context menu as an independent recovery path."""
        if not platform_facts.is_macos():
            self.dock_menu = None
            return None
        menu = QMenu()

        def show_pet() -> None:
            if self.instance is None:
                return
            win = self.instance.win
            if win is None:
                return
            win.show()
            win.raise_()
            if getattr(self, "island", None) is not None:
                self.island.set_pet_visible(True)

        # N-2：Dock 菜单只装一次，动作必须动态解析当前主窗实例——
        # 主窗经「退出这只」退掉并提升新主窗后，绑旧实例会把死窗复活。
        menu.addAction("显示桌宠", show_pet)
        menu.addAction("桌宠设置", lambda: self.instance is not None and self.instance.open_modern_settings())
        if self.enable_chat:
            menu.addAction("AI 对话", lambda: self.instance is not None and self.instance.open_chat())
        menu.addSeparator()
        quit_callback = getattr(self.app, "quit", None)
        if callable(quit_callback):
            menu.addAction("退出", quit_callback)
        install_dock_menu = getattr(menu, "setAsDockMenu", None)
        dock_menu_installed = callable(install_dock_menu)
        if dock_menu_installed:
            install_dock_menu()
        menu.setProperty("dockMenuInstalled", dock_menu_installed)
        self.dock_menu = menu
        return menu

    def _tray_placeholder_icon(self) -> QIcon:
        """首帧还没解码时的托盘占位图标：复用既有矢量图标语言，不用新素材。

        刻意不把桌宠窗口传进去取主题色——_build_tray 的调用方可能是非 QWidget
        的替身窗口（测试），而托盘观感本来就该跟窗口 QSS 无关。
        """
        return vector_menu_icon(QWidget(), "pet", 64)

    def _build_tray(self, win: PetWindow, tray: QSystemTrayIcon | None = None) -> QSystemTrayIcon:
        # 批5.2：可复用已有托盘（_refresh_tray_menu 传 self.tray），避免多窗各自
        # 建托盘图标；新建时绑定双击切换，复用时不重复连接（activated 只接一次）。
        if tray is None:
            icon = QIcon(win.icon_pixmap())
            pending = icon.isNull()
            if pending:
                # 首帧还没解码时 icon_pixmap() 是空图：直接拿去建托盘会得到一个
                # 没有图标的条目（用户反馈「托盘图标消失了」，且此后永不刷新）。
                # 先用占位图标顶上，首帧就绪后再换角色头像。
                icon = self._tray_placeholder_icon()
            tray = QSystemTrayIcon(icon)
            tray.activated.connect(
                lambda reason: self._toggle_primary_pet_visible()
                if reason == QSystemTrayIcon.ActivationReason.DoubleClick
                else None
            )
            if pending:
                ready = getattr(win, "frame_ready", None)
                if ready is not None:
                    ready.connect(lambda: tray.setIcon(QIcon(win.icon_pixmap())))

        def toggle_visible() -> None:
            if win.isVisible():
                win.hide()
            else:
                win.show()
            if getattr(self, "island", None) is not None:
                self.island.set_pet_visible(win.isVisible())

        menu = QMenu()
        # F5：本 build 创建的全部 QMenu（含子菜单）先收集起来，安装时由
        # _install_tray_menu 显式接管所有权（进程侧强引用保活 + 旧菜单
        # 在新菜单接管后才释放），防止 wrapper 被回收导致菜单/子菜单被误判删除。
        tray_submenus: list[QMenu] = [menu]

        def track_menu(child: QMenu) -> QMenu:
            tray_submenus.append(child)
            return child

        # 气泡是置顶 Tool 窗口（层级高于原生菜单 popup），托盘菜单弹出前
        # 先隐藏气泡，避免气泡盖住菜单
        menu.aboutToShow.connect(lambda: win.hide_speech_bubble())

        def add_tray_toggle(target: QMenu, label: str, checked, apply):
            """可勾选托盘条目：勾选态照旧即时翻转，副作用延到菜单关闭后。

            ``add_tray_action`` 的回调在菜单关闭后执行，此时 ``isChecked()`` 已是
            用户点出来的最终值——故 apply 收勾选态，而不是在连接时把它绑死。
            勾选态的接线保持原样（``setCheckable`` + 初始 ``setChecked`` + 弹出前
            ``sync_tray_checks`` 同步）；旧接线挂 ``toggled`` 连副作用，弹出前的那次
            程序化 ``setChecked`` 也会把它触发一遍（开一次菜单就把配置/系统登录项
            重写一遍），挂 ``triggered`` 没有这个副作用。
            """
            action = add_tray_action(target, label, lambda: apply(bool(action.isChecked())))
            action.setCheckable(True)
            action.setChecked(bool(checked))
            return action

        # 本段全部条目都会动窗口面（显示/激活桌宠窗、重建角色窗面、开关岛窗）或
        # 冒泡/系统登录项：托盘菜单是原生弹出（macOS 上是 NSMenu 跟踪会话），
        # 会话中做这些会被 AppKit 抑制（首次点击无反应，issue #4 家族），故一律
        # 走 add_tray_action——菜单先关，回调延到菜单真的不在之后再执行。
        add_tray_action(menu, '显示 / 隐藏', toggle_visible)
        add_tray_action(menu, '回到右下角', lambda: win.go_default_corner())

        def toggle_island(enabled: bool) -> None:
            island_cfg = dict(self.config.get("dynamic_island", {}) or {})
            island_cfg["enabled"] = bool(enabled)
            self.config.set("dynamic_island", island_cfg)
            self.config.save()
            self._sync_dynamic_island()

        island_action = None
        if feature_activation_mod.is_active("dynamic_island"):
            # 灵动岛模块未激活：这条直写配置 + _sync_dynamic_island 的托盘开关整条
            # 不出现（它是绕过设置页的第二条入口，留着就是「界面藏了、开关还在」）。
            island_action = add_tray_toggle(
                menu, '灵动岛',
                bool(self.config.get("dynamic_island", {}).get("enabled", False)),
                toggle_island)

        if self.enable_chat:
            add_tray_action(menu, 'AI 对话', self.instance.open_chat)
            add_tray_action(menu, '快速对话（气泡）', self.instance.open_quick_chat)
            add_tray_action(menu, 'AI 设置', self.instance.open_chat_settings)
        add_tray_action(menu, '桌宠设置', self.instance.open_modern_settings)

        m_char = track_menu(menu.addMenu('切换角色'))
        # 勾选态标**当前身份**的角色（换角色后本菜单会重建，见 _refresh_tray_menu）；
        # 读进程级配置会让勾永远停在出厂默认那只（与岛名同源缺陷）
        current = str(self._identity_config().get('character', catalog.DEFAULT_CHARACTER))
        for cid in catalog.list_available_characters():
            act = add_tray_action(
                m_char, cid, lambda cid=cid: self.instance.switch_character(cid))
            act.setCheckable(True)
            act.setChecked(cid == current)

        mouse_through = add_tray_toggle(
            menu, '鼠标穿透', bool(self.config.get('mouse_through', False)),
            win.set_mouse_through)

        menu.addSeparator()

        auto = add_tray_toggle(
            menu, '开机自启', autostart_mod.is_enabled(),
            lambda enabled: self.instance._set_autostart(enabled, win))

        def sync_tray_checks() -> None:
            # 设置对话框/右键菜单里改过的开关，弹出托盘菜单前同步复选状态
            #（托盘菜单在 _build_tray 时一次性构建，不复用则不刷新会过期）。
            # 只改看相、不触发副作用：副作用挂 triggered，程序化 setChecked 不发它。
            mouse_through.setChecked(bool(self.config.get('mouse_through', False)))
            auto.setChecked(autostart_mod.is_enabled())
            if island_action is not None:
                island_action.setChecked(bool(
                    self.config.get("dynamic_island", {}).get("enabled", False)
                ))

        menu.aboutToShow.connect(sync_tray_checks)

        menu.addSeparator()
        if self.enable_chat:
            if feature_activation_mod.is_active("dynamic_island"):
                # 余额属灵动岛模块：模块停用时不给一个"点了没反应"的入口
                menu.addAction('DeepSeek 余额', lambda: self.show_balance(win))
            if feature_activation_mod.is_active("system_tools"):
                # dsh 服务管理属系统工具模块（与 chat 无关，只挂构建能力分支）
                menu.addAction('启动 dsh web 界面', lambda: launch_harness_gui(win, target="web"))
                menu.addAction('启动桌面端界面', lambda: launch_harness_gui(win, target="desktop"))
        else:
            # 纯桌宠版本不提供本地 DSH 启动入口，只保留网页版入口
            menu.addAction('打开网页版 DeepSeek', open_deepseek_web)
        menu.addAction('检查更新', lambda: self.check_update(win))

        # 批5.2a §③.3：多窗时单托盘 + 每窗一个子菜单（显示/隐藏、切换角色、退出这只），
        # 替代 spike 的平铺菜单项；图标仍单托盘，逐窗动作经子菜单路由。
        if len(self.instances) > 1:
            menu.addSeparator()
            for inst in self.instances:
                win_i = inst.win
                if win_i is None:
                    continue
                slot_label = f"[slot-{inst.slot_id}]" if inst.slot_id is not None else ""
                sub = track_menu(menu.addMenu(f'桌宠 {slot_label}' if slot_label else '桌宠'))

                def _toggle(win=win_i) -> None:
                    if win.isVisible():
                        win.hide()
                    else:
                        win.show()

                sub.addAction('显示 / 隐藏', _toggle)
                sub.addAction('回到右下角', lambda w=win_i: w.go_default_corner())
                # 每窗独立的切换角色（读各自 config 的 current character）
                m_char = track_menu(sub.addMenu('切换角色'))
                cur = str(inst.config.get('character', catalog.DEFAULT_CHARACTER))
                for cid in catalog.list_available_characters():
                    act = m_char.addAction(cid)
                    act.setCheckable(True)
                    act.setChecked(cid == cur)
                    act.triggered.connect(
                        lambda checked=False, cid=cid, inst=inst: inst.switch_character(cid))

                def _exit(inst=inst) -> None:
                    self._on_window_exit_requested(inst)

                sub.addAction('退出这只', _exit)

        menu.addAction('退出', self.request_app_quit)

        tray.setContextMenu(menu)
        tray.setToolTip('dsh-pet 独立桌宠')
        tray.show()
        # F5：菜单已由新菜单接管后，显式记录所有权并释放被替换的旧菜单
        #（owner 生命周期：强引用保活到替换，旧菜单延迟销毁防泄漏）。
        self._install_tray_menu(menu, tray_submenus)
        return tray

    def _install_tray_menu(self, menu: QMenu, submenus: list[QMenu]) -> None:
        """显式接管托盘上下文菜单所有权（F5：owner 与替换/销毁顺序）。

        旧菜单必须先等新菜单 ``tray.setContextMenu(menu)`` 接管完成才释放：
        先 ``deleteLater`` 旧菜单、再记录新菜单的强引用集合，保证任何时刻
        托盘引用的菜单都有一份进程侧 Python 引用（PySide6 wrapper 不被回收），
        且被替换的旧菜单经事件循环延迟销毁，不会永久泄漏。

        除菜单本体外，还必须保活每个菜单的 QAction wrapper：子菜单的 menuAction
        挂在父菜单的 actions 列表里；这些 QAction wrapper 一旦被 GC 终结，对应
        QMenu 的 wrapper 即使仍被强引用也会被 PySide6 连带标记为已删除（读取
        sub.actions() 抛 Internal C++ object already deleted）。因此这里一并
        快照保活全部菜单的 actions，外部临时持有/丢弃 actions 列表不再造成失效。
        """
        old = self._tray_menu
        if old is not None:
            old.deleteLater()
        self._tray_menu = menu
        self._tray_submenus = list(submenus)
        snapshot: list = []
        for m in (menu, *submenus):
            try:
                snapshot.extend(m.actions())
            except RuntimeError:
                # 菜单刚被接管，正常不会走到；防御性跳过避免拖垮托盘刷新
                continue
        self._tray_actions = snapshot
