from __future__ import annotations

import logging

from PySide6.QtCore import QEvent, QPoint, Qt, QTimer, Signal
from PySide6.QtGui import QIcon, QTransform
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from .. import fish_settings, settings_visual
from .. import theme as prod_theme
from ..settings_host import TAB_TITLE
from ..settings_rows import SETTINGS_SCROLL_SLOT
from .theme import C, icon
from .widgets import ElidedLabel

log = logging.getLogger(__name__)

_K32_SCROLLBAR_QSS = """
QScrollBar:vertical {
    background: transparent;
    width: 8px;
    margin: 2px 0px 2px 0px;
}
QScrollBar::handle:vertical {
    background: #CBD3E4;
    min-height: 32px;
    border-radius: 4px;
}
QScrollBar::handle:vertical:hover {
    background: #AEBBD3;
}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {
    height: 0px;
    border: none;
    background: transparent;
}
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {
    background: transparent;
}
QScrollBar:horizontal {
    background: transparent;
    height: 8px;
    margin: 0px 2px 0px 2px;
}
QScrollBar::handle:horizontal {
    background: #CBD3E4;
    min-width: 32px;
    border-radius: 4px;
}
QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal {
    width: 0px;
    border: none;
    background: transparent;
}
"""

CATEGORIES = [
    ("models", "模型"),
    ("exec", "对话偏好"),
    ("memory", "记忆"),
    ("fish", "鱼群"),
    ("advanced", "高级"),
]

_TAB_TITLES = {
    "models": TAB_TITLE["models"],
    "exec": TAB_TITLE["exec"],
    "memory": TAB_TITLE["memory"],
    "fish": fish_settings.PAGE_TITLE,
    "skills": TAB_TITLE["skills"],
}

_LOADING_TEXT = {
    "models": "正在读取模型与连接设置…",
    "exec": "正在读取对话偏好…",
    "memory": "正在读取记忆页…",
    "fish": "正在读取鱼群设置…",
    "skills": "正在读取能力与工具…",
    "advanced": "正在打开高级设置…",
}


class _UnderlineTabs(QWidget):
    chosen = Signal(str)

    def __init__(self, items: list[tuple[str, str]], parent=None):
        super().__init__(parent)
        self._active = items[0][0]
        self._buttons: dict[str, QPushButton] = {}
        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(18)
        for key, label in items:
            b = QPushButton(label)
            b.setCheckable(True)
            b.setAutoDefault(False)
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            b.clicked.connect(lambda checked=False, k=key: self.choose(k))
            lay.addWidget(b)
            self._buttons[key] = b
        lay.addStretch(1)
        self.refresh()

    def choose(self, key: str):
        self._active = key
        self.refresh()
        self.chosen.emit(key)

    def set_active(self, key: str):
        self._active = key
        self.refresh()

    def refresh(self):
        for k, b in self._buttons.items():
            active = k == self._active
            b.setChecked(active)
            b.setStyleSheet(
                f"QPushButton {{ background: transparent; border: none; border-bottom: 2px solid {C['accent'] if active else 'transparent'};"
                f" border-radius: 0px; padding: 8px 2px 8px 2px; font-size: 13px; font-weight: {'600' if active else '400'};"
                f" color: {C['accent'] if active else C['ink2']}; }}"
                f"QPushButton:hover {{ color: {C['accent']}; }}"
                f"QPushButton:focus {{ color: {C['accent']}; border-bottom: 2px solid {C['accent']}; }}"
            )


