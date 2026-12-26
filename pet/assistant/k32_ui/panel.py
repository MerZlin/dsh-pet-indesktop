"""K3.2 恢复版工作台面板：样板的视觉外壳与阅读节奏，接生产 HarnessAssistant 真实服务。"""

from __future__ import annotations

import logging
import subprocess
import time
from pathlib import Path

import shiboken6
from PySide6.QtCore import QEvent, QPoint, QRect, Qt, QTimer, Signal
from PySide6.QtGui import QIcon, QKeyEvent, QMouseEvent, QPainter
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QHBoxLayout,
    QMainWindow,
    QMenu,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from .. import commands as commands_mod
from .. import motion
from .. import harness_records as hrecords
from .. import plan_mode as plan_mode_mod
from .. import task_tree as tt
from .. import theme as prod_theme
from ..harness_session import exec_tier
from . import command_bridge
from . import presentation as pres
from .backend import K32BackendController, draft_store_for
from .decision_cards import QuestionDock
from .identity import ApprovalDock, ContextSnapshot, WhaleAvatar, whale_pixmap
from .library import SessionLibraryOverlay
from .markdown_reply import CodeBlockCard, MarkdownTextView
from .settings_page import K32SettingsPage
from .side_question import SIDE_RAIL_WIDTH, SideQuestionHost
from .theme import C, STYLESHEET, system_animations_enabled
from .turn_block import TurnBlock, UserBubble
from .widgets import (
    CommandPalette,
    Composer,
    EmptyState,
    FishSchoolWidget,
    HeaderBar,
    InlineConfirmStrip,
    Sidebar,
    Toast,
    clear_layout,
)
from .window_chrome import FramelessEdgeResizer
from .window_shell import SHELL_MARGIN, ShellShadowCache

log = logging.getLogger(__name__)

CONTENT_MAX_WIDTH = 900
_APPROVAL_RECEIPT_HOLD_MS = 6500


class _ServiceHandle:
    provider = None

    def __init__(self, controller: K32BackendController):
        self._controller = controller

    def shutdown(self):
        self._controller.close_backend()


class WindowHeader(HeaderBar):
    def __init__(self, window: "K32RecoveredPanel"):
        super().__init__(window)
        self._drag_pos: QPoint | None = None

    def mousePressEvent(self, event: QMouseEvent):
        if event.button() == Qt.MouseButton.LeftButton and self.childAt(event.position().toPoint()) is None:
            self._drag_pos = event.globalPosition().toPoint() - self.window().frameGeometry().topLeft()
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent):
        if self._drag_pos is not None and event.buttons() & Qt.MouseButton.LeftButton:
            self.window().move(event.globalPosition().toPoint() - self._drag_pos)
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent):
        self._drag_pos = None
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event: QMouseEvent):
        self.window().toggle_maximized()


