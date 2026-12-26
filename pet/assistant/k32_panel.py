# -*- coding: utf-8 -*-
"""K3.2 工作台生产面板（整版替换旧助手 UI 的新外壳，直接驱动真实 HarnessAssistant）。

不含任何演示场景、模拟时钟、假会话/假模型目录/假密钥尾号/假任务记录/假旁路答案。
所有会话、历史、模型、密钥、权限、子任务、审批、提问、旁路与设置读写都落到生产后端服务。
"""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QEvent, QPoint, Qt, QTimer, Signal
from PySide6.QtGui import QGuiApplication, QKeyEvent
from PySide6.QtWidgets import (
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMenu,
    QPushButton,
    QScrollArea,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from . import commands as commands_mod
from . import harness_projection as hp
from . import harness_records as hrecords
from . import k32_theme
from . import plan_mode as plan_mode_mod
from . import theme as prod_theme
from .decision_dock import MIN_MESSAGE_AREA
from .harness_session import exec_tier
from .k32_backend import K32BackendController
from .k32_cards import (
    K32ApprovalCard,
    K32CommandPalette,
    K32Composer,
    K32FishPanel,
    K32QuestionCard,
)
from .k32_chrome import (
    FramelessEdgeResizer,
    InlineConfirmStrip,
    K32HeaderBar,
    K32SessionLibrary,
    K32Sidebar,
    clear_layout,
    format_session_time,
)
from .k32_message import EmptyState, TurnView, UserBubble
from .side_question_ui import SideQuestionHost


class _K32ServiceHandle:
    """给按 `panel.service.shutdown()` 收尾的外部调用方一个真实后端关闭口（非第二套服务）。"""

    provider = None

    def __init__(self, controller: K32BackendController):
        self._controller = controller

    def shutdown(self):
        self._controller.close_backend()


class K32WorkbenchPanel(QWidget):
    finished = Signal(int)

    PAGE_CHAT = "chat"
    PAGE_SETTINGS = "settings"
    PAGE_TASKS = "tasks"

    def __init__(self, config, *, pet_window=None, notifier=None, reveal_session=None,
                 script: str | None = None, workspace: str | None = None,
                 approval: str | None = None, parent=None) -> None:
        super().__init__(parent)
        self.config = config
        self.pet_window = pet_window
        self._system_notifier = notifier
        self._reveal_session = reveal_session

        self.setWindowTitle("肥鱼助手")
        self.setWindowFlags(Qt.WindowType.Window | Qt.WindowType.FramelessWindowHint)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, False)

        self._release_committed = False
        self._closed_unsubmitted = False
        self._hidden_while_busy = False
        self._sidebar_override: bool | None = None
        self._chat_title = "新对话"
        self.current_page = self.PAGE_CHAT
        self._closed_once = False
        self._close_confirmed = False
        self._sidebar_max_side = False
        self._turn_views: dict[object, TurnView] = {}
        self._visible_tvs: list[TurnView] = []
        self._user_bubbles: list[UserBubble] = []
        self._sessions_cache: tuple = ()
        self._current_question_id = ""
        self._pending_undo_text = ""

        screen = QGuiApplication.primaryScreen()
        if screen is not None:
            ag = screen.availableGeometry()
            minimum, size = prod_theme.fit_window_to_workspace((1180, 780), (860, 580), (ag.width(), ag.height()))
            self.setMinimumSize(*minimum)
            self.resize(*size)
        else:
            self.setMinimumSize(860, 580)
            self.resize(1180, 780)

        self.setStyleSheet(k32_theme.stylesheet(self.config))
        self._theme_watcher = prod_theme.watch_user_theme(
            self.config, self._apply_stylesheet, owner=self)

        self.controller = K32BackendController(
            self.config, workspace=workspace, script=script, approval=approval, parent=self)
        self.service = _K32ServiceHandle(self.controller)

        self.commands = commands_mod.CommandRegistry()
        self.palette = None  # 在 _build_shell 后建（父容器为 body_host）
        self._palette_muted_for = ""
        self._preserve_command_input = False

        self._build_shell()
        self._connect_signals()
        self._bind_commands()
        self.apply_responsive()

    # ---------------------------------------------------------------- shell construction
    def _apply_stylesheet(self):
        try:
            self.setStyleSheet(k32_theme.stylesheet(self.config))
        except RuntimeError:
            pass

    def _build_shell(self):
        root_lay = QVBoxLayout(self)
        root_lay.setContentsMargins(0, 0, 0, 0)
        root_lay.setSpacing(0)

        self.shell = QFrame(self)
        self.shell.setObjectName("k32Shell")
        root_lay.addWidget(self.shell)
        shell_lay = QVBoxLayout(self.shell)
        shell_lay.setContentsMargins(0, 0, 0, 0)
        shell_lay.setSpacing(0)

        self.outer_h = QHBoxLayout()
        self.outer_h.setContentsMargins(0, 0, 0, 0)
        self.outer_h.setSpacing(0)
        shell_lay.addLayout(self.outer_h, 1)

        self.sidebar = K32Sidebar(self.shell)
        self.outer_h.addWidget(self.sidebar)

        self.right_col = QWidget(self.shell)
        self.right_col.setObjectName("k32RightCol")
        right_lay = QVBoxLayout(self.right_col)
        right_lay.setContentsMargins(0, 0, 0, 0)
        right_lay.setSpacing(0)
        self.outer_h.addWidget(self.right_col, 1)

        self.header = K32HeaderBar(self.right_col)
        right_lay.addWidget(self.header)
        # 生产 SideQuestionHost 的非驻留恢复入口插入点（按真实布局插入，不复制第二份按钮）
        self._header_row = self.header.row_layout
        self.workspace_button = self.header.ws_btn

        self.page_stack = QStackedWidget(self.right_col)
        self.page_stack.setObjectName("k32PageStack")
        right_lay.addWidget(self.page_stack, 1)

        # ---- 对话页 ----
        self.conversation_page = QWidget(self.page_stack)
        self.conversation_page.setObjectName("k32ConversationPage")
        self.page_stack.addWidget(self.conversation_page)
        page_layout = QVBoxLayout(self.conversation_page)
        page_layout.setContentsMargins(0, 0, 0, 0)
        page_layout.setSpacing(0)

        self.conversation_stack = QStackedWidget(self.conversation_page)
        self.conversation_stack.setMinimumHeight(MIN_MESSAGE_AREA)

        self.empty_scroll = QScrollArea(self.conversation_stack)
        self.empty_scroll.setWidgetResizable(True)
        self.empty_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.empty_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.empty_scroll.setObjectName("k32ChatScroll")
        self.empty_state = EmptyState(self.controller.refresh_workspace_labels(), self.empty_scroll)
        self.empty_scroll.setWidget(self.empty_state)
        self.conversation_stack.addWidget(self.empty_scroll)

        self.conversation = QScrollArea(self.conversation_stack)
        self.conversation.setObjectName("k32ChatScroll")
        self.conversation.setWidgetResizable(True)
        self.conversation.setFrameShape(QFrame.Shape.NoFrame)
        self.conversation.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.conversation_body = QWidget(self.conversation)
        self.conversation_body.setObjectName("k32ChatBody")
        self.conversation_layout = QVBoxLayout(self.conversation_body)
        self.conversation_layout.setContentsMargins(24, 18, 24, 16)
        self.conversation_layout.setSpacing(14)
        self.conversation_layout.addStretch(1)
        self.conversation.setWidget(self.conversation_body)
        self.conversation_stack.addWidget(self.conversation)

        self.bottom = QWidget(self.conversation_page)
        self.bottom.setObjectName("k32ChatBottom")
        bottom_layout = QVBoxLayout(self.bottom)
        bottom_layout.setContentsMargins(24, 4, 24, 12)
        bottom_layout.setSpacing(6)
        self.bottom_layout = bottom_layout

        self.state_label = QLabel("", self.bottom)
        self.state_label.setObjectName("k32StateLine")
        self.state_label.setWordWrap(True)
        self.state_label.hide()
        bottom_layout.addWidget(self.state_label)

        self.fish_panel = K32FishPanel(self.bottom)
        bottom_layout.addWidget(self.fish_panel)

        self.confirm_strip = InlineConfirmStrip(self.bottom)
        bottom_layout.addWidget(self.confirm_strip)

        self.approval_card = K32ApprovalCard(self.bottom)
        bottom_layout.addWidget(self.approval_card)

        self.question_card = K32QuestionCard(self.bottom)
        bottom_layout.addWidget(self.question_card)

        self.question_bar = QPushButton("有一条模型提问待回答 · 点击展开", self.bottom)
        self.question_bar.setObjectName("outlineBtn")
        self.question_bar.setToolTip("提问仍在服务端等待你的回答；展开卡片作答，不会替你默认回答")
        self.question_bar.hide()
        bottom_layout.addWidget(self.question_bar)

        self.composer = K32Composer(self.bottom)
        bottom_layout.addWidget(self.composer)

        # 生产旁路宿主（宽栏/窄输入台上方重挂、收起、本地恢复、非驻留入口）
        self.side_question_ui = SideQuestionHost(
            self, page_layout, bottom_layout, self.conversation_stack, self.bottom,
            on_cancel=self.controller.cancel_side_question)
        self.side_question_ui.panel.close_requested.connect(lambda: self.composer.edit.setFocus())

        # ---- 辅助页：真实设置宿主（CAS/SecretStore/probe/记忆/鱼群/高级）与真实任务记录 ----
        self.settings_page, self.settings_head = self._make_aux_page("助手设置")
        self.page_stack.addWidget(self.settings_page)
        self.settings_host = None
        self.settings_drawer = None
        self._settings_built = False

        self.tasks_page, self.tasks_head = self._make_aux_page("任务记录")
        self.page_stack.addWidget(self.tasks_page)
        self.task_log_drawer = None
        self._tasks_built = False

        # 命令面板与会话库浮层
        self.palette = K32CommandPalette(self.right_col, registry=self.commands)
        self.palette.state_provider = lambda: commands_mod.CommandState(busy=self.controller.is_busy())
        self.palette.commandChosen.connect(self._on_palette_command)
        self.palette.completionRequested.connect(self._on_palette_complete)
        self.palette.rejected.connect(lambda msg: self.composer.show_notice(str(msg), warn=True))

        self.session_library = K32SessionLibrary(self.right_col)
        self.session_library.sessionChosen.connect(self._on_library_chosen)
        self.session_library.closed.connect(self._on_library_closed)

        self._edge_resizer = FramelessEdgeResizer(self, thickness=6)

        self.draft_timer = None
        from PySide6.QtCore import QTimer as _QTimer

        self._draft_save_timer = _QTimer(self)
        self._draft_save_timer.setSingleShot(True)
        self._draft_save_timer.setInterval(900)
        self._draft_save_timer.timeout.connect(self._autosave_current_draft)

    def _make_aux_page(self, title_text: str) -> tuple[QWidget, dict]:
        page = QWidget(self.page_stack)
        page.setObjectName("k32AuxPage")
        lay = QVBoxLayout(page)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)

        head = QFrame(page)
        head.setObjectName("k32Header")
        head.setFixedHeight(52)
        row = QHBoxLayout(head)
        row.setContentsMargins(22, 0, 22, 0)
        row.setSpacing(10)
        title = QLabel(title_text, head)
        title.setObjectName("k32HeaderTitle")
        row.addWidget(title)
        row.addStretch(1)
        busy_stop = QPushButton("停止当前回合", head)
        busy_stop.setObjectName("outlineBtn")
        busy_stop.setAutoDefault(False)
        busy_stop.clicked.connect(self.controller_stop)
        busy_stop.hide()
        row.addWidget(busy_stop)
        back = QPushButton("返回对话", head)
        back.setObjectName("outlineBtn")
        back.setAutoDefault(False)
        back.setToolTip("回到对话 (Esc)")
        back.clicked.connect(lambda: self.show_page(self.PAGE_CHAT))
        row.addWidget(back)
        lay.addWidget(head)
        chrome = {"busy_stop": busy_stop, "head": head, "layout": lay, "page": page}
        return page, chrome

    def _ensure_settings_built(self):
        if self._settings_built:
            return
        from .settings import AssistantSettingsDrawer
        from .settings_host import SettingsHost

        page = self.settings_page
        lay = page.layout()
        body_scroll = QScrollArea(page)
        body_scroll.setObjectName("assistant-page-scroll")
        body_scroll.setWidgetResizable(True)
        body_scroll.setFrameShape(QFrame.Shape.NoFrame)
        content = QWidget()
        content.setObjectName("assistant-page-content")
        content_lay = QVBoxLayout(content)
        content_lay.setContentsMargins(0, 0, 0, 0)
        content_lay.setSpacing(0)
        body_scroll.setWidget(content)
        lay.addWidget(body_scroll)
        lay.removeWidget(body_scroll)

        self.settings_drawer = AssistantSettingsDrawer(self.config, content)
        self.settings_host = SettingsHost(
            self.config, drawer=self.settings_drawer, body=body_scroll,
            parent=page, rail=None)
        lay.addWidget(self.settings_host, 1)
        self.settings_drawer.settings_saved.connect(self._on_settings_saved)
        self.settings_drawer.task_log_requested.connect(lambda: self.show_page(self.PAGE_TASKS))
        self.settings_drawer.ai_pages_requested.connect(lambda: self.settings_host.open_category("skills"))
        self._settings_built = True

    def _ensure_tasks_built(self):
        if self._tasks_built:
            return
        from .task_log import TaskLogDrawer

        lay = self.tasks_page.layout()
        scroll = QScrollArea(self.tasks_page)
        scroll.setObjectName("assistant-page-scroll")
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        content = QWidget()
        content.setObjectName("k32TasksContent")
        content.setStyleSheet(f"QWidget#k32TasksContent {{ background: {k32_theme.K32_TOKENS['K32_SURFACE']}; }}")
        content_lay = QVBoxLayout(content)
        content_lay.setContentsMargins(18, 10, 18, 16)
        content_lay.setSpacing(0)
        scroll.setWidget(content)
        lay.addWidget(scroll, 1)

        self.task_log_drawer = TaskLogDrawer(
            self.config, content,
            jobs_provider=lambda: [],
            stop_job=lambda _jid: self.controller.stop_turn(),
            unconfirmed_provider=lambda: [],
            resolve_job=None,
            records_provider=self._records_provider,
            records_mode=lambda: hrecords.records_mode(self.config))
        content_lay.addWidget(self.task_log_drawer)
        hrecords.observe_schedule_receipts(self.task_log_drawer, self.config)
        self._tasks_built = True

    def _records_provider(self):
        sid_snapshot = self.controller._session_id

        def load(focus, previous, cancel, watch):
            assistant = self.controller.acquire_assistant_for_records(cancel)
            return hrecords.read(assistant, sid_snapshot, focus, previous, cancel, watch)

        return load

    # ---------------------------------------------------------------- signal wiring
    def _connect_signals(self):
        self.header.sidebarToggle.connect(self.toggle_sidebar)
        self.header.recordsClicked.connect(lambda: self.show_page(self.PAGE_TASKS))
        self.header.tierChosen.connect(self.controller.set_execution_tier)
        self.header.workspaceSwitchRequested.connect(self._choose_workspace_folder)
        self.header.minimizeClicked.connect(self.showMinimized)
        self.header.maximizeClicked.connect(self.toggle_maximized)
        self.header.closeClicked.connect(self.close)
        self.header.set_workspace(self.controller.refresh_workspace_labels())
        self.header.set_tier(exec_tier(self.config))

        self.sidebar.newChatRequested.connect(self._new_session_action)
        self.sidebar.sessionSelected.connect(self._select_session_from_ui)
        self.sidebar.pageRequested.connect(self.show_page)
        self.sidebar.libraryRequested.connect(self.open_library)

        self.composer.sendClicked.connect(self.on_send)
        self.composer.stopClicked.connect(self.controller.stop_turn)
        self.composer.modelClicked.connect(self.open_model_menu)
        self.composer.commandClicked.connect(self.toggle_command_palette)
        self.composer.queueCancelRequested.connect(self.controller.clear_queue)
        self.composer.ctx_btn.compactRequested.connect(self.controller.compact_context)
        self.composer.edit.palette_handler = self._palette_key_handler
        self.composer.edit.textChanged.connect(self._on_editor_changed)

        self.empty_state.suggestionPicked.connect(self._on_suggestion)
        self.empty_state.openModelSettingsRequested.connect(lambda: self.show_page(self.PAGE_SETTINGS, settings_tab="models"))

        self.fish_panel.childCancelRequested.connect(self.controller.cancel_child_task)
        self.fish_panel.stopAllRequested.connect(
            lambda: self.controller.stop_all_children(self.fish_panel.stoppable_ids()))
        self.confirm_strip.confirmed.connect(self._sync_decision_visibility)
        self.confirm_strip.cancelled.connect(self._sync_decision_visibility)
        self.approval_card.decided.connect(self._on_approval_decided)
        self.question_card.answerRequested.connect(self._on_question_answer_requested)
        self.question_card.deferRequested.connect(self._on_question_deferred)
        self.question_bar.clicked.connect(self._reopen_question)

        c = self.controller
        c.readyChanged.connect(self._on_ready_changed)
        c.execTierChanged.connect(self.header.set_tier)
        c.sessionsChanged.connect(self._on_sessions_changed)
        c.sessionSwitched.connect(self._on_session_switched)
        c.turnStarted.connect(self._on_turn_started)
        c.submitFailed.connect(self._on_submit_failed)
        c.turnViewUpdated.connect(self._on_turn_view_updated)
        c.turnFinished.connect(self._on_turn_finished)
        c.stateNotice.connect(self._on_state_notice)
        c.composerBusyChanged.connect(self._on_busy_changed)
        c.queueCountChanged.connect(self.composer.set_queue_count)
        c.approvalPresented.connect(self._on_approval_presented)
        c.approvalReceipt.connect(self._on_approval_receipt)
        c.approvalError.connect(self._on_approval_error)
        c.questionPresented.connect(self._on_question_presented)
        c.questionReceipt.connect(self._on_question_receipt)
        c.questionError.connect(self._on_question_error)
        c.sideShowResult.connect(self._on_side_show_result)
        c.fishMembersChanged.connect(self._on_fish_members)
        c.modelLabelChanged.connect(self._on_model_label)
        c.contextCompositionChanged.connect(self.composer.ctx_btn.set_composition)
        c.childNotice.connect(lambda text, warn: self._on_state_notice(text, warn))
        c.undoConfirmRequested.connect(self._show_undo_confirm)
        c.requestOpenSettings.connect(lambda tab: self.show_page(self.PAGE_SETTINGS, settings_tab=tab))

    # ---------------------------------------------------------------- page & workspace & window chrome
    def show_page(self, key: str, settings_tab: str | None = None):
        mapping = {self.PAGE_CHAT: 0, self.PAGE_SETTINGS: 1, self.PAGE_TASKS: 2}
        key = key if key in mapping else self.PAGE_CHAT
        self.current_page = key
        self.page_stack.setCurrentIndex(mapping[key])
        self.sidebar.set_active_page(key)
        if key == self.PAGE_CHAT:
            self.header.title.setText(self._chat_title)
            self.composer.hint_lab.setVisible(self.width() >= 980)
        elif key == self.PAGE_SETTINGS:
            self._ensure_settings_built()
            tab_map = {"advanced": "drawer"}
            target_tab = tab_map.get(settings_tab or "models", settings_tab or "models")
            if self.settings_host is not None:
                self.settings_host.open_category(target_tab)
            self.header.title.setText("助手设置")
        else:
            self._ensure_tasks_built()
            if self.task_log_drawer is not None:
                self.task_log_drawer.refresh()
            self.header.title.setText("任务记录")
        self.palette.hide()
        self._position_overlays()

    def back_to_conversation(self):
        self.show_page(self.PAGE_CHAT)

    def open_settings(self):
        self.show_page(self.PAGE_SETTINGS, settings_tab="models")

    def open_task_log(self):
        self.show_page(self.PAGE_TASKS)

    def toggle_sidebar(self):
        now = not self.sidebar.isVisible()
        self._sidebar_override = now
        self.sidebar.setVisible(now)
        self.right_col.updateGeometry()

    def toggle_maximized(self):
        if self.isMaximized():
            self.showNormal()
        else:
            self.showMaximized()
        self.header.set_maximized(self.isMaximized())

    def controller_stop(self):
        self.controller.stop_turn()

    def _choose_workspace_folder(self):
        folder = QFileDialog.getExistingDirectory(self, "选择工作区文件夹", str(Path(self.controller.refresh_workspace_labels() or Path.home())))
        if not folder:
            return
        if self.controller.is_busy():
            self._on_state_notice("当前回合还在运行，结束或停止后再切换工作区", True)
            return
        # 保存旧工作区草稿，关闭旧引擎连接并在新工作区重建真实助手连接
        self.controller.save_draft(self.composer.input_text(), 0)
        self.controller._workspace_override = folder
        self.controller._ready = False
        self.controller._starting = False
        self.controller.submit_work(self._restart_assistant_worker, on_ok=self._on_workspace_restarted,
                                    on_err=lambda exc: self._on_state_notice(f"切换工作区失败：{exc}", True))

    def _restart_assistant_worker(self):
        return self.controller._recreate_for_workspace_sync() if hasattr(self.controller, "_recreate_for_workspace_sync") else self._do_recreate_workspace()

    def _do_recreate_workspace(self):
        # 在工作线程安全替换 HarnessAssistant
        c = self.controller
        with c._assistant_lock:
            old = c._assistant
            c._assistant = None
            if old is not None:
                try:
                    old.close()
                except Exception:
                    pass
            fresh = c._ensure_assistant_locked_sync()
        client = fresh.client()
        c._client_ref = client
        c._subscribe_questions_sync(client)
        return fresh.available(), fresh.unavailable_reason()

    def _on_workspace_restarted(self, result):
        ok, reason = result
        self.controller._ready = bool(ok)
        self.header.set_workspace(self.controller.refresh_workspace_labels())
        if ok:
            self.controller._session_id = self.controller.new_session_id()
            self._clear_chat_view()
            self.header.title.setText("新对话")
            self._chat_title = "新对话"
            self.controller.refresh_sessions()
            self.controller.refresh_model_catalog()
            self._on_state_notice(f"已切换到工作区：{self.controller.refresh_workspace_labels()}（新建真实会话）", False)
        else:
            self._on_state_notice(f"新工作区引擎不可用：{reason}", True)

    # ---------------------------------------------------------------- session & draft & library
    def _select_session_from_ui(self, sid: str):
        if sid == self.controller._session_id:
            self.show_page(self.PAGE_CHAT)
            return
        if self.controller.switch_session(sid, self.composer.input_text(), self.composer.edit.textCursor().position()):
            self.show_page(self.PAGE_CHAT)

    def _on_library_chosen(self, sid: str):
        self._select_session_from_ui(sid)

    def _on_library_closed(self):
        w = self.session_library._return_focus
        try:
            if w is not None and not self.session_library.isVisible() and w.isVisible():
                w.setFocus(Qt.FocusReason.OtherFocusReason)
                return
        except RuntimeError:
            pass
        self.composer.edit.setFocus()

    def open_library(self):
        if self.current_page != self.PAGE_CHAT:
            self.show_page(self.PAGE_CHAT)
        self.controller.refresh_sessions()
        rows = self._library_rows()
        self.session_library.open_library(rows)

    def _library_rows(self) -> list[dict]:
        out = []
        for m in self._sessions_cache:
            sid = str(getattr(m, "session_id", "") or "")
            meta_parts = [f"{int(getattr(m, 'turns', 0) or 0)} 轮"]
            t = format_session_time(str(getattr(m, "updated_at", "") or ""))
            if t:
                meta_parts.append(t)
            state = str(getattr(m, "state", "") or "")
            preview = f"当前状态：{state}" + (f" · 终态 {m.terminal}" if getattr(m, "terminal", "") else "")
            out.append({
                "session_id": sid,
                "title": str(getattr(m, "title", "") or "") or "未命名会话",
                "preview": preview,
                "meta": " · ".join(meta_parts),
                "draft": self.controller.has_session_draft(sid),
            })
        return out

    def _on_sessions_changed(self, metas):
        self._sessions_cache = tuple(metas or ())
        cur_sid = self.controller._session_id
        self.sidebar.set_sessions(self._sessions_cache, cur_sid, self.controller.has_session_draft)
        if self.session_library.isVisible():
            self.session_library._all_rows = self._library_rows()
            self.session_library._rebuild()

    def _on_session_switched(self, sid: str, title: str, turns: tuple, draft_text: str, cursor_pos: int):
        self._clear_chat_view()
        self._chat_title = str(title or "历史会话")
        self.header.title.setText(self._chat_title)
        self.sidebar.select(sid)
        if turns:
            self.conversation_stack.setCurrentIndex(1)
            for t in turns:
                utext = str(getattr(t, "user_text", "") or "")
                atext = str(getattr(t, "assistant_text", "") or "")
                if utext:
                    self._append_user_bubble(utext)
                if atext or getattr(t, "tools", ()):
                    tv = TurnView(prompt=utext, turn_id=str(getattr(t, "turn_id", "") or ""),
                                  model_label=self.controller._active_model_id, parent=self.conversation_body)
                    tv.retryRequested.connect(self._on_retry_prompt)
                    tv.readOutputRequested.connect(self._on_read_tool_output)
                    self._insert_turn_widget(tv)
                    if atext:
                        tv.set_final_body(atext)
                    tools = tuple(getattr(t, "tools", ()) or ())
                    tv.set_tools(tools, len(tools))
                    ts = str(getattr(t, "terminal_state", "") or "")
                    tv.set_status(str(getattr(t, "summary", "") or "") or ("已完成" if ts == "completed" else ts), running=False, failed=ts == "failed")
                    tv.set_reasoning(str(getattr(t, "reasoning", "") or ""))
        else:
            self.conversation_stack.setCurrentIndex(0)
        self.composer.edit.setPlainText(str(draft_text or ""))
        if draft_text:
            cur = self.composer.edit.textCursor()
            cur.setPosition(max(0, min(int(cursor_pos), len(draft_text))))
            self.composer.edit.setTextCursor(cur)
        self.composer.adjust_height()
        self._apply_draft_badge_refresh()
        self.scroll_bottom()

    def _clear_chat_view(self):
        for tv in list(self._turn_views.values()):
            tv.hide()
            tv.deleteLater()
        self._turn_views.clear()
        self._visible_tvs.clear()
        self._user_bubbles.clear()
        clear_layout(self.conversation_layout)
        self.conversation_layout.addStretch(1)
        self.conversation_stack.setCurrentIndex(0)
        self.approval_card.reset()
        self.question_card.reset()
        self.question_bar.hide()
        self.fish_panel.set_members(())
        self.state_label.clear()
        self.state_label.hide()

    def _apply_draft_badge_refresh(self):
        self.sidebar.set_sessions(self._sessions_cache, self.controller._session_id, self.controller.has_session_draft)

    def _autosave_current_draft(self):
        if self.current_page == self.PAGE_CHAT:
            self.controller.save_draft(self.composer.input_text(), self.composer.edit.textCursor().position())

    def _on_editor_changed(self):
        self.draft_timer_active = True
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

    def _new_session_action(self):
        if self.controller.new_session(self.composer.input_text(), self.composer.edit.textCursor().position()):
            self._clear_chat_view()
            self._chat_title = "新对话"
            self.header.title.setText("新对话")
            self.composer.edit.clear()
            self.composer.clear_attachments()
            self.show_page(self.PAGE_CHAT)
            self.composer.edit.setFocus()

    def _new_session_command_text(self) -> str:
        if self.controller.is_busy():
            return "这一轮还在运行，结束或停止后再新建对话"
        self._new_session_action()
        return "已新建会话（旧会话保留在会话库）"

    # ---------------------------------------------------------------- sending / turn view updates
    def on_send(self):
        raw = self.composer.input_text()
        text = raw.strip()
        if not text:
            self.composer.show_notice("先输入一个任务或问题", warn=False)
            return
        if self.commands.parse(raw).is_command:
            self.handle_command_text(raw)
            return
        files = list(self.composer.attachment_paths)
        status = self.controller.send_user_message(text, files)
        if status in ("started", "queued"):
            self.composer.edit.clear()
            self.composer.clear_attachments()
            self.composer.adjust_height()
            self.controller.save_draft("", 0)
            self._palette_muted_for = ""

    def send_message(self):
        self.on_send()

    def stop_message(self):
        self.controller.stop_turn()

    def set_input_text(self, text: str):
        self.composer.edit.setPlainText(str(text or ""))
        self.composer.adjust_height()

    def input_text(self) -> str:
        return self.composer.edit.toPlainText()

    def state_text(self) -> str:
        return self.state_label.text()

    def current_session_id(self) -> str:
        return self.controller._session_id

    def _on_submit_failed(self, prompt: str, err_text: str):
        if prompt and not self.composer.input_text().strip():
            self.set_input_text(prompt)

    def _on_suggestion(self, prompt: str):
        self.set_input_text(prompt)
        self.composer.edit.setFocus()

    def _append_user_bubble(self, text: str):
        ub = UserBubble(text, self.conversation_body)
        self._user_bubbles.append(ub)
        self.conversation_layout.insertWidget(max(0, self.conversation_layout.count() - 1), ub)
        ub.fit_width(max(320, self.conversation.width() - 48))

    def _insert_turn_widget(self, tv: TurnView):
        self._visible_tvs.append(tv)
        self.conversation_layout.insertWidget(max(0, self.conversation_layout.count() - 1), tv)

    def _on_turn_started(self, sid: str, turn, prompt: str, model_id: str):
        if sid != self.controller._session_id:
            return
        self.conversation_stack.setCurrentIndex(1)
        self._append_user_bubble(prompt)
        tv = TurnView(prompt=prompt, turn_id="", model_label=model_id or self.controller._active_model_id,
                      parent=self.conversation_body)
        tv.retryRequested.connect(self._on_retry_prompt)
        tv.readOutputRequested.connect(self._on_read_tool_output)
        self._turn_views[turn] = tv
        self._insert_turn_widget(tv)
        self._chat_title = prompt.splitlines()[0][:24] + ("…" if len(prompt) > 24 else "")
        self.header.title.setText(self._chat_title)
        self.sidebar.select(None)
        self.scroll_bottom()

    def _on_turn_view_updated(self, turn, view):
        tv = self._turn_views.get(turn)
        if tv is None:
            return
        running = not bool(getattr(view, "terminal_state", ""))
        body = str(getattr(view, "answer_text", "") or "")
        summary = str(getattr(view, "summary", "") or "")
        term_state = str(getattr(view, "terminal_state", "") or "")
        if running:
            tv.set_streaming_body(body)
        else:
            tv.set_final_body(body)
        status_txt = summary or ("执行中…" if running else "")
        tv.set_status(status_txt, running=running, failed=(term_state == hp.TERMINAL_FAILED))
        tools = tuple(getattr(view, "tools", ()) or ())
        tv.set_tools(tools, int(getattr(view, "tools_total", len(tools)) or 0))
        tv.set_reasoning(str(getattr(view, "reasoning", "") or ""))
        if not running:
            self._sync_decision_visibility()

    def _on_turn_finished(self, turn, sid: str, term_state: str):
        tv = self._turn_views.get(turn)
        bar = self.conversation.verticalScrollBar()
        was_bottom = bar.value() >= max(0, bar.maximum() - 60)
        if tv is not None:
            last_view = getattr(self.controller, "_last_view_for_turn", {}).get(turn)
            if last_view is not None:
                body = str(getattr(last_view, "answer_text", "") or "")
                if body:
                    tv.set_final_body(body)
                tools = tuple(getattr(last_view, "tools", ()) or ())
                tv.set_tools(tools, int(getattr(last_view, "tools_total", len(tools)) or 0))
                tv.set_reasoning(str(getattr(last_view, "reasoning", "") or ""))
                summary = str(getattr(last_view, "summary", "") or "")
            else:
                summary = ""
            fallback = {
                "completed": "已完成", "delivered_unverified": "已交付（未独立核验）",
                "failed": "未完成", "cancelled": "已取消", "budget_exhausted": "预算耗尽结束",
            }.get(term_state, term_state)
            tv.set_status(summary or fallback, running=False, failed=(term_state == hp.TERMINAL_FAILED))
        if self.question_card.isVisible():
            self.question_card.reset()
        self.question_bar.hide()
        self._current_question_id = ""
        self._controller_clear_approval_card_if_not_submitting()
        self.composer.ctx_btn.set_compact_enabled(True)
        if was_bottom:
            QTimer.singleShot(0, self.scroll_bottom)
            QTimer.singleShot(80, self.scroll_bottom)
        # 后台交付系统通知（只在窗口不可见时走生产注入的 notifier）
        if callable(self._system_notifier) and (self.isHidden() or not self.isActiveWindow()):
            prompt_txt = tv.prompt if tv is not None else ""
            head = (prompt_txt[:24] + " · ") if prompt_txt else ""
            msg = f"肥鱼回合已结束：{head}{(tv.plain_text()[:60] if tv else '') or term_state}"
            try:
                self._system_notifier(msg)
            except Exception:
                pass

    def _controller_clear_approval_card_if_not_submitting(self):
        if not self.approval_card._submitting:
            self.approval_card.hide()
            self.controller.mark_approval_card_state("", False, False)

    def _on_retry_prompt(self, prompt: str):
        if self.controller.is_busy():
            self._on_state_notice("当前有回合在运行，结束后再重试", True)
            return
        self.controller.send_user_message(prompt, [])

    def _on_read_tool_output(self, digest: str, row_widget):
        client = self.controller._client_ref
        if client is None:
            row_widget.set_full_output("", "引擎连接未就绪")
            row_widget.full_out_btn.setEnabled(True)
            return

        def ok(text):
            row_widget.set_full_output(str(text or ""))
            row_widget.full_out_btn.setEnabled(True)

        def err(exc):
            row_widget.set_full_output("", str(exc))
            row_widget.full_out_btn.setEnabled(True)
            row_widget.full_out_btn.setText("重试读取输出")

        self.controller.submit_work(lambda: client.read_blob_text(digest), on_ok=ok, on_err=err)

    def scroll_bottom(self):
        bar = self.conversation.verticalScrollBar()
        bar.setValue(bar.maximum())

    # ---------------------------------------------------------------- busy / notices / model menu
    def _on_ready_changed(self, ok: bool, reason: str):
        self.header.set_connection_notice("" if ok else "引擎未就绪", reason)
        self.empty_state.set_model_gate("" if ok else reason)
        if ok:
            self.controller.refresh_model_catalog()
        self._refresh_aux_busy_buttons()

    def _on_busy_changed(self, busy: bool):
        self.composer.set_running(bool(busy))
        self.composer.ctx_btn.set_compact_enabled(not busy)
        self._refresh_aux_busy_buttons()
        if self.palette.isVisible():
            self.palette.filter_query(self.composer.input_text())

    def _refresh_aux_busy_buttons(self):
        busy = self.controller.is_busy()
        for chrome in (self.settings_head, self.tasks_head):
            chrome["busy_stop"].setVisible(busy)

    def _on_state_notice(self, text: str, warn: bool):
        text = str(text or "")
        self.state_label.setText(text)
        self.state_label.setProperty("level", "warn" if warn else "")
        self.state_label.style().unpolish(self.state_label)
        self.state_label.style().polish(self.state_label)
        self.state_label.setVisible(bool(text))
        self.state_label.setWordWrap(True)
        if warn and self.current_page == self.PAGE_CHAT:
            self.composer.show_notice(text, warn=True)

    def _on_model_label(self, text: str):
        self.composer.model_btn.setText(text or "选择模型")

    def open_model_menu(self):
        menu = QMenu(self)
        items = self.controller.model_menu_items()
        cur_conn, cur_model = self.controller.current_model_pair()
        if not items:
            self.controller.refresh_model_catalog()
            act_wait = menu.addAction("模型目录读取中…（点此打开模型设置）")
            act_wait.triggered.connect(lambda: self.show_page(self.PAGE_SETTINGS, settings_tab="models"))
        else:
            for cid, mid, label in items:
                act = menu.addAction(label)
                act.setCheckable(True)
                act.setChecked(mid == cur_model and (not cur_conn or cid == cur_conn))
                act.triggered.connect(lambda checked=False, m=mid, c=cid: self.controller.switch_model(m, c or None))
        menu.addSeparator()
        open_s = menu.addAction("模型与连接设置（真实测试连接 / 拉取模型）…")
        open_s.triggered.connect(lambda: self.show_page(self.PAGE_SETTINGS, settings_tab="models"))
        pos = self.composer.model_btn.mapToGlobal(self.composer.model_btn.rect().topLeft())
        menu.popup(pos - QPoint(0, menu.sizeHint().height()))

    # ---------------------------------------------------------------- approvals / questions / undo UI
    def _on_approval_presented(self, pending):
        if pending is None:
            if not self.approval_card._submitting:
                self.approval_card.hide()
                self.controller.mark_approval_card_state("", False, False)
            self._sync_decision_visibility()
            return
        self.approval_card.present(pending)
        self.controller.mark_approval_card_state(str(pending.request_id), True, False)
        self._sync_decision_visibility()

    def _on_approval_decided(self, request_id: str, decision: str):
        self.approval_card.show_submitting()
        self.controller.mark_approval_card_state(request_id, True, True)
        if self.controller.undo_active_restore_pending():
            self.controller.answer_restore_approval(request_id, decision)
        else:
            self.controller.answer_approval(request_id, decision)
        self._sync_decision_visibility()

    def _on_approval_receipt(self, text: str, ok: bool):
        if ok:
            self.approval_card.show_receipt(text, True)
            self.controller.mark_approval_card_state("", False, False)
        else:
            self.approval_card.mark_failed(text)
            self.controller.mark_approval_card_state(
                self.approval_card._request_id, True, False)
        self._sync_decision_visibility()

    def _on_approval_error(self, err_text: str):
        self.approval_card.mark_failed(err_text)
        self.controller.mark_approval_card_state(self.approval_card._request_id, True, False)
        self._sync_decision_visibility()

    def _on_question_presented(self, q):
        self._current_question_id = str(getattr(q, "question_id", "") or "")
        self.question_bar.hide()
        self.question_card.present(q, force_focus=False)
        self._sync_decision_visibility()

    def _on_question_answer_requested(self, q, answer: str):
        self.controller.answer_question(q, answer)

    def _on_question_receipt(self, text: str, ok: bool):
        self.question_card.show_receipt(text, ok)
        if ok:
            self.question_bar.hide()
            self._current_question_id = ""
            QTimer.singleShot(1200, self._hide_question_receipt_if_idle)
        self._sync_decision_visibility()

    def _hide_question_receipt_if_idle(self):
        if not self.question_card.has_pending():
            self.question_card.reset()

    def _on_question_error(self, err_text: str):
        self.question_card.mark_failed(err_text)
        self._sync_decision_visibility()

    def _on_question_deferred(self):
        qid = self._current_question_id or str(getattr(self.question_card._question, "question_id", "") or "")
        self.controller.defer_question(qid)
        self.question_card.reset()
        self.question_bar.setVisible(self.controller._active_turn is not None)
        self._sync_decision_visibility()

    def _reopen_question(self):
        self.question_bar.hide()
        self.controller.reopen_deferred_questions()
        self._sync_decision_visibility()

    def _show_undo_confirm(self, text: str):
        self.confirm_strip.present(
            text, self._confirm_undo_execute, confirm_text="确认撤回",
            on_cancel=lambda: self._on_state_notice("已取消撤回，文件保持原样", False))
        self._sync_decision_visibility()

    def _confirm_undo_execute(self):
        self.controller.undo_execute()
        self._sync_decision_visibility()

    def _sync_decision_visibility(self):
        # 卡片布局在 bottom_layout 中自身控制显隐；这里保证窗口高度重算与焦点链稳定
        self.bottom.updateGeometry()
        self.updateGeometry()
        self.apply_responsive()

    # ---------------------------------------------------------------- side question / commands / palette
    def _on_side_show_result(self, value):
        self.side_question_ui.show_result(value)

    def _on_fish_members(self, rows):
        self.fish_panel.set_members(rows)

    def _bind_commands(self):
        c = self.commands

        def cmd_new(call):
            return self._new_session_command_text()

        def cmd_clear(call):
            self._new_session_action()
            return "已清空当前对话视图并开启新会话；此前的会话保留在会话库"

        def cmd_history(call):
            self.open_library()
            return "已打开会话库"

        def cmd_settings(call):
            self.show_page(self.PAGE_SETTINGS)
            return "助手设置"

        def cmd_task(call):
            self.show_page(self.PAGE_TASKS)
            return "任务记录"

        def cmd_attach(call):
            arg = str(getattr(call, "argument", "") or "").strip()
            if arg:
                self.composer.add_paths([arg])
                return f"已尝试加入附件：{Path(arg).name}（仅真实存在的文件会进入附件行）"
            self.composer.pick_attachment()
            return "已打开文件选择窗口"

        def cmd_stop(call):
            was = self.controller.is_busy()
            self.controller.stop_turn()
            return "已发送停止请求，等待回合终态" if was else "当前没有正在运行的回合"

        def cmd_retry(call):
            if self.controller.is_busy():
                return "这一轮还在运行，结束后再重试"
            last_prompt = self._last_user_prompt()
            if not last_prompt:
                return "还没有可以重发的用户消息"
            self.controller.send_user_message(last_prompt, [])
            return "已重新提交上一条用户消息"

        def cmd_model(call):
            arg = str(getattr(call, "argument", "") or "").strip()
            if arg:
                self.controller.switch_model(arg)
                return "已提交模型切换请求（真实 CAS 写入结果见状态行）"
            self.open_model_menu()
            return "请选择要使用的模型"

        def cmd_undo(call):
            self.controller.undo_precheck()
            return "正在核对上一轮的撤回记录…"

        def cmd_plan(call):
            if self.controller.is_busy():
                return "这一轮还在运行，结束后再切计划模式"
            sid = self.controller._session_id
            state = plan_mode_mod.state_of(self.config, sid)
            try:
                if state in (plan_mode_mod.STATE_OFF, plan_mode_mod.STATE_UNREADABLE):
                    plan_mode_mod.enter(self.config, sid)
                    return "已进入计划模式（真实按会话计划档）：下一轮先调研给方案，批准前不写文件、不执行命令"
                plan_mode_mod.leave(self.config, sid)
                return "已退出计划模式：工具回到执行档权限"
            except Exception as exc:
                return f"计划模式切换失败：{exc}"

        def cmd_remember(call):
            self.show_page(self.PAGE_SETTINGS, settings_tab="memory")
            return "已打开真实「记忆」设置页，请在该页确认后写入（命令未自动改记忆库）"

        def cmd_workspace(call):
            ws = self.controller.refresh_workspace_labels()
            from .harness_session import EXEC_TIER_LABELS, exec_tier

            tier = EXEC_TIER_LABELS.get(exec_tier(self.config), exec_tier(self.config))
            return f"当前工作区：{ws or '未指定'}；执行档：{tier}（顶栏「工作区」切目录，权限药丸切档）"

        def cmd_effort(call):
            self.show_page(self.PAGE_SETTINGS, settings_tab="models")
            return "已打开模型设置页；思考档位按具体模型事实在模型页配置"

        def cmd_mode(call):
            from .harness_session import EXEC_TIER_LABELS, exec_tier

            arg = str(getattr(call, "argument", "") or "").strip()
            aliases = {
                "只读": "read-only", "read-only": "read-only",
                "工作区内": "workspace", "workspace": "workspace",
                "完全开放": "host-auto", "host-auto": "host-auto", "开放": "host-auto",
            }
            if not arg:
                cur = exec_tier(self.config)
                return f"当前执行档：{EXEC_TIER_LABELS.get(cur, cur)}（可切换：只读 / 工作区内 / 完全开放）"
            tier = aliases.get(arg)
            if tier is None:
                return f"不认识的执行档「{arg}」；可选：只读 / 工作区内 / 完全开放"
            self.controller.set_execution_tier(tier)
            return f"正在写入执行档「{arg}」…"

        def cmd_compact(call):
            self.controller.compact_context()
            return "已提交压缩请求（真实结果见状态行）"

        def cmd_btw(call):
            arg = str(getattr(call, "argument", "") or "").strip()
            if not arg:
                return "用法：/btw 问题 —— 旁路只读提问，不打断主任务、不进主会话历史"
            ok = self.controller.ask_side_question(arg)
            return "已交给真实旁路只读会话（结果异步回到旁路面板）" if ok else "旁路请求未能启动（原因见状态提示）"

        def cmd_help(call):
            self._preserve_command_input = True
            self.composer.edit.setPlainText("/")
            self.palette.open_with("/")
            self._position_overlays()
            return f"共 {self.palette.total_matched} 条真实命令已展开（↑↓ 选择，Enter 执行或补全）"

        def cmd_locale(call):
            from . import command_center as cc_mod

            return cc_mod.command_locale(str(getattr(call, "argument", "") or ""))

        def cmd_unavailable(call):
            return commands_mod.RUNTIME_DISABLED_REASON

        handlers = {
            "new": cmd_new, "clear": cmd_clear, "history": cmd_history, "settings": cmd_settings,
            "task": cmd_task, "attach": cmd_attach, "stop": cmd_stop, "retry": cmd_retry,
            "model": cmd_model, "undo": cmd_undo, "plan": cmd_plan, "remember": cmd_remember,
            "workspace": cmd_workspace, "effort": cmd_effort, "mode": cmd_mode,
            "compact": cmd_compact, "btw": cmd_btw, "help": cmd_help, "locale": cmd_locale,
            "expert": cmd_unavailable, "workflow": cmd_unavailable,
        }
        for name, fn in handlers.items():
            c.bind(name, fn)
        # 未接线的分支操作（resume / fork / rewind / goal）保持生产 CommandRegistry 官方 unbound 提示，
        # 绝不绑定假成功回调。

    def _last_user_prompt(self) -> str:
        for tv in reversed(list(self._visible_tvs)):
            if tv.prompt:
                return tv.prompt
        return ""

    def _precheck_command(self, parsed) -> str:
        name = parsed.name if parsed.is_known else ""
        if name == "clear":
            if self.controller.is_busy():
                return "这一轮还在运行：先停止或等它结束，才能清空当前视图"
        if name == "undo":
            if self.controller.is_busy():
                return "这一轮还在运行，结束后再撤回文件改动"
        if name == "compact" and self.controller.is_busy():
            return "这一轮还在运行，结束后再压缩上下文"
        return ""

    def handle_command_text(self, text: str, confirm_destructive: bool = False) -> bool:
        text = str(text or "")
        parsed = self.commands.parse(text)
        if not parsed.is_command:
            return False
        self.palette.hide()

        # 裸 /btw：仅当旁路有缓存且收起时本地恢复（不调用模型）；无缓存保持用法提示与原文
        if parsed.name == "btw" and not str(parsed.argument or "").strip():
            if self.side_question_ui.panel.isHidden() and self.side_question_ui.has_cached_history():
                self.side_question_ui.restore()
                self.composer.edit.clear()
                self.composer.adjust_height()
                self._on_state_notice("已从本地缓存展开旁路面板（未调用模型）", False)
                return True

        editor_before = self.composer.input_text()
        owns_input = (not editor_before) or editor_before.startswith(("/", "／")) or editor_before == text
        reason = self._precheck_command(parsed)
        if reason:
            if owns_input:
                self._set_command_input(parsed.text)
            self._on_state_notice(reason, True)
            self.composer.show_notice(reason, warn=True)
            return True

        self._preserve_command_input = False
        outcome = self.commands.invoke(
            parsed, confirm_destructive=confirm_destructive,
            state=commands_mod.CommandState(busy=self.controller.is_busy()),
        )
        if outcome.status == commands_mod.STATUS_NEEDS_CONFIRM and not confirm_destructive:
            if owns_input:
                self._set_command_input("")
            self.confirm_strip.present(
                outcome.message or "确认执行这条命令？",
                lambda p=parsed: self._run_confirmed_command(p),
                confirm_text="确认执行",
                on_cancel=lambda: self._on_state_notice("没有执行，内容保持原样", False),
            )
            self._sync_decision_visibility()
            return True

        self._apply_command_outcome(outcome, owns_input)
        return True

    def _run_confirmed_command(self, parsed):
        self.confirm_strip.reset()
        self._sync_decision_visibility()
        outcome = self.commands.invoke(
            parsed, confirm_destructive=True,
            state=commands_mod.CommandState(busy=self.controller.is_busy()),
        )
        self._apply_command_outcome(outcome, owns_input=True)

    def _apply_command_outcome(self, outcome, owns_input: bool):
        if outcome.status == commands_mod.STATUS_EXECUTED:
            if owns_input and not self._preserve_command_input:
                self._set_command_input("")
            message = outcome.value if isinstance(outcome.value, str) and outcome.value.strip() else (outcome.message or "已执行")
            self.composer.show_notice(message, warn=False)
            if self.current_page != self.PAGE_CHAT:
                self._on_state_notice(message, False)
            else:
                self.state_label.setText(message)
                self.state_label.setVisible(bool(message))
            return
        if owns_input:
            self._set_command_input(outcome.text)
        if outcome.status == commands_mod.STATUS_INCOMPLETE:
            self._palette_muted_for = ""
            self.palette.open_with(outcome.text or "/")
            self._position_overlays()
            self.composer.show_notice("挑一条命令：↑↓ 选择，Tab 补全，Enter 执行，Esc 关闭", warn=False)
            return
        self.palette.hide()
        self.composer.show_notice(outcome.message or outcome.value or "命令未执行", warn=True)

    def _set_command_input(self, text: str):
        self._palette_muted_for = str(text or "")
        self.composer.edit.setPlainText(str(text or ""))
        self.composer.adjust_height()

    def _on_palette_command(self, text: str):
        self.handle_command_text(text)

    def _on_palette_complete(self, text: str):
        self.palette.hide()
        self._set_command_input(text)
        self.composer.edit.setFocus()

    def toggle_command_palette(self):
        if self.palette.isVisible():
            self.palette.hide()
            self._palette_muted_for = self.composer.input_text()
            return
        self._palette_muted_for = ""
        if not self.composer.input_text().startswith("/"):
            self._set_command_input("/")
        self.palette.open_with(self.composer.input_text())
        self.composer.edit.setFocus()
        self._position_overlays()

    def _palette_key_handler(self, key: int) -> bool:
        return bool(self.palette.handle_key(key))

    # ---------------------------------------------------------------- layout & events
    def select_session(self, session_id: str) -> bool:
        sid = str(session_id or "")
        if not sid:
            return False
        return self.controller.switch_session(sid, self.composer.input_text(), self.composer.edit.textCursor().position())

    def _apply_axis_margins(self):
        avail_w = self.conversation.width() or max(600, self.width() - (self.sidebar.width() if self.sidebar.isVisible() else 0))
        margin = max(22, (avail_w - min(900, max(300, avail_w - 44))) // 2)
        self.conversation_layout.setContentsMargins(margin, 18, margin, 16)
        self.bottom_layout.setContentsMargins(margin, 4, margin, 12)
        for ub in self._user_bubbles:
            ub.fit_width(max(320, avail_w - 2 * margin))

    def apply_responsive(self):
        w = self.width()
        show_sidebar = (w >= 980) if self._sidebar_override is None else self._sidebar_override
        self.sidebar.setVisible(show_sidebar)
        self.composer.hint_lab.setVisible(self.current_page == self.PAGE_CHAT and w >= 980)
        self.composer.ctx_btn.setVisible(w >= 680)
        self._apply_axis_margins()
        if hasattr(self, "side_question_ui"):
            self.side_question_ui.fit()
        self._position_overlays()

    def _position_overlays(self):
        if self.palette is None:
            return
        comp_top = self.composer.mapTo(self.right_col, QPoint(0, 0)).y()
        bw = min(900, max(280, self.composer.width()))
        x = max(8, self.composer.mapTo(self.right_col, QPoint(0, 0)).x())
        avail_h = max(120, comp_top - 20)
        self.palette.fit_height(avail_h)
        self.palette.setFixedWidth(bw)
        ph = min(avail_h, max(self.palette.sizeHint().height(), self.palette.layout().sizeHint().height()))
        self.palette.setGeometry(x, max(6, comp_top - ph - 10), bw, ph)
        if self.session_library.isVisible():
            self.session_library.reposition()
            self.session_library.raise_()
        self.palette.raise_()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if hasattr(self, "_edge_resizer"):
            self._edge_resizer.sync()
        self.apply_responsive()

    def showEvent(self, event):
        super().showEvent(event)
        if hasattr(self, "_edge_resizer"):
            self._edge_resizer.sync()
        self.apply_responsive()

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() == QEvent.Type.WindowStateChange:
            self.header.set_maximized(self.isMaximized())
            if hasattr(self, "_edge_resizer"):
                self._edge_resizer.sync()

    def keyPressEvent(self, event: QKeyEvent):
        if self.session_library.isVisible():
            if event.key() == Qt.Key.Key_Escape:
                self.session_library.close_library()
            return
        key = event.key()
        mods = event.modifiers()
        if key == Qt.Key.Key_Escape:
            if self.palette.isVisible():
                self.palette.hide()
                self._palette_muted_for = self.composer.input_text()
                return
            if not self.confirm_strip.isHidden():
                self.confirm_strip.dismiss()
                self._sync_decision_visibility()
                return
            if self.approval_card.has_pending():
                self.approval_card.choose("deny")
                return
            if self.question_card.has_pending():
                self._on_question_deferred()
                return
            if self.current_page != self.PAGE_CHAT:
                self.show_page(self.PAGE_CHAT)
                return
            if self.controller.is_busy():
                self.controller.stop_turn()
                return
        elif key == Qt.Key.Key_N and mods & Qt.KeyboardModifier.ControlModifier:
            self._new_session_action()
            return
        elif key == Qt.Key.Key_B and mods & Qt.KeyboardModifier.ControlModifier:
            self.toggle_sidebar()
            return
        elif key == Qt.Key.Key_K and mods & Qt.KeyboardModifier.ControlModifier:
            self.open_library()
            return
        elif key == Qt.Key.Key_Slash and mods & Qt.KeyboardModifier.ControlModifier:
            self.toggle_command_palette()
            return
        super().keyPressEvent(event)

    def _show_close_busy_confirm(self):
        if self.current_page != self.PAGE_CHAT:
            self.show_page(self.PAGE_CHAT)
        self.confirm_strip.present(
            "当前回合还在运行。点「停止并关闭」会请求停止并关掉窗口（等终态由后端收口）；也可以先最小化窗口让它继续跑。",
            self._stop_and_close_now,
            confirm_text="停止并关闭",
            on_cancel=self._on_close_cancelled,
        )
        self._sync_decision_visibility()

    def _on_close_cancelled(self):
        self._sync_decision_visibility()

    def _stop_and_close_now(self):
        self._close_confirmed = True
        self.controller.stop_turn()
        self.confirm_strip.reset()
        self.close()

    def _release(self) -> bool:
        self._close_confirmed = True
        self.close()
        return True

    def reject(self):
        self.close()

    def done(self, _result: int = 0):
        self.close()

    def closeEvent(self, event):
        if self.controller.is_busy() and not self._close_confirmed:
            self._show_close_busy_confirm()
            event.ignore()
            return
        if not self._closed_once:
            self._closed_once = True
            self._release_committed = True
            try:
                self.controller.save_draft(self.composer.input_text(), self.composer.edit.textCursor().position())
            except Exception:
                pass
            try:
                self._draft_save_timer.stop()
                self.session_library.shutdown()
                self.confirm_strip.reset()
            except Exception:
                pass
            for m in self.findChildren(QMenu):
                m.close()
            self.controller.close_backend()
        event.accept()
        self.finished.emit(0)
        self.deleteLater()