class K32SettingsPage(QWidget):
    """K3.2 设置外壳：页签先上屏，真实生产内页下一拍装入；页签轴跟内页内容块同缘。"""

    returnChat = Signal()
    openTasks = Signal()
    notice = Signal(str, bool)
    categoryChanged = Signal(str)
    modelConfigurationSaved = Signal()
    reasoningEffortChanged = Signal(str)
    preferencesSaved = Signal()

    def __init__(self, config, controller, parent=None, *, session_id_provider=None):
        super().__init__(parent)
        self.config = config
        self.controller = controller
        self._sid_provider = session_id_provider
        self.setObjectName("assistant-settings-host")
        self.reduced_motion = False
        self._category = "models"
        self._subpage = ""
        self._built = False
        self._closed = False
        self._building = False
        self._ai_window = None
        self.fish_widget = None
        self.settings_drawer = None
        self._drawer_built = False
        self._drawer_scroll = None
        self._drawer_page = None
        self._axis_anchor_offset = None

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        self.top_bar = QWidget(self)
        self.top_bar.setObjectName("settingsTopBar")
        self.top_bar.setStyleSheet(f"QWidget#settingsTopBar {{ background: {prod_theme.SURFACE_PAGE}; }}")
        self._top_row = QHBoxLayout(self.top_bar)
        self._top_row.setContentsMargins(0, 0, 0, 0)
        self._top_row.setSpacing(0)
        self._top_col = QWidget(self.top_bar)
        self._top_col.setObjectName("settingsTopInner")
        self._top_col.setStyleSheet("QWidget#settingsTopInner { background: transparent; }")
        tl = QVBoxLayout(self._top_col)
        tl.setContentsMargins(0, 14, 0, 0)
        tl.setSpacing(8)

        r1 = QHBoxLayout()
        self.back_btn = QPushButton("返回对话")
        self.back_btn.setObjectName("outlineBtn")
        pm = icon("chevron-right", C["ink2"], 14).pixmap(14, 14).transformed(QTransform().rotate(180))
        self.back_btn.setIcon(QIcon(pm))
        self.back_btn.setToolTip("返回对话 (Esc)")
        self.back_btn.setAutoDefault(False)
        self.back_btn.clicked.connect(self.returnChat.emit)
        r1.addWidget(self.back_btn, 0)
        self.sub_back_btn = QPushButton("返回高级")
        self.sub_back_btn.setObjectName("outlineBtn")
        self.sub_back_btn.setAutoDefault(False)
        self.sub_back_btn.clicked.connect(self._leave_subpage)
        self.sub_back_btn.hide()
        r1.addWidget(self.sub_back_btn, 0)
        self.crumb_lab = QLabel("")
        self.crumb_lab.setObjectName("mutedText")
        self.crumb_lab.setStyleSheet(f"color: {C['ink2']}; font-size: 13px; font-weight: 500; background: transparent;")
        r1.addWidget(self.crumb_lab, 0)
        r1.addStretch(1)
        self.status_lab = ElidedLabel("", "mutedText")
        self.status_lab.setMaximumWidth(420)
        r1.addWidget(self.status_lab, 0)
        tl.addLayout(r1)

        self.tabs = _UnderlineTabs(CATEGORIES)
        self.tabs.chosen.connect(lambda key: self.select_category(key))
        tl.addWidget(self.tabs)
        self._top_row.addWidget(self._top_col, 0)
        outer.addWidget(self.top_bar)

        self.body_host = QWidget(self)
        self.body_host.setObjectName("settingsBodyHost")
        self.body_host.setStyleSheet(
            f"QWidget#settingsBodyHost {{ background: {prod_theme.SURFACE_PAGE}; border-bottom-right-radius: 13px; }}")
        self._body_lay = QHBoxLayout(self.body_host)
        self._body_lay.setContentsMargins(0, 8, 0, 16)
        self._body_lay.setSpacing(0)

        self.content_col = QWidget(self.body_host)
        self.content_col.setObjectName("settingsContentAxis")
        self.content_col.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Expanding)
        self._content_lay = QVBoxLayout(self.content_col)
        self._content_lay.setContentsMargins(0, 0, 0, 0)
        self._content_lay.setSpacing(0)

        self.real_pages_host = QWidget(self.content_col)
        self.real_pages_host.setObjectName("settingsRealPagesHost")
        self._real_lay = QVBoxLayout(self.real_pages_host)
        self._real_lay.setContentsMargins(0, 0, 0, 0)
        self._real_lay.setSpacing(0)
        self._loading_label = QLabel("", self.real_pages_host)
        self._loading_label.setObjectName("mutedText")
        self._loading_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._real_lay.addWidget(self._loading_label, 1, Qt.AlignmentFlag.AlignCenter)

        self.content_col.setLayout(self._content_lay)

        self.page_stack = QStackedWidget(self.content_col)
        self.page_stack.setObjectName("settingsInnerStack")
        self.page_stack.addWidget(self.real_pages_host)

        drawer_holder = QWidget(self.content_col)
        drawer_holder.setStyleSheet(f"QWidget {{ background: {prod_theme.SURFACE_PAGE}; }}")
        self._drawer_holder = drawer_holder
        self._drawer_holder_lay = QVBoxLayout(drawer_holder)
        self._drawer_holder_lay.setContentsMargins(0, 0, 0, 0)
        self._drawer_holder_lay.setSpacing(0)
        self._drawer_loading = QLabel("", drawer_holder)
        self._drawer_loading.setObjectName("mutedText")
        self._drawer_loading.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._drawer_holder_lay.addWidget(self._drawer_loading, 1, Qt.AlignmentFlag.AlignCenter)
        self.page_stack.addWidget(drawer_holder)

        self.page_stack.addWidget(self._build_migration_holder())
        self._content_lay.addWidget(self.page_stack, 1)
        self._body_lay.addWidget(self.content_col, 0)
        outer.addWidget(self.body_host, 1)

        self._build_kick_timer = QTimer(self)
        self._build_kick_timer.setSingleShot(True)
        self._build_kick_timer.setInterval(16)
        self._pending_build = None
        self._build_kick_timer.timeout.connect(self._run_pending_build)

        self._axis_timer = QTimer(self)
        self._axis_timer.setSingleShot(True)
        self._axis_timer.setInterval(30)
        self._axis_timer.timeout.connect(self._align_top_row_to_inner)

        self.top_bar.installEventFilter(self)
        self.body_host.installEventFilter(self)

    # ------------------------------------------------------------------ lazy holders

    def _build_migration_holder(self):
        holder = QWidget(self.content_col)
        self._migration_holder = holder
        lay = QVBoxLayout(holder)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(6)
        top = QHBoxLayout()
        b = QPushButton("‹ 返回高级")
        b.setObjectName("outlineBtn")
        b.setAutoDefault(False)
        b.clicked.connect(self._show_advanced_from_migration)
        top.addWidget(b, 0)
        crumb = QLabel("高级 · 旧数据迁移")
        crumb.setObjectName("mutedText")
        top.addWidget(crumb, 0)
        top.addStretch(1)
        lay.addLayout(top)
        self._migration_box = QVBoxLayout()
        self._migration_box.setContentsMargins(0, 0, 0, 0)
        lay.addLayout(self._migration_box, 1)
        self._migration_surface = None
        return holder

    def _ensure_drawer_built(self) -> bool:
        if self._drawer_built:
            return True
        from ..settings import AssistantSettingsDrawer

        self.settings_drawer = AssistantSettingsDrawer(self.config, self._drawer_holder)
        self._drawer = self.settings_drawer
        self.settings_drawer.use_inline_layout()
        self.settings_drawer.settings_saved.connect(self._on_drawer_saved)
        self.settings_drawer.task_log_requested.connect(self.openTasks.emit)
        self.settings_drawer.exec_status_requested.connect(self.openTasks.emit)
        self.settings_drawer.ai_pages_requested.connect(lambda: self.select_category("skills"))
        self.settings_drawer.migration_requested.connect(self.open_migration)

        scroll = QScrollArea(self._drawer_holder)
        scroll.setObjectName("settingsDrawerScroll")
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        scroll.viewport().setFocusPolicy(Qt.FocusPolicy.NoFocus)
        drawer_page = QWidget()
        drawer_page.setObjectName("assistant-settings-page-drawer")
        dp_lay = QVBoxLayout(drawer_page)
        dp_lay.setContentsMargins(0, 0, 0, 0)
        dp_lay.setSpacing(0)
        dp_lay.addWidget(self.settings_drawer)
        self._drawer_page = drawer_page
        scroll.setWidget(drawer_page)
        self.settings_drawer.setVisible(True)
        self._drawer_holder_lay.addWidget(scroll, 1)
        self._drawer_holder_lay.activate()
        self._drawer_scroll = scroll
        self._drawer_loading.hide()
        self._drawer_built = True
        if self._ai_window is not None and hasattr(self._ai_window, "attach_preferences"):
            self._ai_window.attach_preferences(self.settings_drawer)
        self._apply_settings_styles()
        self._schedule_axis_sync()
        return True

    def _on_drawer_saved(self):
        self._show_saved("设置已保存")
        self.preferencesSaved.emit()

    def open_migration(self):
        if not self._built and not self.ensure_built():
            return
        if self._migration_surface is None:
            from ..migrate_ui import MigrationSurface

            scroll = QScrollArea(self._migration_holder)
            scroll.setWidgetResizable(True)
            scroll.setFrameShape(QFrame.Shape.NoFrame)
            scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            inner = QWidget()
            inner.setStyleSheet(settings_visual.stylesheet(self.config))
            il = QVBoxLayout(inner)
            il.setContentsMargins(16, 12, 16, 16)
            self._migration_surface = MigrationSurface(
                self.config, inner,
                busy_probe=lambda: self.controller.is_busy(),
            )
            il.addWidget(self._migration_surface)
            il.addStretch(1)
            scroll.setWidget(inner)
            self._migration_box.addWidget(scroll, 1)
        self.page_stack.setCurrentWidget(self._migration_holder)
        self.tabs.set_active("advanced")
        self.sub_back_btn.hide()
        self.crumb_lab.setText("高级 · 旧数据迁移")
        self._apply_settings_styles()
        self._schedule_axis_sync()

    def _show_advanced_from_migration(self):
        self.select_category("advanced")

    def _apply_settings_styles(self):
        css = (
            prod_theme.stylesheet(self.config)
            + "\n"
            + settings_visual.stylesheet(self.config)
            + "\n"
            + _K32_SCROLLBAR_QSS
            + f"\nQWidget#settingsBodyHost {{ background: {prod_theme.SURFACE_PAGE}; border-bottom-right-radius: 13px; }}"
        )
        if css != getattr(self, "_applied_settings_css", None):
            self._applied_settings_css = css
            self.setStyleSheet(css)

    # ------------------------------------------------------------------ inner build

    def ensure_built(self) -> bool:
        if self._built:
            return True
        if self._closed:
            return False
        from .. import ai_settings_entry
        from ..harness_config import HarnessConfigLink

        main_healthy = self.controller._healthy_main_client() is not None
        if self._building:
            return False
        self._building = True
        try:
            controller = self.controller

            def current_client():
                return controller.config_client()

            link = HarnessConfigLink(
                connect=current_client,
                session_id=self._current_sid(),
            )
            self._config_link_obj = link
            window = ai_settings_entry.assemble(
                self, config=self.config, link=link, probe=None,
                session_id=self._current_sid(), parent=self.real_pages_host, include_goal=False,
            )
            window.setWindowFlags(Qt.WindowType.Widget)
            window.tabs.tabBar().hide()
            window.setProperty("settingsEmbedded", True)
            window.setStyleSheet("")
            for area in window.findChildren(QScrollArea):
                area.setFocusPolicy(Qt.FocusPolicy.NoFocus)
                vp = area.viewport() if hasattr(area, "viewport") else None
                if vp is not None:
                    vp.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            self._real_lay.addWidget(window, 1)
            window.saved.connect(self._on_models_saved)
            window.model_facts.effort_changed.connect(self.reasoningEffortChanged.emit)
            window.web_search.save_succeeded.connect(lambda: self._show_saved("网页搜索设置已保存"))

            fish = fish_settings.build_deferred_widget(
                window._client, on_saved=window.reload, parent=window)
            window.tabs.addTab(fish.tab, fish_settings.PAGE_TITLE)
            window.fish_widget = fish
            window.fish_page = fish.page_view
            window.saved.connect(fish.refresh_if_clean)
            self.fish_widget = fish
            self._ai_window = window
            window.hide()

            if self._drawer_built and hasattr(window, "attach_preferences"):
                window.attach_preferences(self.settings_drawer)

            self._apply_settings_styles()
            self._built = True
            self.status_lab.clear()
            if not main_healthy:
                self._show_saved("主引擎未就绪，正使用独立配置服务编辑；保存后自动重连真实引擎")
            return True
        except Exception as exc:  # noqa: BLE001
            log.warning("K32 设置页装配失败", exc_info=True)
            self._loading_label.setText("设置页暂时未能加载，点「重试」或稍后再试。")
            self.notice.emit(f"设置页加载失败：{str(exc).splitlines()[0][:120]}", True)
            return False
        finally:
            self._building = False

    def prewarm(self) -> bool:
        """闲时预构建内页（不切页、不改变用户当前页面；引擎未就绪不预开恢复服务）。"""
        if (self._built or self._closed or self.controller._healthy_main_client() is None
                or self._category not in ("models", "exec", "memory", "fish")):
            return self._built
        ok = self.ensure_built()
        if ok:
            self._mount_current_inner_tab(animate=False)
        return ok

    def _current_sid(self) -> str:
        return str(self._sid_provider() or "") if callable(self._sid_provider) else ""

    def _config_link(self):
        return getattr(self, "_config_link_obj", None)

    def invalidate_config_link(self):
        link = getattr(self, "_config_link_obj", None)
        if link is not None:
            link.close()

    def _on_models_saved(self):
        if not self.controller._ready:
            self._show_saved("模型与连接已保存，正在释放恢复服务并重连真实引擎…")
            self.invalidate_config_link()
        else:
            if self._category == "models":
                self.status_lab.clear()
            else:
                self._show_saved("模型与连接已保存")
            self.controller.refresh_model_catalog()
        self.modelConfigurationSaved.emit()

    def _show_saved(self, text: str):
        self.status_lab.setText(str(text or ""))
        self.status_lab.setToolTip(str(text or ""))

    # ------------------------------------------------------------------ category switching

    def show_category(self, key: str):
        self.select_category(key)

    def select_category(self, key: str, from_tab: bool = False):
        if key == "drawer":
            key = "advanced"
        prev_cat = self._category
        self._category = key
        if prev_cat != key or key == "models":
            self.status_lab.clear()
        self._subpage = ""
        self.sub_back_btn.hide()
        self.crumb_lab.clear()
        self.tabs.set_active("advanced" if key in ("advanced", "skills") else key)

        if key == "advanced":
            self._drawer_loading.setText(_LOADING_TEXT["advanced"])
            self._drawer_loading.setVisible(not self._drawer_built)
            self.page_stack.setCurrentWidget(self._drawer_holder)
            self._schedule_category_action(self._build_advanced_action)
            self.categoryChanged.emit("advanced")
            return

        self.page_stack.setCurrentWidget(self.real_pages_host)
        if not self._built:
            self._loading_label.setText(_LOADING_TEXT.get(key, "正在读取设置…"))
            self._loading_label.setVisible(True)
            self._schedule_category_action(self._build_inner_action)
        else:
            self._mount_current_inner_tab(animate=False)
        self.categoryChanged.emit(key)

    def _schedule_category_action(self, fn):
        self._pending_build = fn
        self._build_kick_timer.start()

    def _run_pending_build(self):
        fn = self._pending_build
        self._pending_build = None
        if fn is not None and not self._closed:
            fn()

    def _build_inner_action(self):
        if self._category not in ("models", "exec", "memory", "fish", "skills"):
            return
        was_built = self._built
        if self.ensure_built():
            self._mount_current_inner_tab(animate=not was_built)

    def _mount_current_inner_tab(self, *, animate: bool):
        if self._closed or self._ai_window is None:
            return
        key = self._category
        window = self._ai_window
        if key == "skills":
            self._subpage = "skills"
            self.sub_back_btn.show()
            self.crumb_lab.setText("高级 · 能力与工具")
            self.page_stack.setCurrentWidget(self.real_pages_host)
            window.setVisible(True)
            window.tabs.setCurrentIndex(self._tab_index(window, "skills"))
            self.tabs.set_active("advanced")
        elif key in ("models", "exec", "memory", "fish"):
            self._subpage = ""
            self.sub_back_btn.hide()
            self.crumb_lab.clear()
            self.page_stack.setCurrentWidget(self.real_pages_host)
            window.setVisible(True)
            window.tabs.setCurrentIndex(self._tab_index(window, key))
            if key == "exec" and hasattr(window, "web_search"):
                window.web_search.refresh_web_search()
            reload_attr = {"memory": "memory_widget", "fish": "fish_widget"}.get(key)
            if reload_attr:
                target = getattr(window, reload_attr, None)
                refresh = getattr(target, "refresh_if_clean", None) or getattr(target, "reload", None)
                if callable(refresh):
                    try:
                        refresh()
                    except Exception:
                        log.info("设置分类刷新失败：%s", key, exc_info=True)
        self._loading_label.hide()
        self._apply_settings_styles()
        self._schedule_axis_sync()
        if animate and not self.reduced_motion and self.real_pages_host.graphicsEffect() is None:
            from .. import motion

            motion.fade_in(self.real_pages_host)

    def _build_advanced_action(self):
        if self._category != "advanced":
            return
        was_built = self._drawer_built
        self._ensure_drawer_built()
        if self.settings_drawer is not None:
            self.settings_drawer.setVisible(True)
        self.page_stack.setCurrentWidget(self._drawer_holder)
        self._drawer_loading.hide()
        self._apply_settings_styles()
        self._schedule_axis_sync()
        if not was_built and not self.reduced_motion and self._drawer_holder.graphicsEffect() is None:
            from .. import motion

            motion.fade_in(self._drawer_holder)

    def _leave_subpage(self):
        self.select_category("advanced")

    @staticmethod
    def _tab_index(window, key: str) -> int:
        title = _TAB_TITLES[key]
        for index in range(window.tabs.count()):
            if window.tabs.tabText(index) == title:
                return index
        raise KeyError(f"设置页签里找不到「{title}」")

    # ------------------------------------------------------------------ lifecycle & axis

    def shutdown(self):
        self._closed = True
        self._pending_build = None
        self._build_kick_timer.stop()
        self._axis_timer.stop()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._sync_column_axis()

    def showEvent(self, event):
        super().showEvent(event)
        self._sync_column_axis()
        if not self._built and self._category != "advanced" and not self._building:
            # Already on settings shell: ensure pending build is scheduled, no sync block here.
            self._schedule_category_action(self._build_inner_action)

    def eventFilter(self, obj, event):
        if obj in (self.top_bar, self.body_host) and event.type() == QEvent.Type.Resize:
            self._sync_column_axis()
        return super().eventFilter(obj, event)

    def _schedule_axis_sync(self):
        self._axis_timer.start()

    @staticmethod
    def _outer_col_target_width() -> int:
        from ..settings_visual import CONTENT_WIDTH

        return CONTENT_WIDTH + 2 * prod_theme.SETTINGS_PAGE_PAD + 2 * SETTINGS_SCROLL_SLOT

    def _sync_column_axis(self):
        if not hasattr(self, "body_host"):
            return
        top_w = max(240, int(self.top_bar.width()))
        body_w = max(240, int(self.body_host.width()))
        side = 28 if min(top_w, body_w) >= 900 else 20
        col_w = max(200, min(self._outer_col_target_width(), min(top_w, body_w) - 2 * side))
        self.content_col.setFixedWidth(col_w)
        m_body = max(0, (body_w - col_w) // 2)
        self._body_lay.setContentsMargins(m_body, 8, max(0, body_w - col_w - m_body), 16)
        self._top_col.setFixedWidth(col_w)
        m_top = max(0, (top_w - col_w) // 2)
        self._top_row.setContentsMargins(m_top, 0, max(0, top_w - col_w - m_top), 0)
        self._schedule_axis_sync()

    def _active_inner_column_widget(self) -> QWidget | None:
        cur = self.page_stack.currentWidget()
        scope = None
        if cur is self.real_pages_host and self._built and self._ai_window is not None:
            scope = self._ai_window.tabs.currentWidget()
        elif cur is self._drawer_holder and self._drawer_built:
            scope = self._drawer_page or self.settings_drawer
        if scope is None:
            return None
        col = scope.findChild(QWidget, "modelProviderWorkspace")
        if col is None:
            col = scope.findChild(QWidget, "settings-page-column")
        if col is None and scope.objectName() == "settings-page-column":
            col = scope
        if col is not None and col.width() >= 120:
            return col
        return None

    def _align_top_row_to_inner(self):
        if self._closed or not self.isVisible():
            return
        col = self._active_inner_column_widget()
        if col is None:
            return
        top_local_x = self.top_bar.mapTo(self, QPoint(0, 0)).x()
        lx = col.mapTo(self, QPoint(0, 0)).x()
        rx = col.mapTo(self, QPoint(col.width(), 0)).x()
        if self.page_stack.currentWidget() is self.real_pages_host and lx > 0:
            self._axis_anchor_offset = lx - top_local_x
        if self._axis_anchor_offset is not None:
            lx = top_local_x + self._axis_anchor_offset
            rx = lx + col.width()
        top_w = self.top_bar.width()
        left = max(0, min(lx, top_w - 80))
        right = max(left + 80, min(rx, top_w))
        if (self._top_row.contentsMargins().left() != left or
                self._top_col.width() != (right - left)):
            self._top_row.setContentsMargins(left, 0, max(0, top_w - right), 0)
            self._top_col.setFixedWidth(right - left)