class K32RecoveredPanel(QMainWindow):
    finished = Signal(int)

    PAGE_CHAT = "chat"
    PAGE_TASKS = "tasks"
    PAGE_SETTINGS = "settings"

    STARTER_PROMPTS = {
        "fix-tests": "检查当前项目的失败测试，定位原因并做最小修复，完成后跑聚焦测试验证。",
        "fish": "并行评审当前项目的这次改动：拆分不同检查面核对风险与遗漏，完成后汇总核对证据。",
        "delivery": "整理一份当前工作的验收报告：汇总改动内容、真实测试结果和仍待确认的事项。",
    }

    def __init__(self, config, *, pet_window=None, notifier=None, reveal_session=None,
                 script: str | None = None, workspace: str | None = None,
                 approval: str | None = None, reduced_motion: bool | None = None,
                 parent=None) -> None:
        super().__init__(parent)
        self.config = config
        self.pet_window = pet_window
        self._system_notifier = notifier
        self._reveal_session = reveal_session
        self.setObjectName("assistant-window")
        self.setWindowTitle("肥鱼助手")
        self.setWindowFlags(Qt.WindowType.Window | Qt.WindowType.FramelessWindowHint)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAutoFillBackground(False)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, False)
        self.setMinimumSize(640, 460)
        self.resize(1180, 800)
        self.setStyleSheet(STYLESHEET)

        self._release_committed = False
        self._closed_unsubmitted = False
        self._last_ready_reason = ""
        self._closed_once = False
        self._close_confirmed = False
        self._hidden_busy = False
        self._sidebar_override: bool | None = None
        self.reduced_motion = (not system_animations_enabled()) if reduced_motion is None else bool(reduced_motion)
        self.current_page = self.PAGE_CHAT
        self.model_name = ""
        self._model_name = ""
        self._reasoning_effort_label = ""
        self._model_status_text = ""
        self._model_menu = None
        self._pending_send_on_ready = False
        self._pending_send_sid = ""
        self._chat_title = "新对话"
        self._palette_muted_for = ""
        self._preserve_command_input = False
        self._restoring_draft = False
        self._mount_guard = False

        self._turn_blocks: dict[object, TurnBlock] = {}
        self._turn_order: list = []
        self._optimistic_blocks: list[tuple[str, QWidget, TurnBlock]] = []
        self._user_bubbles: list[UserBubble] = []
        self.fish: FishSchoolWidget | None = None
        self.empty_widget: EmptyState | None = None
        self._sessions_cache: tuple = ()
        self._draft_flags: dict[str, bool] = {}
        self._current_tools_all: tuple = ()

        self._approval_req_id = ""
        self._approval_active = False
        self._approval_submitting = False
        self._approval_receipt_ok = False
        self._receipt_for_rid = ""

        self._question_obj = None
        self._question_id = ""

        self._follow_output = True
        self._scroll_guard = False
        self._scroll_gen = 0
        self._notice_gen = 0
        self._notice_clear_text = ""
        self._pending_local_timers = set()
        self._edge_resizer = None
        self.shell_inset = SHELL_MARGIN
        self._last_input_ts = time.monotonic()
        self._prewarm_attempts = 0
        self._prewarm_scheduled = False
        self._shadow_cache = ShellShadowCache(self, self)
        self._settings_built = False
        self._tasks_built = False
        self._task_log_drawer = None

        self.commands = commands_mod.CommandRegistry()
        self.controller = K32BackendController(
            self.config, workspace=workspace, script=script, approval=approval, parent=self)
        self.service = _ServiceHandle(self.controller)

        self._draft_save_timer = QTimer(self)
        self._draft_save_timer.setSingleShot(True)
        self._draft_save_timer.setInterval(700)
        self._draft_save_timer.timeout.connect(self._autosave_draft_now)
        self._draft_autosave_sid = ""

        self._search_debounce = QTimer(self)
        self._search_debounce.setSingleShot(True)
        self._search_debounce.setInterval(280)
        self._search_debounce.timeout.connect(self._run_library_search)

        self._notice_clear_timer = QTimer(self)
        self._notice_clear_timer.setSingleShot(True)
        self._notice_clear_timer.setInterval(5000)
        self._notice_clear_timer.timeout.connect(self._clear_notice_if_current)
        # 正向审批作用域回执的可读保留窗口（毫秒）：快回合结束后用户也能看清 30 分钟范围，再由定时器收起。
        self._approval_receipt_hold_timer = QTimer(self)
        self._approval_receipt_hold_timer.setSingleShot(True)
        self._approval_receipt_hold_timer.setInterval(_APPROVAL_RECEIPT_HOLD_MS)
        self._approval_receipt_hold_timer.timeout.connect(self._expire_approval_receipt_hold)

        self._focus_timer = QTimer(self)
        self._focus_timer.setSingleShot(True)
        self._focus_timer.setInterval(0)
        self._focus_target = None
        self._focus_timer.timeout.connect(self._apply_deferred_focus)
        self._focus_still_valid = None

        self._build_shell()
        self._connect_signals()
        self.command_bridge_bind()
        self._sync_shell_frame_geometry()
        self.apply_responsive()
        self.session_library.reduced_motion = self.reduced_motion
        self.settings_page.reduced_motion = self.reduced_motion
        self.header.set_permission(exec_tier(self.config))
        self.header.set_workspace(self.controller.refresh_workspace_labels())
        self.composer.set_send_mode(self.controller.set_send_shortcut_from_config())
        self._sync_plan_chip()
        self._reset_chat_layout(to_empty=True)

    # ------------------------------------------------------------------ build shell

    def _build_shell(self):
        root = QWidget(self)
        root.setObjectName("appRoot")
        root.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        root.setAutoFillBackground(False)
        self.setCentralWidget(root)
        self.outer_frame_lay = QHBoxLayout(root)
        self.outer_frame_lay.setContentsMargins(SHELL_MARGIN, SHELL_MARGIN, SHELL_MARGIN, SHELL_MARGIN)
        self.outer_frame_lay.setSpacing(0)
        self.shell_card = QFrame(root)
        self.shell_card.setObjectName("k32OuterShell")
        self.shell_card.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.outer_frame_lay.addWidget(self.shell_card)
        self.root_lay = QHBoxLayout(self.shell_card)
        self.root_lay.setContentsMargins(0, 0, 0, 0)
        self.root_lay.setSpacing(0)

        self.sidebar = Sidebar()
        self.root_lay.addWidget(self.sidebar)

        self.right_col = QWidget(self.shell_card)
        self.right_lay = QVBoxLayout(self.right_col)
        self.right_lay.setContentsMargins(0, 0, 0, 0)
        self.right_lay.setSpacing(0)
        self.root_lay.addWidget(self.right_col, 1)

        self.header = WindowHeader(self)
        self.right_lay.addWidget(self.header)

        self.body_host = QWidget(self.right_col)
        self.right_lay.addWidget(self.body_host, 1)
        body_lay = QVBoxLayout(self.body_host)
        body_lay.setContentsMargins(0, 0, 0, 0)
        body_lay.setSpacing(0)

        self.main_page = QWidget()
        self.main_page.setObjectName("chatPage")
        outer_chat_lay = QHBoxLayout(self.main_page)
        outer_chat_lay.setContentsMargins(0, 0, 0, 0)
        outer_chat_lay.setSpacing(0)
        self.chat_primary = QWidget()
        self.chat_primary.setObjectName("chatPrimary")
        main_lay = QVBoxLayout(self.chat_primary)
        main_lay.setContentsMargins(0, 0, 0, 0)
        main_lay.setSpacing(0)
        outer_chat_lay.addWidget(self.chat_primary, 1)

        self.scroll = QScrollArea()
        self.scroll.setObjectName("chatScroll")
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scroll_content = QWidget()
        self.scroll_content.setObjectName("chatCanvas")
        self.scroll_content.setStyleSheet(f"QWidget#chatCanvas {{ background: {C['surface']}; }}")
        scroll_outer = QHBoxLayout(self.scroll_content)
        scroll_outer.setContentsMargins(32, 0, 32, 0)
        scroll_outer.setSpacing(0)
        self.column = QWidget()
        self.column.setMaximumWidth(CONTENT_MAX_WIDTH)
        self.column.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        self.column_lay = QVBoxLayout(self.column)
        self.column_lay.setContentsMargins(0, 24, 0, 20)
        self.column_lay.setSpacing(14)
        scroll_outer.addWidget(self.column, 1)
        self.scroll.setWidget(self.scroll_content)
        main_lay.addWidget(self.scroll, 1)

        self.scroll.verticalScrollBar().valueChanged.connect(self._on_scroll_value_changed)
        self.scroll.verticalScrollBar().rangeChanged.connect(self._on_scroll_range_changed)
        self.scroll.viewport().installEventFilter(self)
        self.chat_primary.installEventFilter(self)

        self.decision_axis = QWidget()
        self.decision_axis.setObjectName("decisionAxis")
        self.decision_axis.setStyleSheet(f"QWidget#decisionAxis {{ background: {C['surface']}; }}")
        da = QHBoxLayout(self.decision_axis)
        da.setContentsMargins(32, 0, 32, 8)
        self._decision_holder = QWidget()
        self._decision_holder.setMaximumWidth(CONTENT_MAX_WIDTH)
        self._decision_holder.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        dh = QVBoxLayout(self._decision_holder)
        dh.setContentsMargins(0, 0, 0, 0)
        dh.setSpacing(6)

        self.approval_dock = ApprovalDock()
        self.question_dock = QuestionDock()
        self.question_bar = QPushButton("待回答提问：点击查看并回答")
        self.question_bar.setObjectName("outlineBtn")
        self.question_bar.setAutoDefault(False)
        self.question_bar.setCursor(Qt.CursorShape.PointingHandCursor)
        self.question_bar.setVisible(False)
        self.confirm_strip = InlineConfirmStrip()
        for w in (self.approval_dock, self.question_dock, self.question_bar, self.confirm_strip):
            dh.addWidget(w)
        da.addWidget(self._decision_holder, 1)
        self.decision_axis.setVisible(False)
        main_lay.addWidget(self.decision_axis, 0)

        self.side_bottom_host = QWidget()
        self.side_bottom_host.setObjectName("sideBottomHost")
        self.side_bottom_lay = QVBoxLayout(self.side_bottom_host)
        self.side_bottom_lay.setContentsMargins(32, 2, 32, 6)
        self.side_bottom_lay.setSpacing(0)
        self.side_bottom_host.setVisible(False)
        main_lay.addWidget(self.side_bottom_host, 0)

        self.composer_axis = QWidget()
        self.composer_axis.setObjectName("composerAxis")
        self.composer_axis.setStyleSheet(f"QWidget#composerAxis {{ background: {C['surface']}; }}")
        ca = QHBoxLayout(self.composer_axis)
        ca.setContentsMargins(32, 8, 32, 12)
        ca.setSpacing(0)
        self.composer_holder = QWidget()
        self.composer_holder.setMaximumWidth(CONTENT_MAX_WIDTH)
        self.composer_holder.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        ch = QVBoxLayout(self.composer_holder)
        ch.setContentsMargins(0, 0, 0, 0)
        self.composer = Composer()
        ch.addWidget(self.composer)
        ca.addWidget(self.composer_holder, 1)
        main_lay.addWidget(self.composer_axis, 0)
        self.state_label = self.composer.notice_lab

        self.page_stack = QStackedWidget()
        self.page_stack.setObjectName("pageStack")
        self.page_stack.addWidget(self.main_page)

        self.tasks_page = QWidget()
        self.tasks_page.setObjectName("tasksPageHost")
        self.tasks_page_lay = QVBoxLayout(self.tasks_page)
        self.tasks_page_lay.setContentsMargins(0, 0, 0, 0)
        self.tasks_page_lay.setSpacing(0)
        self.page_stack.addWidget(self.tasks_page)

        self.settings_page = K32SettingsPage(
            self.config, self.controller, session_id_provider=lambda: self.controller._session_id)
        self.page_stack.addWidget(self.settings_page)
        body_lay.addWidget(self.page_stack, 1)

        self.side_right_host = QWidget(self.main_page)
        self.side_right_host.setObjectName("sideQuestionRightHost")
        self.side_right_host.setFixedWidth(SIDE_RAIL_WIDTH)
        self.side_right_host.setStyleSheet(f"QWidget#sideQuestionRightHost {{ background: {C['surface']}; }}")
        self.side_right_lay = QVBoxLayout(self.side_right_host)
        self.side_right_lay.setContentsMargins(14, 14, 16, 14)
        self.side_right_lay.setSpacing(0)
        self.side_right_host.setVisible(False)
        outer_chat_lay.addWidget(self.side_right_host, 0)
        self.side_question_ui = SideQuestionHost(
            self, self.side_right_host, self.side_right_lay,
            self.side_bottom_host, self.side_bottom_lay,
        )
        self.side_question_ui.panel.ask_requested.connect(self._on_side_panel_ask)
        self._edge_resizer = FramelessEdgeResizer(self)

        self.palette = CommandPalette(self.body_host, registry=self.commands)
        self.session_library = SessionLibraryOverlay(self.shell_card)
        self.toast = Toast(self.body_host)

    def _connect_signals(self):
        h = self.header
        h.sidebarToggle.connect(self.toggle_sidebar)
        h.workspaceChosen.connect(self._on_workspace_chosen_path)
        h.permissionChosen.connect(self._on_permission_chosen)
        h.fishPillClicked.connect(self.focus_fish)
        h.recordsClicked.connect(lambda: self.show_page(self.PAGE_TASKS))
        h.minimizeClicked.connect(self.showMinimized)
        h.maximizeClicked.connect(self.toggle_maximized)
        h.closeClicked.connect(self.close)

        sb = self.sidebar
        sb.newChatRequested.connect(self._new_session_action)
        sb.sessionSelected.connect(self._on_sidebar_session_selected)
        sb.settingsRequested.connect(lambda: self.show_page(self.PAGE_SETTINGS))
        sb.recordsRequested.connect(lambda: self.show_page(self.PAGE_TASKS))
        sb.navRequested.connect(self.show_page)
        sb.libraryRequested.connect(self.open_library)
        sb.searchRequested.connect(self.open_library)

        cp = self.composer
        cp.sendClicked.connect(self.on_send)
        self.composer.steerClicked.connect(self.on_steer)
        cp.stopClicked.connect(self.stop_message)
        cp.modelClicked.connect(self.open_model_menu)
        cp.commandClicked.connect(self.toggle_command_palette)
        cp.queueCancelRequested.connect(self.controller.clear_queue)
        cp.ctx_btn.compactRequested.connect(self.controller.compact_context)
        cp.ctx_btn.set_reduced_motion(self.reduced_motion)
        cp.model_btn.setIcon(QIcon(whale_pixmap(15, C["accent"])))
        cp.model_btn.setIconSize(self.composer.send_btn.iconSize())
        cp.edit.textChanged.connect(self._on_editor_changed)
        cp.edit.palette_handler = self.palette.handle_key

        self.palette.commandChosen.connect(self.handle_command_text)
        self.palette.completionRequested.connect(self._on_palette_complete)
        self.palette.rejected.connect(lambda msg: self._show_notice(msg, True))
        self.palette.state_provider = lambda: commands_mod.CommandState(busy=self.controller.is_busy())

        self.approval_dock.decided.connect(self._on_approval_decided)
        self.question_dock.answered.connect(self._on_question_answered)
        self.question_dock.deferred.connect(self._on_question_deferred)
        self.question_bar.clicked.connect(self._reopen_question)
        self.confirm_strip.confirmed.connect(self._sync_decision_visibility)
        self.confirm_strip.cancelled.connect(self._sync_decision_visibility)

        self.side_question_ui.panel.closed.connect(lambda: self.composer.edit.setFocus())
        self.side_question_ui.panel.cancel_requested.connect(self.controller.cancel_side_question)

        self.settings_page.returnChat.connect(lambda: self.show_page(self.PAGE_CHAT))
        self.settings_page.openTasks.connect(lambda: self.show_page(self.PAGE_TASKS))
        self.settings_page.notice.connect(lambda text, warn: self._show_notice(text, warn))
        self.settings_page.modelConfigurationSaved.connect(self._on_model_config_saved)
        self.settings_page.reasoningEffortChanged.connect(self._on_settings_effort_changed)
        self.composer.config = self.config
        self.composer.attachmentNotice.connect(self._show_notice)
        self._refresh_image_pick_gate()
        self.settings_drawer_saved_connect()

        self.session_library.sessionChosen.connect(self._on_library_session_chosen)
        self.session_library.closed.connect(self._on_library_closed)
        self.session_library.queryChanged.connect(self._on_library_query_changed)

        c = self.controller
        c.readyChanged.connect(self._on_ready_changed)
        c.execTierChanged.connect(self._on_exec_tier_changed)
        c.sessionsChanged.connect(self._on_sessions_changed)
        c.draftFlagsChanged.connect(self._on_draft_flags_changed)
        c.sessionSwitched.connect(self._on_session_switched)
        c.turnStarted.connect(self._on_turn_started)
        c.submitFailed.connect(self._on_submit_failed)
        c.turnViewUpdated.connect(self._on_turn_view_updated)
        c.turnFinished.connect(self._on_turn_finished)
        c.stateNotice.connect(self._on_state_notice)
        c.steerResult.connect(self._on_steer_result)
        c.composerBusyChanged.connect(self._on_busy_changed)
        c.queueCountChanged.connect(self.composer.set_queue_count)
        c.queueRestored.connect(self._on_queue_restored)
        c.approvalPresented.connect(self._on_approval_presented)
        c.approvalReceipt.connect(self._on_approval_receipt)
        c.approvalError.connect(self._on_approval_error)
        c.questionPresented.connect(self._on_question_presented)
        c.questionReceipt.connect(self._on_question_receipt)
        c.questionError.connect(self._on_question_error)
        c.sideShowResult.connect(self._on_side_show_result)
        c.fishMembersChanged.connect(self._on_fish_members)
        c.modelLabelChanged.connect(self._on_model_label)
        c.contextCompositionChanged.connect(self._on_context_composition)
        c.childNotice.connect(self._on_child_notice)
        c.undoConfirmRequested.connect(self._show_undo_confirm)
        c.requestOpenSettings.connect(lambda tab: self.show_page(self.PAGE_SETTINGS, settings_tab=tab))
        c.catalogChanged.connect(self._on_catalog_changed)
        c.searchResultsReady.connect(self._on_search_results)
        c.searchFailed.connect(self._on_search_failed)
        c.workspaceSwitched.connect(self._on_workspace_switched)

    def settings_drawer_saved_connect(self):
        self.settings_page.preferencesSaved.connect(self._sync_prefs_from_config)
        self.settings_page.preferencesSaved.connect(self._retry_ready_after_prefs)

    def command_bridge_bind(self):
        command_bridge.bind_commands(self)

    def handle_command_text(self, text: str, confirm_destructive: bool = False) -> bool:
        self._draft_save_timer.stop()
        sid_before = self.controller._session_id
        handled = command_bridge.handle_command_text(self, text, confirm_destructive)
        if self.controller._session_id == sid_before and not self.composer.input_text().strip():
            cached_draft = str(self.controller._draft_cache.get(sid_before, ("", 0))[0] or "")
            if cached_draft.strip():
                self._restoring_draft = True
                try:
                    self.composer.edit.setPlainText(cached_draft)
                finally:
                    self._restoring_draft = False
                self.composer.adjust_height()
        return handled

    # ------------------------------------------------------------------ layout & window chrome

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._sync_shell_frame_geometry()
        if self._edge_resizer is not None:
            self._edge_resizer.sync()
        self.apply_responsive()
        self._position_overlays()
        self.update_user_bubbles()
        if self._shadow_cache is not None:
            self._shadow_cache.invalidate()

    def paintEvent(self, event):
        super().paintEvent(event)
        if (not self.isMaximized() and not self.isFullScreen()
                and self._shadow_cache is not None and hasattr(self, "shell_card")):
            painter = QPainter(self)
            self._shadow_cache.draw(painter, QRect(self.shell_card.mapTo(self, QPoint(0, 0)), self.shell_card.size()))
            painter.end()

    def _repolish_widgets(self, widgets):
        for w in widgets:
            if w is not None and shiboken6.isValid(w):
                w.style().unpolish(w)
                w.style().polish(w)
                w.update()

    def _sync_shell_frame_geometry(self):
        if not hasattr(self, "shell_card") or self.shell_card is None:
            return
        maxed = self.isMaximized() or self.isFullScreen()
        m = 0 if maxed else SHELL_MARGIN
        self.shell_inset = m
        cur = self.outer_frame_lay.contentsMargins()
        if (cur.left(), cur.top(), cur.right(), cur.bottom()) != (m, m, m, m):
            self.outer_frame_lay.setContentsMargins(m, m, m, m)
        prop = self.shell_card.property("shellMaximized")
        if bool(prop) != bool(maxed):
            self.shell_card.setProperty("shellMaximized", bool(maxed))
            self._repolish_widgets([
                self.shell_card, self.sidebar, self.header, self.composer_axis,
                self.page_stack, self.settings_page, self.settings_page.body_host,
                *self.findChildren(QWidget, "k32TasksContent"),
            ])
        self.session_library.scrim_radius = 0.0 if maxed else 13.0
        self.session_library.reposition()
        self.session_library.update()
        if self._edge_resizer is not None:
            self._edge_resizer.sync()
        if self._shadow_cache is not None:
            self._shadow_cache.invalidate()
        self.update()

    def _sync_horizontal_margins(self):
        w = int(self.chat_primary.width()) or int(self.page_stack.width())
        if w <= 0:
            return
        narrow = self.width() < 980
        margin = max(22, (w - min(CONTENT_MAX_WIDTH, max(200, w - 44))) // 2)
        bottom_pad = 10 if narrow else 12
        pairs = (
            (self.scroll_content.layout(), (margin, 0, margin, 0)),
            (self.composer_axis.layout(), (margin, 8, margin, bottom_pad)),
            (self.decision_axis.layout(), (margin, 0, margin, 8)),
            (self.side_bottom_lay, (margin, 2, margin, 6)),
        )
        for lay, vals in pairs:
            cur = lay.contentsMargins()
            if (cur.left(), cur.top(), cur.right(), cur.bottom()) != vals:
                lay.setContentsMargins(*vals)
        col_top = 20 if narrow else 24
        cur_c = self.column_lay.contentsMargins()
        if (cur_c.left(), cur_c.top(), cur_c.right(), cur_c.bottom()) != (0, col_top, 0, 24):
            self.column_lay.setContentsMargins(0, col_top, 0, 24)
        if self.column_lay.spacing() != (11 if narrow else 14):
            self.column_lay.setSpacing(11 if narrow else 14)

    def apply_responsive(self):
        narrow = self.width() < 980
        self._sync_horizontal_margins()
        if self.fish is not None and shiboken6.isValid(self.fish):
            self.fish.set_compact(narrow)
        if hasattr(self, "side_question_ui"):
            self.side_question_ui.fit()
        if narrow:
            self.composer.hint_lab.setVisible(False)
            if self.width() < 700:
                self.composer.ctx_btn.setVisible(False)
            else:
                self.composer.ctx_btn._sync_visibility_tooltip()
        else:
            self.composer.hint_lab.setVisible(self.current_page == self.PAGE_CHAT)
            self.composer.ctx_btn._sync_visibility_tooltip()
        show_sidebar = (not narrow) if self._sidebar_override is None else self._sidebar_override
        self.sidebar.setVisible(show_sidebar)
        self._sync_horizontal_margins()
        self.update_user_bubbles()

    def update_user_bubbles(self):
        col_w = self.column.width() or max(400, self.main_page.width() - 48)
        for ub in list(self._user_bubbles):
            if shiboken6.isValid(ub):
                ub.fit_width(col_w)

    def _position_overlays(self):
        if not hasattr(self, "palette"):
            return
        bw = self.composer_holder.width()
        if bw <= 0:
            bw = min(CONTENT_MAX_WIDTH, max(400, self.body_host.width() - 60))
        x = max(0, (self.body_host.width() - bw) // 2)
        comp_top = self.composer.mapTo(self.body_host, QPoint(0, 0)).y()
        avail_total_h = max(118, comp_top - 18)
        self.palette.fit_height(avail_total_h)
        self.palette.setFixedWidth(bw)
        ph = min(avail_total_h, max(self.palette.sizeHint().height(), self.palette.layout().sizeHint().height()))
        self.palette.setGeometry(x, max(4, comp_top - ph - 10), bw, ph)
        self.session_library.reposition()
        if self.side_question_ui.placement() == "right":
            self.side_right_host.updateGeometry()

    def toggle_maximized(self):
        if self.isMaximized():
            self.showNormal()
        else:
            self.showMaximized()
        self.header.set_maximized(self.isMaximized())
        self._sync_shell_frame_geometry()

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() == QEvent.Type.WindowStateChange:
            self.header.set_maximized(self.isMaximized())
            self._sync_shell_frame_geometry()
            self._later(0, self._sync_shell_frame_geometry)

    def showEvent(self, event):
        super().showEvent(event)
        self._sync_shell_frame_geometry()
        self._position_overlays()
        self._sync_decision_visibility()
        if self._focus_target is not None:
            self._focus_timer.start()
        if not self._prewarm_scheduled:
            self._prewarm_scheduled = True
            self._prewarm_timer = QTimer(self)
            self._prewarm_timer.setSingleShot(True)
            self._prewarm_timer.setInterval(3500)
            self._prewarm_timer.timeout.connect(self._try_idle_prewarm_settings)
            self._prewarm_timer.start()

    def _try_idle_prewarm_settings(self):
        if self._closed_once or self.settings_page._built:
            return
        idle_for = time.monotonic() - self._last_input_ts
        assistant = self.controller._assistant
        ready_idle = (
            self.controller._ready and assistant is not None and assistant.available()
            and not self.controller.is_busy()
            and self.current_page == self.PAGE_CHAT and not self.composer.edit.hasFocus()
            and not self.session_library.isVisible() and idle_for >= 2.0
        )
        if ready_idle:
            self.settings_page.prewarm()
        elif self._prewarm_attempts < 2:
            self._prewarm_attempts += 1
            self._prewarm_timer.start(4000)

    def event(self, event):
        if event.type() == QEvent.Type.DevicePixelRatioChange:
            self._later(0, self._on_screen_metrics_changed)
        if event.type() == QEvent.Type.WindowActivate:
            if self._approval_active and self.approval_dock.deny_btn.isVisible():
                fw = self.focusWidget()
                if fw is not self.approval_dock.deny_btn and not self.approval_dock.isAncestorOf(fw):
                    self.approval_dock.deny_btn.setFocus(Qt.FocusReason.TabFocusReason)
            elif (self.question_dock._pending and not self.question_bar.isVisible()
                    and self.question_dock.defer_btn.isVisible()):
                fw = self.focusWidget()
                if fw is None or not self.question_dock.isAncestorOf(fw):
                    self.question_dock.defer_btn.setFocus(Qt.FocusReason.TabFocusReason)
            if self._focus_target is not None:
                self._focus_timer.start()
        return super().event(event)

    def eventFilter(self, obj, event):
        if self._focus_target is not None and obj is self._focus_target:
            etype = event.type()
            if etype == QEvent.Type.Destroy:
                self._clear_deferred_focus()
            elif etype in (QEvent.Type.Show, QEvent.Type.ShowToParent):
                self._focus_timer.start()
            elif etype == QEvent.Type.FocusIn and obj.hasFocus():
                self._clear_deferred_focus()
        if obj is self.scroll.viewport() and event.type() == QEvent.Type.Wheel:
            if event.angleDelta().y() < 0:
                self._follow_output = False
        if obj is getattr(self, "chat_primary", None) and event.type() == QEvent.Type.Resize:
            self._sync_horizontal_margins()
            self._position_overlays()
            self.update_user_bubbles()
        return super().eventFilter(obj, event)

    def _on_screen_metrics_changed(self):
        self.apply_responsive()
        for pv in self.findChildren(MarkdownTextView):
            if shiboken6.isValid(pv):
                pv._sync_height()
        for cb in self.findChildren(CodeBlockCard):
            if shiboken6.isValid(cb):
                cb._sync_height()
        if hasattr(self, "side_question_ui"):
            self.side_question_ui.fit()
        self.updateGeometry()
        if self._focus_target is not None:
            self._focus_timer.start()

    def toggle_sidebar(self):
        now = not self.sidebar.isVisible()
        self._sidebar_override = now
        self.sidebar.setVisible(now)
        self.right_col.updateGeometry()

    # ------------------------------------------------------------------ scroll discipline (P1)

    def _on_scroll_value_changed(self, value: int):
        if self._scroll_guard:
            return
        bar = self.scroll.verticalScrollBar()
        if bar.maximum() - value > 80:
            self._follow_output = False

    def _on_scroll_range_changed(self, _minimum: int, maximum: int):
        if self._follow_output and self.current_page == self.PAGE_CHAT and not self._mount_guard:
            self.scroll_bottom(force=False)

    def _set_scroll_value(self, value: int):
        bar = self.scroll.verticalScrollBar()
        self._scroll_guard = True
        try:
            bar.setValue(value)
        finally:
            self._scroll_guard = False

    def scroll_bottom(self, force: bool = False):
        if force:
            self._follow_output = True
        if force or self._follow_output:
            bar = self.scroll.verticalScrollBar()
            self._set_scroll_value(bar.maximum())
            if self._user_bubbles:
                ub = self._user_bubbles[-1]
                if shiboken6.isValid(ub):
                    top_in_vp = ub.mapTo(self.scroll.viewport(), QPoint(0, 0)).y()
                    if top_in_vp < 0:
                        doc_y = ub.mapTo(self.scroll_content, QPoint(0, 0)).y()
                        self._set_scroll_value(max(0, min(bar.maximum(), doc_y - 16)))

    def schedule_scroll(self, force: bool = False):
        if self._mount_guard:
            return
        if force:
            self._follow_output = True
        self._scroll_gen += 1
        gen = self._scroll_gen

        def apply_scroll():
            if gen != self._scroll_gen or self._mount_guard:
                return
            self.scroll_bottom(force=False)

        self._later(0, apply_scroll)

    def insert_item(self, w: QWidget):
        n = self.column_lay.count()
        if n > 0 and self.column_lay.itemAt(n - 1).spacerItem() is not None:
            self.column_lay.insertWidget(n - 1, w)
        else:
            self.column_lay.addWidget(w)

    def toast_msg(self, text: str, ms: int = 2400):
        self.toast.show_message(text, ms)

    # ------------------------------------------------------------------ pages

    def show_page(self, key: str, settings_tab: str | None = None):
        self._clear_deferred_focus()
        mapping = {self.PAGE_CHAT: 0, self.PAGE_TASKS: 1, self.PAGE_SETTINGS: 2}
        key = key if key in mapping else self.PAGE_CHAT
        prev_page_widget = self.page_stack.currentWidget()
        self.current_page = key
        self.page_stack.setCurrentIndex(mapping[key])
        self.sidebar.set_active_nav(key)
        if key == self.PAGE_CHAT:
            self.header.title.setText(self._chat_title)
            self.composer.hint_lab.setVisible(self.width() >= 980)
            self._sync_prefs_from_config()
            self._sync_decision_visibility()
        elif key == self.PAGE_SETTINGS:
            tab_map = {
                "model": "models", "models": "models", "exec": "exec", "memory": "memory",
                "fish": "fish", "advanced": "advanced", "drawer": "advanced", "skills": "skills",
            }
            target = tab_map.get(settings_tab or self.settings_page._category or "models", "models")
            self.settings_page.show_category(target)
            self.header.title.setText("助手设置")
            self.composer.hint_lab.setVisible(False)
        else:
            self._ensure_tasks_built()
            self.page_stack.setCurrentWidget(self.tasks_page)
            self.header.title.setText("任务记录")
            self.composer.hint_lab.setVisible(False)
            if self._task_log_drawer is not None and shiboken6.isValid(self._task_log_drawer):
                try:
                    self._task_log_drawer.refresh()
                    self._task_log_drawer.refresh_harness_records()
                except Exception:
                    log.info("任务记录刷新异常已忽略", exc_info=True)
        self.palette.hide()
        self._position_overlays()
        if (prev_page_widget is not None and prev_page_widget is not self.page_stack.currentWidget()
                and not self.reduced_motion):
            motion.fade_in(self.page_stack.currentWidget())

    def back_to_conversation(self):
        self.show_page(self.PAGE_CHAT)

    def open_settings(self):
        self.show_page(self.PAGE_SETTINGS, settings_tab="models")

    def open_task_log(self):
        self.show_page(self.PAGE_TASKS)

    def _ensure_tasks_built(self):
        if self._tasks_built:
            return
        from ..task_log import TaskLogDrawer

        lay = self.tasks_page_lay
        back_row = QHBoxLayout()
        back_row.setContentsMargins(28, 12, 28, 0)
        back_btn = QPushButton("‹ 返回对话")
        back_btn.setObjectName("outlineBtn")
        back_btn.setAutoDefault(False)
        back_btn.clicked.connect(lambda: self.show_page(self.PAGE_CHAT))
        back_row.addWidget(back_btn, 0)
        back_row.addStretch(1)
        lay.addLayout(back_row)

        scroll = QScrollArea(self.tasks_page)
        scroll.setObjectName("k32TaskRecordsScroll")
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        content = QWidget()
        content.setObjectName("k32TasksContent")
        content.setStyleSheet(f"QWidget#k32TasksContent {{ background: {C['surface']}; }}")
        content_lay = QVBoxLayout(content)
        content_lay.setContentsMargins(28, 8, 28, 16)
        content_lay.setSpacing(0)

        drawer = TaskLogDrawer(
            self.config, content,
            jobs_provider=lambda: [],
            stop_job=lambda _jid: self.controller.stop_turn(),
            unconfirmed_provider=lambda: [],
            resolve_job=None,
            records_provider=self._records_provider,
            records_mode=lambda: hrecords.records_mode(self.config),
        )
        drawer.setStyleSheet(prod_theme.stylesheet(self.config))
        content_lay.addWidget(drawer, 1)
        scroll.setWidget(content)
        lay.addWidget(scroll, 1)
        hrecords.observe_schedule_receipts(drawer, self.config)
        self._task_log_drawer = drawer
        self.task_log_drawer = drawer
        self._tasks_built = True

    def _records_provider(self):
        sid_snapshot = self.controller._session_id

        def load(focus, previous, cancel, watch):
            assistant = self.controller.acquire_assistant_for_records(cancel)
            return hrecords.read(assistant, sid_snapshot, focus, previous, cancel, watch)

        return load

    # ------------------------------------------------------------------ chat layout & turns

    def _reset_chat_layout(self, to_empty: bool):
        self._mount_guard = True
        try:
            clear_layout(self.column_lay)
            self._turn_blocks.clear()
            self._turn_order.clear()
            self._optimistic_blocks.clear()
            self._user_bubbles.clear()
            self.fish = None
            self._current_tools_all = ()
            self.empty_widget = None
            if to_empty:
                ws = self.controller.refresh_workspace_labels()
                self.empty_widget = EmptyState(ws, self.column)
                self.empty_widget.starterTriggered.connect(self._on_starter)
                self.empty_widget.inspectChangesRequested.connect(self._on_inspect_changes)
                self.column_lay.addWidget(self.empty_widget, 1)
                self._refresh_workspace_facts()
            else:
                self.column_lay.addStretch(1)
        finally:
            self._mount_guard = False
        self.column.updateGeometry()
        self.header.live_btn.setVisible(False)
        self._sync_decision_visibility()

    def _ensure_turns_layout(self):
        if self.empty_widget is not None:
            self._reset_chat_layout(to_empty=False)
            return
        if self.column_lay.count() == 0:
            self.column_lay.addStretch(1)
        elif self.column_lay.count() == 1 and self.column_lay.itemAt(0).spacerItem() is None:
            self.column_lay.addStretch(1)

    def _append_user_bubble(self, text: str, animate: bool = False) -> UserBubble:
        ub = UserBubble(text, self.column)
        self.insert_item(ub)
        self._user_bubbles.append(ub)
        self.update_user_bubbles()
        if animate and not self.reduced_motion:
            motion.fade_in(ub)
        return ub

    def _make_turn_block(self, prompt: str, model_label: str, running: bool) -> TurnBlock:
        tb = TurnBlock(
            prompt=prompt, model_label=model_label, running=running,
            reduced_motion=self.reduced_motion, parent=self.column,
        )
        tb.retryRequested.connect(self._on_retry_prompt)
        tb.readFullOutputRequested.connect(self._on_read_tool_output)
        tb.openModelSettingsRequested.connect(lambda: self.show_page(self.PAGE_SETTINGS, settings_tab="models"))
        return tb

    def _on_turn_started(self, sid: str, turn, prompt: str, model_id: str):
        if sid != self.controller._session_id or self._closed_once:
            return
        self.show_page(self.PAGE_CHAT) if self.current_page != self.PAGE_CHAT else None
        bound_optimistic = None
        for item in list(self._optimistic_blocks):
            op_prompt, ub, tb = item
            if op_prompt == prompt and shiboken6.isValid(tb):
                self._optimistic_blocks.remove(item)
                self._turn_blocks[turn] = tb
                self._turn_order.append(turn)
                tb.set_model_label(model_id or self.controller._active_model_id)
                tb.set_status("已提交到 Harness，正在执行…", running=True)
                bound_optimistic = tb
                break
            elif shiboken6.isValid(tb):
                tb.hide()
                tb.deleteLater()
        if model_id and self.composer.model_btn.text() in ("", "选择模型"):
            self._on_model_label(model_id)
        if bound_optimistic is None:
            self._ensure_turns_layout()
            self._append_user_bubble(prompt, animate=True)
            tb = self._make_turn_block(prompt, model_id or self.controller._active_model_id, True)
            self.insert_item(tb)
            self._turn_blocks[turn] = tb
            self._turn_order.append(turn)
        if (not self._chat_title or self._chat_title in ("新对话", "未命名会话")) and prompt.strip():
            self._chat_title = prompt.strip().splitlines()[0][:32]
            if self.current_page == self.PAGE_CHAT:
                self.header.title.setText(self._chat_title)
        self.composer.set_running(True)
        self.schedule_scroll(force=self._follow_output)

    def _on_turn_view_updated(self, turn, view):
        if self._closed_once:
            return
        meta = self.controller._turn_metas.get(turn)
        if meta is not None and meta.session_id != self.controller._session_id:
            return
        if self.current_page != self.PAGE_CHAT and self.empty_widget is not None:
            return
        tb = self._turn_blocks.get(turn)
        if tb is None or not shiboken6.isValid(tb):
            self._ensure_turns_layout()
            prompt = getattr(meta, "prompt", "") or ""
            if prompt:
                self._append_user_bubble(prompt)
            model = getattr(meta, "model_id", "") or self.controller._active_model_id
            tb = self._make_turn_block(prompt, model, True)
            self.insert_item(tb)
            self._turn_blocks[turn] = tb
            self._turn_order.append(turn)
        self._current_tools_all = tuple(getattr(view, "tools_all", ()) or getattr(view, "tools", ()) or ())
        term = str(getattr(view, "terminal_state", "") or "")
        override = ""
        if term in ("completed", "delivered_unverified"):
            running_children = sum(1 for r in self.controller._child_rows if r.status in tt.LIVE_STATUSES)
            if running_children > 0:
                base = pres.terminal_status_text(
                    term, str(getattr(view, "summary", "") or ""),
                    str(getattr(view, "verification_status", "") or ""),
                )
                extra = f"{running_children} 个子任务仍在后台运行"
                override = f"{base} · {extra}" if base else extra
        tb.apply_view(view, terminal_override=override, workspace=self.controller.refresh_workspace_labels())
        self.schedule_scroll(force=False)

    def _on_turn_finished(self, turn, sid: str, term_state: str):
        self.composer.set_running(self.controller.is_busy())
        if sid != self.controller._session_id:
            return
        self._clear_deferred_focus()
        self._clear_transient_notice()
        self._approval_req_id = ""
        self._approval_active = False
        self._approval_submitting = False
        if not self._approval_receipt_ok:
            self.approval_dock.reset()
        self._question_obj = None
        self._question_id = ""
        self.question_dock.reset()
        self.question_bar.hide()
        if self._approval_receipt_ok:
            self.approval_dock.show_receipt(self.approval_dock.receipt_lab.text(), True)
        self._sync_decision_visibility()
        tb = self._turn_blocks.get(turn)
        if tb is not None and shiboken6.isValid(tb):
            lv = self.controller._last_view_for_turn.get(turn)
            if lv is not None:
                self._on_turn_view_updated(turn, lv)
        self.composer.ctx_btn.set_compact_enabled(not self.controller.is_busy())
        self.schedule_scroll(force=False)

    def _on_submit_failed(self, prompt: str, err_text: str, files=(), restore_text=None):
        short = str(err_text or "提交失败").splitlines()[0][:160]
        for item in list(self._optimistic_blocks):
            op_prompt, _ub, tb = item
            if op_prompt == prompt and shiboken6.isValid(tb):
                self._optimistic_blocks.remove(item)
                tb.set_status(f"未能发送：{short}", running=False, failed=True)
        target_text = str(prompt or "") if restore_text is None else str(restore_text or "")
        if target_text and not self.composer.input_text().strip():
            self.set_input_text(target_text)
        if files:
            self.composer.restore_attachments(files)
        self.composer.adjust_height()
        self.composer.set_running(self.controller.is_busy())
        self._show_notice(f"未能发送：{short}", True)

    def _on_retry_prompt(self, prompt: str):
        prompt = str(prompt or "").strip()
        if not prompt:
            return
        if self.controller.is_busy():
            self._show_notice("这一轮还在运行，结束后再重新生成", True)
            return
        self.show_page(self.PAGE_CHAT)
        self.controller.send_user_message(prompt, [])
        self.schedule_scroll(force=True)

    def _on_read_tool_output(self, row_widget, digest: str):
        try:
            client = self.controller.live_client()
        except Exception:
            client = None
        if client is None or not digest:
            if shiboken6.isValid(row_widget):
                row_widget.set_full_output("", "引擎连接未就绪")
            return

        def ok(text):
            if shiboken6.isValid(row_widget):
                row_widget.set_full_output(str(text or ""))

        def err(exc):
            if shiboken6.isValid(row_widget):
                row_widget.set_full_output("", str(exc).splitlines()[0][:160])

        self.controller.submit_work(lambda: client.read_blob_text(digest), on_ok=ok, on_err=err)

    # ------------------------------------------------------------------ sending, input, drafts

    def on_send(self):
        from .backend import IMAGE_ONLY_PROMPT

        raw = self.composer.input_text()
        text = raw.strip()
        files = list(self.composer.attachment_paths)
        if not text and not files:
            self._show_notice("先输入一个任务或问题", False)
            return
        if text and self.commands.parse(raw).is_command:
            self.handle_command_text(raw)
            return
        if not self.controller._ready:
            self._pending_send_on_ready = True
            self._pending_send_sid = self.controller._session_id
            self._show_notice("执行引擎正在重连，就绪后将自动发送这条输入", True)
            self._retry_ready_after_prefs()
            return
        send_text = text or IMAGE_ONLY_PROMPT
        status = self.controller.send_user_message(send_text, files, restore_text=text)
        if status == "started":
            self.show_page(self.PAGE_CHAT) if self.current_page != self.PAGE_CHAT else None
            self._ensure_turns_layout()
            ub = self._append_user_bubble(send_text, animate=True)
            tb = self._make_turn_block(send_text, self.controller._active_model_id, True)
            tb.set_status("正在准备上下文并提交…", running=True)
            self.insert_item(tb)
            self._optimistic_blocks.append((send_text, ub, tb))
            self._draft_save_timer.stop()
            self._restoring_draft = True
            try:
                self.composer.edit.clear()
            finally:
                self._restoring_draft = False
            self.composer.clear_attachments()
            self.composer.adjust_height()
            self.controller.save_draft("", 0)
            self._palette_muted_for = ""
            self.schedule_scroll(force=True)
        elif status == "queued":
            self._draft_save_timer.stop()
            self._restoring_draft = True
            try:
                self.composer.edit.clear()
            finally:
                self._restoring_draft = False
            self.composer.clear_attachments()
            self.composer.adjust_height()
            self.controller.save_draft("", 0)
            self._palette_muted_for = ""

    def send_message(self):
        self.on_send()

    def on_steer(self):
        """Ctrl+Enter 插话入口：命令分流与 on_send 同源，只有纯文本走显式插话。"""
        raw = self.composer.input_text()
        text = raw.strip()
        files = list(self.composer.attachment_paths)
        if not text and not files:
            self._show_notice("先输入一句要插进当前回合的话", False)
            return
        if text and self.commands.parse(raw).is_command:
            self.handle_command_text(raw)
            return
        self.controller.steer_user_message(text, files)

    def _on_steer_result(self, ok: bool, message: str, submitted_text: str = ""):
        # 异步回执到达时用户可能已经又输入了新草稿：只有输入框仍是本次提交原文才清空。
        if ok and self.composer.input_text().strip() == str(submitted_text or "").strip():
            self._draft_save_timer.stop()
            self._restoring_draft = True
            try:
                self.composer.edit.clear()
            finally:
                self._restoring_draft = False
            self.composer.adjust_height()
            self.controller.save_draft("", 0)
            self._show_notice(message, False)
        else:
            self._show_notice(message, not ok)

    def stop_message(self):
        self.controller.stop_turn()

    def controller_stop(self):
        self.controller.stop_turn()

    def set_input_text(self, text: str):
        self.composer.edit.setPlainText(str(text or ""))
        self.composer.adjust_height()

    def input_text(self) -> str:
        return self.composer.edit.toPlainText()

    def state_text(self) -> str:
        return self.composer.notice_lab.text()

    def current_session_id(self) -> str:
        return self.controller._session_id

    def _current_session_id(self) -> str:
        return self.current_session_id()

    def _config_link(self):
        from ..harness_config import HarnessConfigLink

        return HarnessConfigLink(
            connect=lambda: self.controller.live_client(),
            session_id=self.controller._session_id,
            current_client=lambda: self.controller.live_client(),
        )

    def _on_editor_changed(self):
        self._last_input_ts = time.monotonic()
        if not self._restoring_draft and self.current_page == self.PAGE_CHAT:
            self._draft_autosave_sid = self.controller._session_id
            self._draft_save_timer.start()
        txt = self.composer.input_text()
        if txt == self._palette_muted_for:
            self.palette.hide()
            return
        self._palette_muted_for = ""
        if txt.startswith(("/", "／")) and " " not in txt and "\n" not in txt and len(txt) < 32:
            self.palette.filter_query(txt)
            if self.palette.filtered:
                self.palette.setVisible(True)
                self._position_overlays()
            else:
                self.palette.hide()
        else:
            self.palette.hide()

    def _autosave_draft_now(self):
        sid_now = self.controller._session_id
        target_sid = self._draft_autosave_sid
        if (target_sid and target_sid == sid_now and self.current_page == self.PAGE_CHAT
                and not self._restoring_draft and not self._closed_once):
            self.controller.save_draft(
                self.composer.input_text(), self.composer.edit.textCursor().position(),
                session_id=target_sid)

    def _save_draft_sync(self):
        try:
            sid = self.controller._session_id
            text = self.composer.input_text()
            store = draft_store_for(self.config, sid)
            if text.strip():
                store.write(text, cursor_pos=self.composer.edit.textCursor().position())
            else:
                store.clear()
        except Exception:
            log.info("关窗前草稿同步保存失败已忽略", exc_info=True)

    def _new_session_action(self):
        self._draft_save_timer.stop()
        ok = self.controller.new_session(
            self.composer.input_text(), self.composer.edit.textCursor().position())
        if ok:
            self._restoring_draft = True
            try:
                self.composer.edit.clear()
            finally:
                self._restoring_draft = False
            self.composer.clear_attachments()
            self.composer.adjust_height()
            self.composer.set_queue_count(0)
            self.show_page(self.PAGE_CHAT)
            self.composer.edit.setFocus()
        return ok

    def _new_session_command_text(self) -> str:
        if self.controller.is_busy():
            return "这一轮还在运行，结束或停止后再新建对话"
        self._new_session_action()
        return "已新建会话（旧会话保留在会话库）"

    def select_session(self, session_id: str) -> bool:
        sid = str(session_id or "").strip()
        if not sid:
            return False
        if sid == self.controller._session_id:
            self.show_page(self.PAGE_CHAT)
            self.show()
            self.raise_()
            return True
        return self.controller.switch_session(
            sid, self.composer.input_text(), self.composer.edit.textCursor().position()) is True

    def _on_sidebar_session_selected(self, sid: str):
        if sid == self.controller._session_id:
            self.show_page(self.PAGE_CHAT)
            return
        self.select_session(sid)

    def _on_library_session_chosen(self, sid: str, message_id: str = ""):
        if not sid:
            return
        if sid == self.controller._session_id and not message_id:
            self.show_page(self.PAGE_CHAT)
            self.composer.edit.setFocus()
            return
        switched = self.controller.switch_session(
            sid, self.composer.input_text(), self.composer.edit.textCursor().position(),
            message_id=message_id)
        if switched:
            self.show_page(self.PAGE_CHAT)
        else:
            self._show_notice("当前回合仍在运行或会话读取未启动，稍后再切换", True)

    def _on_library_closed(self):
        self._later(0, self._restore_library_focus)

    def _restore_library_focus(self):
        if self._closed_once or not shiboken6.isValid(self):
            return
        w = getattr(self.session_library, "_return_focus", None)
        try:
            if w is not None and shiboken6.isValid(w) and not self.session_library.isVisible() and w.isVisible() and w.isEnabled():
                w.setFocus(Qt.FocusReason.OtherFocusReason)
                if QApplication.focusWidget() is w or self.focusWidget() is w:
                    return
        except RuntimeError:
            pass
        self.composer.edit.setFocus()

    def open_library(self):
        self.session_library.open_library()

    def _on_session_switched(self, sid: str, title: str, turns: tuple, draft_text: str, cursor_pos: int):
        if sid != self.controller._session_id:
            return
        self._clear_deferred_focus()
        self._draft_save_timer.stop()
        self._approval_req_id = ""
        self._approval_active = False
        self._approval_submitting = False
        self._approval_receipt_ok = False
        self._approval_receipt_hold_timer.stop()
        self.approval_dock.reset()
        self._question_obj = None
        self._question_id = ""
        self.question_dock.reset()
        self.question_bar.hide()
        self.confirm_strip.reset()
        self.composer.ctx_btn.set_snapshot(ContextSnapshot(), animate=False)

        self._chat_title = str(title or "未命名会话")
        self.header.title.setText(self._chat_title)
        self.sidebar.select(sid)

        if not turns:
            self._reset_chat_layout(to_empty=True)
        else:
            self._reset_chat_layout(to_empty=False)
            ws = self.controller.refresh_workspace_labels()
            self._mount_guard = True
            try:
                for idx, t in enumerate(turns):
                    utext = str(getattr(t, "user_text", "") or "")
                    if utext:
                        self._append_user_bubble(utext)
                    atext = str(getattr(t, "assistant_text", "") or "")
                    tools_t = getattr(t, "tools", ()) or ()
                    ts = str(getattr(t, "terminal_state", "") or "")
                    if atext or tools_t or ts:
                        tb = self._make_turn_block(utext, self.controller._active_model_id, False)
                        self.insert_item(tb)
                        tb.set_status(
                            pres.terminal_status_text(ts, "", str(getattr(t, "verification_status", "") or "")),
                            running=False, failed=(ts == "failed"), stopped=(ts == "cancelled"),
                        )
                        tb.set_body(atext, final=True)
                        adapters = pres.history_tool_adapters(
                            tools_t, getattr(t, "tool_durations", ()), ts)
                        tb.set_tools(adapters, len(adapters), workspace=ws)
                        tb.set_reasoning(str(getattr(t, "reasoning", "") or ""))
                        self._turn_order.append(f"history-{idx}")
                self._mount_history_fish(turns[-1], ws)
            finally:
                self._mount_guard = False

        self._restoring_draft = True
        try:
            self.composer.edit.setPlainText(str(draft_text or ""))
            if draft_text:
                cur = self.composer.edit.textCursor()
                cur.setPosition(max(0, min(int(cursor_pos), len(str(draft_text)))))
                self.composer.edit.setTextCursor(cur)
        finally:
            self._restoring_draft = False
        self.composer.adjust_height()
        self.composer.set_running(self.controller.is_busy())
        self.composer.ctx_btn.set_compact_enabled(not self.controller.is_busy())
        self._sync_plan_chip()
        self.show_page(self.PAGE_CHAT)
        self.composer.edit.setFocus()
        self._later(0, lambda: self.scroll_bottom(force=True))

    def _mount_history_fish(self, last_turn, ws: str):
        tools = pres.history_tool_adapters(
            getattr(last_turn, "tools", ()), getattr(last_turn, "tool_durations", ()),
            getattr(last_turn, "terminal_state", ""))
        folded = tt.fold(tools, parent_terminal=bool(getattr(last_turn, "terminal_state", "")))
        if folded:
            self._render_fish_rows(folded)

    def _sync_prefs_from_config(self):
        self.composer.set_send_mode(self.controller.set_send_shortcut_from_config())

    def _retry_ready_after_prefs(self):
        if not self.controller._ready and not self.controller._starting and not self.controller._closed:
            self.controller.ensure_ready()

    def _sync_plan_chip(self):
        try:
            st = plan_mode_mod.state_of(self.config, self.controller._session_id)
            active = st not in (plan_mode_mod.STATE_OFF, plan_mode_mod.STATE_UNREADABLE)
        except Exception:
            active = False
        self.composer.ctx_btn.set_plan_mode(active)

    def _on_starter(self, key: str):
        prompt = self.STARTER_PROMPTS.get(key, "")
        if not prompt:
            return
        if not self.controller._ready:
            self._show_notice("执行引擎尚未就绪，暂不能发起任务", True)
            return
        if self.controller.is_busy():
            self.set_input_text(prompt)
            self.composer.edit.setFocus()
            return
        self.composer.edit.setPlainText(prompt)
        self.composer.adjust_height()
        self.on_send()

    def _on_inspect_changes(self):
        self.composer.edit.setPlainText(
            "查看当前工作区的未提交改动，汇总改动重点与潜在风险；先只读检查，不要修改文件。")
        self.composer.adjust_height()
        self.composer.edit.setFocus()

    def _refresh_workspace_facts(self):
        ws = self.controller.refresh_workspace_labels()
        if not ws or self._closed_once:
            return

        def work():
            branch = ""
            dirty = None
            try:
                flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
                r = subprocess.run(
                    ["git", "-C", ws, "branch", "--show-current"],
                    capture_output=True, text=True, encoding="utf-8", errors="replace",
                    timeout=5, creationflags=flags)
                if r.returncode == 0:
                    branch = (r.stdout or "").strip()
                r2 = subprocess.run(
                    ["git", "-C", ws, "status", "--porcelain", "--untracked-files=normal"],
                    capture_output=True, text=True, encoding="utf-8", errors="replace",
                    timeout=8, creationflags=flags)
                if r2.returncode == 0:
                    dirty = len([ln for ln in (r2.stdout or "").splitlines() if ln.strip()])
            except Exception:
                pass
            return ws, branch, dirty

        def ok(res):
            ws_now, branch, dirty = res
            if ws_now != self.controller.refresh_workspace_labels():
                return
            if self.empty_widget is not None and shiboken6.isValid(self.empty_widget):
                ready = self.controller._ready
                self.empty_widget.set_context_status(
                    workspace=ws_now, branch=branch, ready=ready,
                    status_text="工作区就绪" if ready else "引擎连接中…", dirty_count=dirty)

        self.controller.submit_work(work, on_ok=ok, on_err=None)

    # ------------------------------------------------------------------ sessions & sidebar & library

    def _on_sessions_changed(self, metas):
        self._sessions_cache = tuple(metas or ())
        self._refresh_session_views()
        self._refresh_workspace_choices()

    def _on_draft_flags_changed(self, flags):
        self._draft_flags = dict(flags or {})
        self._refresh_session_views()

    def _refresh_session_views(self):
        items = []
        for m in self._sessions_cache:
            sid = str(getattr(m, "session_id", "") or "")
            if not sid:
                continue
            title = str(getattr(m, "title", "") or "") or "未命名会话"
            t = pres.format_session_time(str(getattr(m, "updated_at", "") or ""))
            parts = []
            if t:
                parts.append(t)
            items.append((sid, title, " · ".join(parts) or "最近使用", str(getattr(m, "workspace", "") or "")))
        self.sidebar.set_sessions(items, self.controller._session_id, self._draft_flags)
        rows = []
        for sid, title, meta, ws in items:
            rows.append({
                "session_id": sid,
                "title": title,
                "snippet": "",
                "meta": meta,
                "workspace": ws,
                "has_draft": bool(self._draft_flags.get(sid)),
            })
        self.session_library.set_rows(rows)

    def _refresh_workspace_choices(self):
        ws_items = []
        cur = self.controller.refresh_workspace_labels()
        if cur:
            ws_items.append((Path(cur).name or cur, cur))
        for m in self._sessions_cache:
            ws = str(getattr(m, "workspace", "") or "").strip()
            if ws:
                ws_items.append((Path(ws).name or ws, ws))
        self.header.set_workspaces(ws_items)

    def _on_library_query_changed(self, q: str):
        q = str(q or "").strip()
        self._search_debounce.stop()
        if not q:
            self.session_library.set_searching("")
            return
        self.session_library.set_searching(q)
        self._search_debounce.start()

    def _run_library_search(self):
        if not self.session_library.isVisible():
            return
        q = self.session_library.search.text().strip()
        if q:
            self.controller.search_full_text(q)

    def _on_search_results(self, query: str, rows: list):
        self.session_library.apply_search_hits(query, rows)

    def _on_search_failed(self, query: str, err_text: str):
        if self.session_library.isVisible() and self.session_library.search.text().strip() == str(query or "").strip():
            self.session_library.count_lab.setText(
                f"{len(self.session_library._filtered)} 条 · 正文检索未完成（已显示标题匹配）")

    # ------------------------------------------------------------------ model, permission, workspace

    def _set_state(self, text: str, *, kind: str = "", tooltip: str = "") -> None:
        warn = str(kind or "").lower() in ("warn", "warning", "error", "fail", "failed")
        self._show_notice(str(text or ""), warn)
        if tooltip and shiboken6.isValid(self.composer.notice_lab):
            self.composer.notice_lab.setToolTip(str(tooltip))
        self._sync_model_pill()

    def refresh_status(self) -> None:
        try:
            settings = self.config.chat_settings()
            active_model = str(getattr(getattr(settings, "active_config", None), "model", "") or "")
            if active_model:
                self.controller._active_model_id = active_model
        except Exception:
            pass
        self._sync_model_pill()
        self._refresh_image_pick_gate()

    def _compute_effort_label(self) -> str:
        from .. import command_center
        from .. import harness_session as hsm
        from .. import model_caps
        from .. import model_switcher as ms_mod

        try:
            protocol = command_center.current_model_protocol(self)
            if ms_mod.reasoning_effort_protocol_state(protocol) != "supported":
                return ""
            facts = hsm.model_capability_declaration(self.config)
            model_id = str(self.model_name or self.controller._active_model_id or self._model_name or "")
            mode = model_caps.thinking_mode(facts, model_id, provider="")
            if mode != "effort":
                return ""
            efforts = list(model_caps.effective_efforts(facts, model_id, provider=""))
            configured = self.config.get(hsm.REASONING_EFFORT_CONFIG_KEY, "")
            level = ms_mod.current_effort_level(facts, configured, model_id, provider="", efforts=efforts,
                                               protocol=protocol)
            return model_caps.effort_label(level) if level else ""
        except Exception:
            return ""

    def _sync_model_pill(self) -> None:
        if not hasattr(self, "composer"):
            return
        from .. import model_switcher as ms_mod
        from .. import workspace_menu as wm_mod

        model = str(self.controller._active_model_id or self.model_name or self._model_name or "").strip()
        if not model:
            try:
                active = self.config.chat_settings().active_config
                model = str(getattr(active, "model", "") or "").strip()
            except Exception:
                model = ""
        self.model_name = model
        self._model_name = model
        self._model_status_text = model
        self._reasoning_effort_label = self._compute_effort_label()
        _configured, display, accessible = wm_mod.model_pill_display(self, fallback="")
        btn = self.composer.model_btn
        btn.setMaximumWidth(ms_mod.MODEL_PILL_MAX_WIDTH)
        limit = ms_mod.MODEL_PILL_MAX_WIDTH - 8
        fm = btn.fontMetrics()
        shown = display if fm.horizontalAdvance(display) <= limit else fm.elidedText(
            display, Qt.TextElideMode.ElideMiddle, limit)
        btn.setText(shown if model else "选择模型")
        btn.setToolTip(accessible if model else "选择当前会话使用的模型")
        btn.setAccessibleName(accessible if model else "选择模型")

    def _refresh_image_pick_gate(self):
        if not hasattr(self, "composer"):
            return None
        from .. import harness_attachments as attach_mod

        self.composer.config = self.config
        gate = attach_mod.publish_image_pick_gate(self.config, self.composer.attach_btn)
        self.composer.image_gate = gate
        return gate

    def _on_model_config_saved(self) -> None:
        self.settings_page.invalidate_config_link()
        self.refresh_status()
        if not self.controller._ready:
            self._show_notice("模型配置已保存，正在释放配置服务并重连真实引擎…", False)
            self.controller.ensure_ready()
        else:
            self.controller.refresh_model_catalog()

    def _on_settings_effort_changed(self, _level: str = "") -> None:
        # ModelFactsEditor.choose_effort 已写 chat_reasoning_effort；这里只刷新药丸与标签，绝不重复写盘。
        self._reasoning_effort_label = self._compute_effort_label()
        self._sync_model_pill()

    def _on_model_label(self, text: str):
        self.model_name = str(text or "").strip()
        self._model_name = self.model_name
        self._sync_model_pill()
        for tb in self._turn_blocks.values():
            if shiboken6.isValid(tb) and not tb.model_label:
                tb.set_model_label(self.model_name)

    def _on_catalog_changed(self, catalog):
        self.refresh_composer_model_label()

    def refresh_composer_model_label(self):
        if self.controller._active_model_id:
            self.model_name = self.controller._active_model_id
            self._model_name = self.model_name
        self._sync_model_pill()

    def open_model_menu(self):
        from .. import model_switcher

        if self._model_menu is not None and shiboken6.isValid(self._model_menu):
            self._model_menu.close()
        menu = QMenu(self)
        menu.setObjectName("assistant-model-menu")
        menu.setAccessibleName("选择模型与思考档位")
        menu.setToolTipsVisible(True)
        model_switcher.populate(self, menu)
        # Windows QMenu 对 separator=True 的 addSection 只画分隔线不画字；转成非 separator 文本项让段头真实可见。
        for act in menu.actions():
            if act.isSeparator() and str(act.text() or "").strip():
                act.setSeparator(False)
                act.setEnabled(False)
        menu.addSeparator()
        settings_act = menu.addAction("模型与连接设置…")
        settings_act.triggered.connect(lambda: self.show_page(self.PAGE_SETTINGS, settings_tab="models"))
        self._model_menu = menu
        self._reasoning_effort_label = self._compute_effort_label()
        self._sync_model_pill()
        pos = self.composer.model_btn.mapToGlobal(self.composer.model_btn.rect().topLeft())
        menu.popup(pos - QPoint(0, menu.sizeHint().height()))

    def _on_permission_chosen(self, tier_key: str):
        from .. import harness_session as hsm
        from ..mode_chip import MODE_COMBINATIONS, mode_confirm_text, mode_needs_confirm

        key = str(tier_key or "")
        if key not in hsm.EXEC_TIERS:
            self._show_notice(f"不认识的执行档：{key}，未修改", True)
            return
        pair_approval = dict(MODE_COMBINATIONS).get(key, hsm.approval_mode(self.config))
        current_tier = hsm.exec_tier(self.config)
        label = hsm.EXEC_TIER_LABELS.get(key, key)
        if key == current_tier and pair_approval == hsm.approval_mode(self.config):
            self._show_notice(f"已经是这一档（{label}），没有改动任何设置", False)
            return
        if not mode_needs_confirm(key):
            self.controller.set_execution_tier(key)
            return
        if not self.confirm_strip.isHidden():
            self._show_notice("请先处理当前待确认的提示，再切换权限", True)
            return

        def apply_tier(tier=key):
            self.controller.set_execution_tier(tier)

        def cancel_perm():
            self._sync_decision_visibility()
            self._show_notice("已取消切换权限，保持当前档位不变", False)
            self.header.perm_btn.setFocus(Qt.FocusReason.TabFocusReason)

        self.confirm_strip.present(
            mode_confirm_text(key), apply_tier,
            confirm_text=f"改成「{label}」", on_cancel=cancel_perm,
        )
        self._sync_decision_visibility()

    def _on_exec_tier_changed(self, tier_key: str):
        self.header.set_permission(str(tier_key or ""))

    def _on_workspace_chosen_path(self, path: str):
        if path:
            self.switch_to_workspace(path)

    def open_workspace_dialog(self) -> str:
        from PySide6.QtWidgets import QFileDialog

        start = self.controller.refresh_workspace_labels() or str(Path.home())
        folder = QFileDialog.getExistingDirectory(self, "选择工作区文件夹", start)
        if folder:
            self.switch_to_workspace(folder)
        return str(folder or "")

    def switch_to_workspace(self, folder: str):
        if self.controller.is_busy():
            self._show_notice("当前回合还在运行，结束或停止后再切换工作区", True)
            return
        self._save_draft_sync()
        self.controller.switch_workspace(folder)

    def _on_workspace_switched(self, ok: bool, info: str):
        self._refresh_workspace_choices()
        if ok:
            self.header.set_workspace(info)
            self.composer.dialog_start_dir = info or str(Path.home())
            self._reset_chat_layout(to_empty=True)

    # ------------------------------------------------------------------ context & plan

    def _on_context_composition(self, comp):
        if comp is None:
            self.composer.ctx_btn.set_snapshot(ContextSnapshot(), animate=False)
            return
        snap = ContextSnapshot(
            window=getattr(comp, "window", None),
            system=getattr(comp, "system", None),
            tools=getattr(comp, "tools", None),
            history=getattr(comp, "history", None),
            tail=getattr(comp, "tail", None),
            estimated=bool(getattr(comp, "estimated", False)),
            remaining=getattr(comp, "remaining", None),
            cumulative_tokens=0,
        )
        self.composer.ctx_btn.set_snapshot(snap, animate=not self.reduced_motion)

    # ------------------------------------------------------------------ fish / child tasks

    def _on_fish_members(self, rows):
        rows = tuple(rows or ())
        if not rows:
            if self.fish is not None and shiboken6.isValid(self.fish):
                self.column_lay.removeWidget(self.fish)
                self.fish.hide()
                self.fish.setParent(None)
                self.fish.deleteLater()
            self.fish = None
            self.header.live_btn.setVisible(False)
            self.column.updateGeometry()
            return
        self._ensure_turns_layout()
        self._render_fish_rows(rows)

    def _render_fish_rows(self, rows):
        from .widgets import FishMemberRow

        batch_map = self.controller.batch_spawn_objectives(self._current_tools_all)
        built_specs = []
        for idx, child in enumerate(rows):
            view = pres.fish_row_view(
                child, idx,
                objective=pres.child_objective_from_tools(
                    self._current_tools_all, child, batch_map=batch_map))
            built_specs.append((view["member_id"] or f"row-{idx}", view))

        def apply_row(cur, v):
            kwargs = {k: v[k] for k in (
                "name", "task", "state", "progress", "action", "model",
                "meta_text", "backend_status", "stoppable", "detail_line")}
            if cur is None:
                cur = FishMemberRow(
                    kwargs["name"], kwargs["task"], v["role"], kwargs["state"], kwargs["progress"],
                    kwargs["action"], v["log"], model=kwargs["model"], expanded=False,
                    member_id=v["member_id"], role_kind=v["role_kind"], meta_text=kwargs["meta_text"],
                    backend_status=kwargs["backend_status"], stoppable=kwargs["stoppable"],
                    detail_line=kwargs["detail_line"],
                )
            else:
                cur.update_from(**kwargs)
            return cur

        if self.fish is None or not shiboken6.isValid(self.fish):
            self.fish = FishSchoolWidget(self.column)
            self.fish.memberStopRequested.connect(self.controller.cancel_child_task)
            self.fish.stopAllRequested.connect(
                lambda: self.controller.stop_all_children(self.fish.stoppable_ids() if self.fish else []))
        self.fish.upsert_rows([
            (key, (lambda cur, vv=view: apply_row(cur, vv)))
            for key, view in built_specs
        ])
        self.column_lay.removeWidget(self.fish)
        self.insert_item(self.fish)
        self.fish.set_compact(self.width() < 980)
        running = sum(1 for r in rows if getattr(r, "status", "") in tt.LIVE_STATUSES)
        self.header.live_btn.setText(f"{running} 个在跑")
        self.header.live_btn.setVisible(running > 0)
        self.column.updateGeometry()
        self.schedule_scroll(force=False)

    def focus_fish(self):
        self.show_page(self.PAGE_CHAT)
        if self.fish is not None and shiboken6.isValid(self.fish):
            if not self.fish.expanded:
                self.fish.toggle_body()
            self.scroll.ensureWidgetVisible(self.fish, 0, 60)

    def _on_child_notice(self, text: str, warn: bool):
        if warn and self.fish is not None and shiboken6.isValid(self.fish):
            for m in self.fish.members:
                m.clear_stop_pending()
        self._show_notice(text, warn)

    def _last_user_prompt(self) -> str:
        for tb in reversed(list(self._turn_blocks.values())):
            if shiboken6.isValid(tb) and tb.prompt:
                return tb.prompt
        for _p, _ub, tb in reversed(self._optimistic_blocks):
            if tb.prompt:
                return tb.prompt
        return ""

    # ------------------------------------------------------------------ approvals & questions

    def _on_approval_presented(self, pending):
        if pending is not None:
            self._approval_receipt_hold_timer.stop()
        if pending is None:
            self._clear_deferred_focus(self.approval_dock.deny_btn)
            if self._approval_submitting or self._approval_receipt_ok:
                return
            if self._approval_active:
                self._approval_req_id = ""
                self._approval_active = False
                self.approval_dock.reset()
            self._sync_decision_visibility()
            return
        rid = str(getattr(pending, "request_id", "") or "")
        if self._approval_receipt_ok and self._receipt_for_rid and rid == self._receipt_for_rid:
            # 已回执的同一 requestId 迟到重播（队列乱序/状态重同步）：不重新弹出已答审批，保留回执展示。
            self._sync_decision_visibility()
            return
        self._receipt_for_rid = ""
        if self._approval_active and self._approval_req_id == rid and self.approval_dock.pending.isVisible():
            self._sync_decision_visibility()
            return
        child_role = ""
        child_id = str(getattr(pending, "child_task", "") or "")
        if child_id:
            for c in self.controller._child_rows:
                if getattr(c, "task_id", "") == child_id and getattr(c, "role_name", ""):
                    child_role = str(c.role_name)
                    break
        view = pres.describe_approval(
            pending, workspace=self.controller.refresh_workspace_labels(), child_role=child_role)
        self._approval_req_id = rid
        self._approval_active = True
        self._approval_submitting = False
        self._approval_receipt_ok = False
        if self.current_page != self.PAGE_CHAT:
            self.show_page(self.PAGE_CHAT)
        self._clear_transient_notice()
        self.decision_axis.setVisible(True)
        self.approval_dock.present(**view)
        self.controller.mark_approval_card_state(rid, True, False)
        self._sync_decision_visibility()
        self._defer_focus(
            self.approval_dock.deny_btn,
            still_valid=lambda: (
                self._approval_active and not self._approval_submitting
                and self._approval_req_id == rid and self.approval_dock._decision is None
                and not self.approval_dock.pending.isHidden()
            ),
        )

    def _on_approval_decided(self, choice: str):
        rid = self._approval_req_id
        if not rid or not self._approval_active or self._approval_submitting:
            return
        self._clear_deferred_focus(self.approval_dock.deny_btn)
        decision = "deny" if choice == "deny" else "allow"
        self._approval_submitting = True
        self.approval_dock.show_submitting()
        self.controller.mark_approval_card_state(rid, True, True)
        if self.controller.undo_active_restore_pending():
            self.controller.answer_restore_approval(rid, decision)
        else:
            self.controller.answer_approval(rid, decision)
        self._sync_decision_visibility()

    def _on_approval_receipt(self, text: str, ok: bool):
        self._approval_submitting = False
        if ok:
            self._clear_deferred_focus(self.approval_dock.deny_btn)
            self._receipt_for_rid = str(self._approval_req_id or self._receipt_for_rid or "")
            self._approval_active = False
            self._approval_receipt_ok = True
            self.approval_dock.show_receipt(text, True)
            self._approval_receipt_hold_timer.start()
            self.controller.mark_approval_card_state("", False, False)
        else:
            self._approval_receipt_hold_timer.stop()
            self._approval_receipt_ok = False
            self._approval_active = True
            self.approval_dock.mark_failed(text)
            self.controller.mark_approval_card_state(self._approval_req_id, True, False)
        self._sync_decision_visibility()

    def _expire_approval_receipt_hold(self):
        self._approval_receipt_hold_timer.stop()
        self._receipt_for_rid = ""
        if self._approval_receipt_ok and not self._approval_active and self.approval_dock.receipt.isVisible():
            self._approval_receipt_ok = False
            self.approval_dock.reset()
            self._sync_decision_visibility()

    def _on_approval_error(self, err_text: str):
        self._approval_submitting = False
        self._approval_active = True
        self.approval_dock.mark_failed(f"提交失败：{str(err_text or '').splitlines()[0][:140]}，可重试")
        self.controller.mark_approval_card_state(self._approval_req_id, True, False)
        self._sync_decision_visibility()

    def _on_question_presented(self, q):
        qid = str(getattr(q, "question_id", "") or "")
        self._question_obj = q
        self._question_id = qid
        if self._approval_active:
            self.controller.defer_question(qid)
            self.question_bar.setText("待回答提问：有一条模型提问等你回答 · 点击展开")
            self.question_bar.setVisible(True)
            self._sync_decision_visibility()
            return
        self._present_question(q)

    def _present_question(self, q):
        qd = pres.describe_question(q)
        if self.current_page != self.PAGE_CHAT:
            self.show_page(self.PAGE_CHAT)
        self.decision_axis.setVisible(True)
        self._clear_transient_notice()
        self.question_dock.present([qd])
        self.question_bar.hide()
        self._sync_decision_visibility()
        qid = self._question_id
        self._defer_focus(
            self.question_dock.defer_btn,
            still_valid=lambda: (
                self._question_id == qid and self._question_obj is q
                and self.question_dock._pending and self.question_bar.isHidden()
                and not self.question_dock.isHidden()
                and not self.question_dock.pending_box.isHidden()
            ),
        )

    def _on_question_answered(self, submission: dict):
        self._clear_deferred_focus(self.question_dock.defer_btn)
        if self._question_obj is None:
            self.question_dock.reset()
            return
        answer = str(submission.get("answer_text") or "").strip()
        self.controller.answer_question(self._question_obj, answer)

    def _on_question_deferred(self):
        self._clear_deferred_focus(self.question_dock.defer_btn)
        if self._question_id:
            self.controller.defer_question(self._question_id)
        self.question_bar.setText("待回答提问：任务仍在等待你的回答 · 点击展开")
        self.question_bar.setVisible(True)
        self._sync_decision_visibility()

    def _reopen_question(self):
        self.controller.reopen_deferred_questions()
        if not self.question_dock._pending and self._question_obj is not None:
            self._present_question(self._question_obj)

    def _on_question_receipt(self, text: str, ok: bool):
        self.question_dock.show_receipt(text, ok)
        if ok:
            self._clear_deferred_focus(self.question_dock.defer_btn)
            self._question_obj = None
            self.question_bar.hide()
        self._sync_decision_visibility()

    def _on_question_error(self, err_text: str):
        self.question_dock.mark_submit_failed(f"提交失败：{str(err_text or '').splitlines()[0][:140]}，请重试")
        self._sync_decision_visibility()

    def _show_undo_confirm(self, text: str):
        self.confirm_strip.present(
            text, lambda: self.controller.undo_execute(),
            confirm_text="执行撤回",
            on_cancel=lambda: self._show_notice("已取消撤回，文件保持原样", False),
        )
        self._sync_decision_visibility()

    def _sync_decision_visibility(self):
        if not hasattr(self, "decision_axis"):
            return
        if hasattr(self.composer, "set_approval_hint"):
            self.composer.set_approval_hint(self._approval_active)
        visible = (
            (not self.approval_dock.isHidden())
            or (not self.confirm_strip.isHidden())
            or (not self.question_dock.isHidden())
            or (not self.question_bar.isHidden())
        )
        self.decision_axis.setVisible(visible)

    # ------------------------------------------------------------------ side question & notice & palette

    def _on_side_show_result(self, value):
        self._clear_transient_notice()
        was_hidden = self.side_question_ui.panel.isHidden()
        self.side_question_ui.show_result(value)
        if was_hidden and not self.reduced_motion:
            motion.fade_in(self.side_question_ui.panel)
        self._position_overlays()

    def submit_side_question(self, question: str) -> bool:
        q = str(question or "").strip()
        if not q:
            return False
        return self.controller.ask_side_question(q)

    def _on_side_panel_ask(self, question: str) -> None:
        """旁路面板内联追问：提交成功后清空输入并留在旁路输入框继续下一问。"""
        if self.submit_side_question(question):
            panel = self.side_question_ui.panel
            panel.follow_edit.clear()
            panel.follow_send_btn.setEnabled(False)
            panel.follow_edit.setFocus(Qt.FocusReason.OtherFocusReason)
        else:
            self.toast_msg("旁路当前未能提交，请稍后再试")

    def cancel_side_question(self):
        self.controller.cancel_side_question()

    def _on_ready_changed(self, ok: bool, reason: str):
        if ok:
            self._last_ready_reason = ""
            ws = self.controller.refresh_workspace_labels()
            self.header.set_workspace(ws)
            self.composer.dialog_start_dir = ws or str(Path.home())
            self.sidebar.set_footer("Harness 已连接 · 数据来自真实会话")
            self._refresh_workspace_choices()
            self._refresh_workspace_facts()
            self.settings_page.invalidate_config_link()
            if getattr(self, "_pending_send_on_ready", False):
                pending_sid = self._pending_send_sid
                self._pending_send_on_ready = False
                self._pending_send_sid = ""
                if (self.controller._ready and not self.controller.is_busy()
                        and pending_sid == self.controller._session_id
                        and (self.composer.input_text().strip() or self.composer.attachment_paths)):
                    self.on_send()
            self.controller.refresh_model_catalog()
        else:
            self._pending_send_on_ready = False
            self._pending_send_sid = ""
            self.settings_page.invalidate_config_link()
            friendly = pres.friendly_engine_reason(reason or "执行引擎正在连接…")
            self._last_ready_reason = friendly
            self.sidebar.set_footer(f"连接未就绪 · {friendly}")
            if self.empty_widget is not None and shiboken6.isValid(self.empty_widget):
                self.empty_widget.set_context_status(
                    workspace=self.controller.refresh_workspace_labels(),
                    ready=False, status_text=friendly)
            self._show_notice(friendly, True)

    def _on_busy_changed(self, busy: bool):
        self.composer.set_running(bool(busy))
        self.composer.ctx_btn.set_compact_enabled(not busy)
        if not busy:
            self._approval_submitting = False

    def _on_state_notice(self, text: str, warn: bool):
        text = str(text or "").strip()
        if not text:
            return
        if text.startswith("已答复") or text in ("已取消", "已完成", "未完成"):
            return
        quiet_prefixes = ("正在准备上下文并提交", "已提交到 Harness，正在执行", "已发送停止请求，等待回合终态")
        if not warn and text.startswith(quiet_prefixes):
            return
        self._show_notice(text, warn)

    def _show_notice(self, text: str, warn: bool = False):
        self.composer.show_notice(str(text or ""), warn=bool(warn))
        if not warn:
            self._schedule_notice_clear(str(text or ""))

    def _schedule_notice_clear(self, text: str):
        self._notice_clear_text = str(text or "")
        self._notice_clear_timer.start()

    def _clear_transient_notice(self):
        self._notice_clear_timer.stop()
        self._notice_clear_text = ""
        if shiboken6.isValid(self.composer) and shiboken6.isValid(self.composer.notice_lab):
            self.composer.notice_lab.clear()
            self.composer.notice_lab.hide()

    def _clear_notice_if_current(self):
        if shiboken6.isValid(self) and shiboken6.isValid(self.composer) and shiboken6.isValid(self.composer.notice_lab):
            if self.composer.notice_lab.text() == self._notice_clear_text:
                self.composer.notice_lab.hide()

    def _later(self, ms: int, fn):
        t = QTimer(self)
        t.setSingleShot(True)
        self._pending_local_timers.add(t)

        def run():
            self._pending_local_timers.discard(t)
            if shiboken6.isValid(self):
                try:
                    fn()
                except RuntimeError:
                    pass

        t.timeout.connect(run)
        t.start(int(ms))

    def _clear_deferred_focus(self, target=None):
        current = self._focus_target
        if target is not None and current is not None and current is not target:
            return
        filter_target = self._focus_target
        self._focus_target = None
        self._focus_still_valid = None
        self._focus_timer.stop()
        if filter_target is not None and shiboken6.isValid(filter_target):
            try:
                filter_target.removeEventFilter(self)
            except RuntimeError:
                pass

    def _defer_focus(self, widget, *, still_valid=None):
        self._clear_deferred_focus()
        if widget is None or not shiboken6.isValid(widget):
            return
        self._focus_target = widget
        self._focus_still_valid = still_valid
        widget.installEventFilter(self)
        self._focus_timer.start()

    def _apply_deferred_focus(self):
        w = self._focus_target
        if w is None or not shiboken6.isValid(w) or self._closed_once or self.current_page != self.PAGE_CHAT:
            self._clear_deferred_focus()
            return
        try:
            valid = self._focus_still_valid is None or self._focus_still_valid()
        except RuntimeError:
            valid = False
        if not valid:
            self._clear_deferred_focus()
            return
        if w.hasFocus():
            self._clear_deferred_focus()
            return
        if not w.isVisible() or not w.isEnabled():
            return
        w.setFocus(Qt.FocusReason.TabFocusReason)
        if w.hasFocus():
            self._clear_deferred_focus()

    def _on_queue_restored(self, items):
        # 兼容旧调用传入的纯字符串列表，以及扩展后的 [(text, files), ...] 载荷。
        pairs = []
        for it in (items or ()):
            if isinstance(it, str):
                t, fl = it.strip(), []
            elif isinstance(it, (tuple, list)) and len(it) >= 1:
                t = str(it[0] or "").strip()
                fl = [str(p) for p in (it[1] if len(it) > 1 else ()) if str(p or "").strip()]
            else:
                continue
            if t or fl:
                pairs.append((t, fl))
        if not pairs:
            return
        existing = self.composer.input_text().strip()
        texts = [t for t, _f in pairs if t]
        merged = "\n\n".join(([existing] if existing else []) + texts) if (existing or texts) else ""
        if merged:
            self.set_input_text(merged)
        all_files = []
        for _t, fl in pairs:
            for p in fl:
                if p not in all_files:
                    all_files.append(p)
        if all_files:
            # restore_attachments 在现有 attachment_paths 上合并去重，不清掉用户后来手动加的附件。
            self.composer.restore_attachments(all_files)
        self.composer.adjust_height()
        self.composer.update_send_state()
        self.composer.edit.setFocus()
        self._show_notice(
            "已取消排队，排队的消息与附件已放回输入框" if all_files else "已取消排队，排队的消息已放回输入框",
            False)

    def _on_palette_complete(self, text: str):
        self.palette.hide()
        self._palette_muted_for = str(text or "")
        self.composer.edit.setPlainText(str(text or ""))
        self.composer.adjust_height()
        self.composer.edit.setFocus()

    def toggle_command_palette(self):
        if self.palette.isVisible():
            self.palette.hide()
            self._palette_muted_for = self.composer.input_text()
        else:
            self.palette.open_with("")
            self._position_overlays()
            self.composer.edit.setFocus()

    def set_reduced_motion_enabled(self, enabled: bool):
        self.reduced_motion = bool(enabled)
        self.session_library.reduced_motion = self.reduced_motion
        self.settings_page.reduced_motion = self.reduced_motion
        self.composer.ctx_btn.set_reduced_motion(self.reduced_motion)
        for av in self.findChildren(WhaleAvatar):
            av.set_reduced_motion(self.reduced_motion)

    def set_plan_mode(self, enabled: bool, notify: bool = True):
        sid = self.controller._session_id
        try:
            if enabled:
                plan_mode_mod.enter(self.config, sid)
            else:
                plan_mode_mod.leave(self.config, sid)
            self._sync_plan_chip()
        except Exception as exc:
            self._show_notice(f"计划模式切换失败：{exc}", True)

    # ------------------------------------------------------------------ keyboard & close

    def keyPressEvent(self, event: QKeyEvent):
        self._last_input_ts = time.monotonic()
        key = event.key()
        mods = event.modifiers()
        if self.session_library.isVisible():
            if key == Qt.Key.Key_Escape:
                self.session_library.close_library()
            return
        if key == Qt.Key.Key_Escape:
            if self.composer.ctx_btn.is_popover_open():
                self.composer.ctx_btn.close_popover()
                return
            if self.palette.isVisible():
                self.palette.hide()
                self._palette_muted_for = self.composer.input_text()
                return
            if not self.confirm_strip.isHidden():
                self.confirm_strip.dismiss()
                self._sync_decision_visibility()
                return
            if self.question_dock._pending and not self.question_bar.isVisible():
                self.question_dock.defer()
                self._sync_decision_visibility()
                return
            if self._approval_active:
                self.approval_dock.choose("deny")
                return
            if not self.side_question_ui.panel.isHidden() and self.current_page == self.PAGE_CHAT:
                self.side_question_ui.collapse()
                return
            if self.current_page != self.PAGE_CHAT:
                self.show_page(self.PAGE_CHAT)
                return
            if self.controller.is_busy():
                self.controller.stop_turn()
                return
        if key == Qt.Key.Key_K and mods & Qt.KeyboardModifier.ControlModifier:
            self.open_library()
            return
        if key == Qt.Key.Key_N and mods & Qt.KeyboardModifier.ControlModifier:
            self._new_session_action()
            return
        if key == Qt.Key.Key_B and mods & Qt.KeyboardModifier.ControlModifier:
            self.toggle_sidebar()
            return
        if key == Qt.Key.Key_Slash and mods & Qt.KeyboardModifier.ControlModifier:
            self.toggle_command_palette()
            return
        super().keyPressEvent(event)

    def closeEvent(self, event):
        if self.controller.is_busy() and not self._close_confirmed:
            self._draft_save_timer.stop()
            self._save_draft_sync()
            self._hidden_busy = True
            self.hide()
            event.ignore()
            return
        if not self._closed_once:
            self._closed_once = True
            self._release_committed = True
            self._draft_save_timer.stop()
            self._search_debounce.stop()
            if getattr(self, "_prewarm_timer", None) is not None:
                self._prewarm_timer.stop()
            self.settings_page.shutdown()
            self._notice_clear_timer.stop()
            self._clear_deferred_focus()
            for t in list(self._pending_local_timers):
                t.stop()
            self._pending_local_timers.clear()
            self._save_draft_sync()
            try:
                self.session_library.shutdown()
                self.confirm_strip.reset()
                self.composer.ctx_btn.close_popover()
            except Exception:
                pass
            for m in self.findChildren(QMenu):
                m.close()
            self.controller.close_backend()
        event.accept()
        self.finished.emit(0)
        self.deleteLater()

    def _release(self) -> bool:
        self._close_confirmed = True
        self.close()
        return True

    def reject(self):
        self.close()

    def done(self, _result: int = 0):
        self._close_confirmed = True
        self.close()
