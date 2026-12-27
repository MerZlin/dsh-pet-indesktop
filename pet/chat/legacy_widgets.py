from __future__ import annotations

import json
import logging
import re
from pathlib import Path

from PySide6.QtCore import QEvent, QPoint, Qt, Signal, QTimer
from PySide6.QtGui import QColor, QFont, QGuiApplication, QMouseEvent, QPainter, QPainterPath, QPalette
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QFrame,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QMenu,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSizeGrip,
    QStyle,
    QSizePolicy,
    QStackedLayout,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from .geometry import best_position_near_pet
from .markdown_view import markdown_to_html
#: 执行卡片的渲染节流（受控执行 v2 §2.7.3：每 100ms 最多一次）。
EXEC_CARD_INTERVAL_MS = 100
from .models import ChatMessage
from .pet_link import PetChatLink
from .prompt import PromptBuilder, load_character_manifest
from .roleplay_state import guard_fragments, thread_fragments
from .screen_access import QtScreenAccess
from .scroll_pin import ScrollPin
from .service import ChatService
from .session_controller import SessionController
from .session_store import SessionStore
from .window_base import ChatWindowView
from .utils import _short_title
from ..context_menus.icons import vector_widget_icon
from . import themes as chat_themes


_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")
_DEFAULT_ACCENT = "#3994ff"


def _safe_color(value: object) -> str:
    value = str(value or "")
    return value if _COLOR_RE.fullmatch(value) else _DEFAULT_ACCENT


def _initial(character_id: str) -> str:
    text = str(character_id or "宠").strip()
    return text[:1].upper() or "宠"


class ChatTitleBar(QFrame):
    """独立聊天窗的自绘标题栏。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("chat-title-bar")
        self._drag_offset: QPoint | None = None
        self._dragging = False

    @staticmethod
    def _global_position(event: QMouseEvent) -> QPoint:
        position = getattr(event, "globalPosition", None)
        if position is not None:
            return position().toPoint()
        return event.globalPos()

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag_offset = self._global_position(event) - self.window().frameGeometry().topLeft()
            self._dragging = True
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if self._dragging and self._drag_offset is not None:
            self.window().move(self._global_position(event) - self._drag_offset)
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        self._dragging = False
        self._drag_offset = None
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            window = self.window()
            if window.isMaximized():
                window.showNormal()
            else:
                window.showMaximized()
            event.accept()
            return
        super().mouseDoubleClickEvent(event)


class MessageBubble(QFrame):
    retry_requested = Signal()
    pin_requested = Signal()  # 右键「钉为记忆」：把气泡原文写进对话全局记忆（pet/chat/memory）

    def __init__(self, role: str, content: str = "", character_id: str = "",
                 parent=None, character_name: str | None = None):
        super().__init__(parent)
        self.role = role
        self.character_id = character_id
        # 角色显示名（用户别名优先，与 modern 窗同一个取法）。空/None = 退回
        # 角色 id —— 那条路径与改动前逐字一致（``_initial(character_id)``）。
        self.character_name = str(character_name or character_id or "")
        self.state = "normal"
        self._raw_text = ""
        self.setObjectName("message-bubble")
        self.setProperty("role", role)
        self.setProperty("state", self.state)
        self.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Minimum)

        root = QHBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(10)

        self.avatar = QLabel("你" if role == "user" else _initial(self.character_name))
        self.avatar.setObjectName("bubble-avatar")
        self.avatar.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.avatar.setFixedSize(34, 34)
        self.avatar.setProperty("role", role)
        root.addWidget(self.avatar, 0, Qt.AlignmentFlag.AlignTop)

        panel = QVBoxLayout()
        panel.setContentsMargins(0, 0, 0, 0)
        panel.setSpacing(5)
        self.meta = QLabel("你" if role == "user" else "桌宠")
        self.meta.setObjectName("bubble-meta")
        panel.addWidget(self.meta)

        self.body = QLabel()
        self.body.setObjectName("bubble-body")
        self.body.setWordWrap(True)
        self.body.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
            | Qt.TextInteractionFlag.TextSelectableByKeyboard)
        self.body.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
        self.body.setFont(QFont("Microsoft YaHei UI", 10))
        self._set_body_text(content)
        panel.addWidget(self.body)

        self.status_label = QLabel()
        self.status_label.setObjectName("bubble-status")
        self.status_label.hide()
        panel.addWidget(self.status_label)

        self.retry_button = QPushButton("重试")
        self.retry_button.setObjectName("retry-button")
        self.retry_button.clicked.connect(self.retry_requested)
        self.retry_button.hide()
        panel.addWidget(self.retry_button, 0, Qt.AlignmentFlag.AlignLeft)
        root.addLayout(panel, 1)

        if role == "user":
            root.setDirection(QHBoxLayout.Direction.RightToLeft)

    def add_exec_card(self, widget) -> None:
        """把执行卡片插进气泡（正文上方）。legacy 气泡的竖排面板是局部变量，按类型找。"""
        root = self.layout()
        target = None
        for index in range(root.count() if root is not None else 0):
            item = root.itemAt(index)
            if item is not None and isinstance(item.layout(), QVBoxLayout):
                target = item.layout()
                break
        if target is None:
            target = root
        if target is not None:
            target.insertWidget(0, widget)

    def _set_body_text(self, text: str) -> None:
        """助手气泡按 Markdown 渲染；所有 chat surface 统一渲染，落盘原文不变。
        用户气泡保持纯文本（用户输入里的 < 符号等不当 HTML 解析）。"""
        self._raw_text = str(text)
        if self.role == "assistant" and text:
            self.body.setTextFormat(Qt.TextFormat.RichText)
            self.body.setText(markdown_to_html(str(text)))
        else:
            self.body.setTextFormat(Qt.TextFormat.PlainText)
            self.body.setText(str(text))

    @property
    def content(self) -> str:
        """原始文本（Markdown 源码）；「钉为记忆」用它，而不是渲染后的 HTML。"""
        return self._raw_text

    def contextMenuEvent(self, event) -> None:
        """气泡右键：「钉为记忆」（modern 窗的工具按钮在 legacy 镜像为右键菜单）。"""
        if not self._raw_text.strip():
            return super().contextMenuEvent(event)
        menu = QMenu(self)
        menu.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        action = menu.addAction("钉为记忆")
        action.triggered.connect(self.pin_requested)
        menu.popup(event.globalPos())

    def set_content(self, text: str) -> None:
        self._set_body_text(text)

    def set_state(self, state: str) -> None:
        self.state = state
        self.setProperty("state", state)
        if state == "streaming":
            self.status_label.setText("正在生成…")
            self.status_label.show()
            self.retry_button.hide()
        elif state == "error":
            self.status_label.setText("本次回复未保存")
            self.status_label.show()
            self.retry_button.show()
        elif state == "stopped":
            self.status_label.setText("已停止生成")
            self.status_label.show()
            self.retry_button.hide()
        else:
            self.status_label.hide()
            self.retry_button.hide()
        self.style().unpolish(self)
        self.style().polish(self)
        self.update()


class ChatComposer(QFrame):
    send_requested = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("chat-composer")
        self._busy = False
        self._ime_composing = False  # 输入法组合中（防止回车误发送）
        root = QVBoxLayout(self)
        root.setContentsMargins(16, 14, 16, 12)
        root.setSpacing(7)

        self.input = QPlainTextEdit()
        self.input.setObjectName("chat-input")
        self.input.setPlaceholderText("和桌宠说点什么…  Enter 发送，Shift+Enter 换行")
        self.input.setMinimumHeight(82)
        self.input.setMaximumHeight(150)
        self.input.installEventFilter(self)
        root.addWidget(self.input)

        footer = QHBoxLayout()
        footer.setContentsMargins(0, 0, 0, 0)
        self.hint = QLabel("内容会保存到当前角色的本地会话")
        self.hint.setObjectName("composer-hint")
        footer.addWidget(self.hint)
        footer.addStretch(1)
        self.send = QPushButton("发送")
        self.send.setObjectName("send-button")
        self.send.setMinimumWidth(92)
        self.send.clicked.connect(self.send_requested)
        footer.addWidget(self.send)
        self.grip = QSizeGrip(self)
        self.grip.setObjectName("composer-size-grip")
        footer.addWidget(self.grip, 0, Qt.AlignmentFlag.AlignBottom)
        root.addLayout(footer)
        self.input.textChanged.connect(self._update_enabled)
        self._update_enabled()

    def eventFilter(self, obj, event):
        # 输入法组合状态跟踪：组合中回车用于上屏候选，不应触发发送
        if event.type() == QEvent.Type.InputMethod:
            self._ime_composing = bool(event.preeditString())
            if event.commitString():
                self._ime_composing = False
        elif obj is self.input and event.type() == QEvent.Type.KeyPress:
            if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter) and not event.modifiers() & Qt.KeyboardModifier.ShiftModifier:
                if getattr(self, "_ime_composing", False):
                    return False  # 交给输入法上屏候选
                self.send_requested.emit()
                return True
        return super().eventFilter(obj, event)

    def _update_enabled(self) -> None:
        self.send.setEnabled(self._busy or bool(self.input.toPlainText().strip()))

    def _flash_hint(self, message: str) -> None:
        """短提示（钉为记忆反馈等）：与 modern 窗 composer._flash_notice 同一形态。"""
        self.hint.setText(message)
        QTimer.singleShot(5000, self.hint, lambda: self.hint.setText("内容会保存到当前角色的本地会话"))

    def set_busy(self, busy: bool) -> None:
        self._busy = bool(busy)
        self.send.setText("停止" if self._busy else "发送")
        self.send.setProperty("busy", self._busy)
        self._update_enabled()
        self.send.style().unpolish(self.send)
        self.send.style().polish(self.send)


class ChatWindow(ChatWindowView, QDialog):
    def __init__(self, config, character_id: str, parent=None, pet_window=None, notifier=None, auth_callback=None):
        super().__init__(parent)
        self.config = config
        self._system_notifier = notifier
        self._auth_callback = auth_callback
        self._screen_access = QtScreenAccess(self)
        self.setObjectName("chat-window")
        self.setWindowTitle("AI 对话")
        # 窗口级图标主题：浅色表面用深灰轮廓图标（rename 按钮等），
        # 避免深色系统 palette 白前景造成白底白图
        self.setProperty("menuStyle", "modern")
        self.setWindowFlags(Qt.WindowType.FramelessWindowHint | Qt.WindowType.Window)
        # 手机式聊天窗尺寸范围：最小 380×620，最大 560×980
        self.setMinimumSize(380, 620)
        self.setMaximumSize(560, 980)
        self.resize(430, 780)
        # 关闭即销毁（与 modern 窗口同款，见 lifecycle.release_window_when_idle）。
        # 刻意不挂 WA_DeleteOnClose：销毁时机由 lifecycle 等 worker 退出后决定。
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, False)
        self._release_scheduled = False
        # 无边框圆角窗：窗口自身透明（QSS #chat-window 背景同步置 transparent），
        # 只显示圆角的 phone-shell，去掉窗外一圈方形背景（深色系统下是黑框）
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAutoFillBackground(False)

        self.settings = config.chat_settings()
        self.prompt_builder = PromptBuilder(Path(__file__).resolve().parents[2] / "assets" / "characters")
        self.store = SessionStore(config.dir, getattr(config, "instance_id", ""))
        self._controller = SessionController(self, character_id)
        self.service = ChatService(parent=self)
        self.service.set_memory_extract_hook(self._controller.schedule_memory_extract)
        self.pet_link = PetChatLink(pet_window)
        self._bubble: MessageBubble | None = None
        self._bubbles: list[MessageBubble] = []
        # 历史分页状态 + 批量加载守卫（与 modern 窗口同款）
        self._hidden_count = 0
        self._load_earlier_row: QPushButton | None = None
        self._bulk_loading = 0
        # prepend 视口锚点（与 modern 窗口同款）
        self._prepend_anchor: tuple | None = None
        # 跟随输出（与 modern 窗口同款）：用户上翻阅读后 ``_stream_follow_output``
        # 置 False，之后任何贴底（含已排上的迟到一拍）都不许动视口。
        # ``_scroll_pin_timer`` 是窗口级的一个可取消、可合并计时器。
        self._stream_follow_output = True
        self._auto_scrolling = False
        self._scroll_pin_timer = ScrollPin(self, self._apply_bottom)
        self._text = ""
        self.accent_color = _DEFAULT_ACCENT
        self._base_accent = _DEFAULT_ACCENT
        self._bg_pixmap = None
        self._bg_theme = None
        self._bg_value = ""
        self._bg_scaled = None
        self._bg_scaled_size = None
        # 角色显示名：用户别名优先（与 modern 窗 widgets.py 同一条取法，不另立规则）。
        # 角色包里的 manifest 名要等 ``_apply_character_theme`` 读包时才补得上，
        # 这里先按别名/id 落地，标题与头像即便在那一刻也不空白。
        self.character_name = self.config.character_alias(self.character_id) or self.character_id
        self._character_manifest: dict = {}
        self.follow_pet = bool(config.get("chat_follow_pet", False))
        self._follow_pet_window = None
        self._follow_reposition_timer = QTimer(self)
        self._follow_reposition_timer.setSingleShot(True)
        self._follow_reposition_timer.setInterval(40)
        self._follow_reposition_timer.timeout.connect(self._reposition_after_pet_move)

        self._build()
        self._connect()
        self._apply_character_theme()
        self._refresh_sessions()
        self._load()
        self._style()
        self.set_follow_pet(self.follow_pet, persist=False)

    def set_follow_pet(self, enabled: bool, persist: bool = True) -> None:
        self.follow_pet = bool(enabled)
        self.follow_button.blockSignals(True)
        self.follow_button.setChecked(self.follow_pet)
        self.follow_button.blockSignals(False)
        if persist:
            self.config.set("chat_follow_pet", self.follow_pet)
            self.config.save()
        self.set_pet_window(self.pet_link.pet_window)
        if self.follow_pet and self.isVisible():
            self.position_near_pet()

    def position_near_pet(self, pet_window=None, gap: int = 14) -> None:
        """Place the phone chat window beside the visible pet bounds."""
        pet = pet_window or self.pet_link.pet_window
        if pet is None:
            return
        if pet_window is not None:
            self.set_pet_window(pet_window)
        elif self.follow_pet and self._follow_pet_window is None:
            self.set_pet_window(pet)

        visible_bounds = getattr(pet, "visible_content_rect", None)
        pet_rect = visible_bounds() if callable(visible_bounds) else pet.frameGeometry()
        if pet_rect.isNull() or not pet_rect.isValid():
            pet_rect = pet.frameGeometry()
        screen = QGuiApplication.screenAt(pet_rect.center())
        if screen is None:
            screen = self.screen() or QGuiApplication.primaryScreen()
        if screen is None:
            return

        available = screen.availableGeometry()
        size = self.frameGeometry().size()
        self.move(best_position_near_pet(pet_rect, size, available, gap))

    def _build(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(8, 8, 8, 8)
        outer.setSpacing(0)
        self.phone_shell = QFrame(self)
        self.phone_shell.setObjectName("phone-shell")
        self.phone_shell.setAutoFillBackground(True)
        outer.addWidget(self.phone_shell)

        root = QVBoxLayout(self.phone_shell)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        self.title_bar = ChatTitleBar(self.phone_shell)
        title_layout = QHBoxLayout(self.title_bar)
        title_layout.setContentsMargins(22, 14, 16, 12)
        title_layout.setSpacing(12)
        self.avatar_label = QLabel(_initial(self.character_name))
        self.avatar_label.setObjectName("avatar-label")
        self.avatar_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.avatar_label.setFixedSize(42, 42)
        title_layout.addWidget(self.avatar_label)
        title_text = QVBoxLayout()
        title_text.setSpacing(1)
        self.title_label = QLabel(f"{self.character_name} · AI 对话")
        self.title_label.setObjectName("title-label")
        self.subtitle_label = QLabel("陪伴式对话空间")
        self.subtitle_label.setObjectName("subtitle-label")
        title_text.addWidget(self.title_label)
        title_text.addWidget(self.subtitle_label)
        title_layout.addLayout(title_text)
        title_layout.addStretch(1)
        self.pin_button = QToolButton()
        self.pin_button.setObjectName("window-pin-button")
        self.pin_button.setIcon(vector_widget_icon(self.pin_button, "pin", 16))
        self.pin_button.setToolTip("窗口置顶")
        self.pin_button.setAccessibleName("切换聊天窗口置顶")
        self.pin_button.setCheckable(True)
        self.pin_button.setChecked(bool(self.config.get("chat_always_on_top", False)))
        title_layout.addWidget(self.pin_button)
        self.minimize_button = QToolButton()
        self.minimize_button.setObjectName("window-minimize-button")
        self.minimize_button.setIcon(self.style().standardIcon(QStyle.StandardPixmap.SP_TitleBarMinButton))
        self.minimize_button.setToolTip("最小化")
        self.minimize_button.setAccessibleName("最小化聊天窗口")
        self.close_button = QToolButton()
        self.close_button.setObjectName("window-close-button")
        self.close_button.setIcon(self.style().standardIcon(QStyle.StandardPixmap.SP_TitleBarCloseButton))
        self.close_button.setToolTip("关闭")
        self.close_button.setAccessibleName("关闭聊天窗口")
        title_layout.addWidget(self.minimize_button)
        title_layout.addWidget(self.close_button)
        root.addWidget(self.title_bar)

        context = QFrame(self.phone_shell)
        context.setObjectName("chat-context-bar")
        context_layout = QVBoxLayout(context)
        context_layout.setContentsMargins(16, 10, 16, 10)
        context_layout.setSpacing(7)

        context_top = QHBoxLayout()
        context_top.setContentsMargins(0, 0, 0, 0)
        context_top.setSpacing(7)
        self.status_dot = QLabel("●")
        self.status_dot.setObjectName("status-dot")
        context_top.addWidget(self.status_dot)
        self.status = QLabel("就绪")
        self.status.setObjectName("status-label")
        context_top.addWidget(self.status)
        self.provider_label = QLabel(self.settings.active_config.name)
        self.provider_label.setObjectName("provider-label")
        context_top.addWidget(self.provider_label)
        context_top.addStretch(1)
        self.follow_button = QToolButton()
        self.follow_button.setObjectName("follow-pet-button")
        self.follow_button.setText("\u8ddf\u968f\u684c\u5ba0")
        self.follow_button.setCheckable(True)
        self.follow_button.setChecked(self.follow_pet)
        self.follow_button.setToolTip("\u804a\u5929\u7a97\u53e3\u8ddf\u968f\u684c\u5ba0\u79fb\u52a8")
        self.follow_button.setAccessibleName("\u804a\u5929\u7a97\u8ddf\u968f\u684c\u5ba0")
        context_top.addWidget(self.follow_button)
        context_layout.addLayout(context_top)

        context_bottom = QHBoxLayout()
        context_bottom.setContentsMargins(0, 0, 0, 0)
        context_bottom.setSpacing(6)
        self.session_caption = QLabel("会话")
        self.session_caption.setObjectName("context-caption")
        context_bottom.addWidget(self.session_caption)
        self.session_combo = QComboBox()
        self.session_combo.setObjectName("session-combo")
        session_view = self.session_combo.view()
        session_view.setObjectName("session-list")
        # Windows 上 QComboBox 弹出列表不完全跟随 QSS 配色，
        # 这里直接给控件和视图设置调色板，保证浅色主题下可读。
        self._apply_session_palette(self.session_combo)
        self._apply_session_palette(session_view)
        self.session_combo.setMinimumWidth(0)
        self.session_combo.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        context_bottom.addWidget(self.session_combo, 1)
        self.new_session_button = QToolButton(self.phone_shell)
        self.new_session_button.setObjectName("new-session-button")
        self.new_session_button.setIcon(vector_widget_icon(self.new_session_button, "add", 15))
        self.new_session_button.setToolTip("新建会话")
        self.new_session_button.setAccessibleName("新建会话")
        self.rename_session_button = QToolButton(self.phone_shell)
        self.rename_session_button.setObjectName("rename-session-button")
        self.rename_session_button.setIcon(vector_widget_icon(self.rename_session_button, "rename", 15))
        self.rename_session_button.setToolTip("重命名当前会话")
        self.rename_session_button.setAccessibleName("重命名当前会话")
        self.delete_session_button = QToolButton(self.phone_shell)
        self.delete_session_button.setObjectName("delete-session-button")
        self.delete_session_button.setIcon(vector_widget_icon(self.delete_session_button, "remove", 15))
        self.delete_session_button.setToolTip("删除当前会话")
        self.delete_session_button.setAccessibleName("删除当前会话")
        self.clear_button = QToolButton(self.phone_shell)
        self.clear_button.setObjectName("clear-session-button")
        self.clear_button.setIcon(vector_widget_icon(self.clear_button, "clear", 15))
        self.clear_button.setToolTip("清空当前会话")
        self.clear_button.setAccessibleName("清空当前会话")
        context_bottom.addWidget(self.new_session_button)
        context_bottom.addWidget(self.rename_session_button)
        context_bottom.addWidget(self.delete_session_button)
        context_bottom.addWidget(self.clear_button)
        context_layout.addLayout(context_bottom)
        root.addWidget(context)

        self.scroll = QScrollArea()
        self.scroll.setObjectName("message-scroll")
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.message_view = QWidget()
        self.message_stack = QStackedLayout(self.message_view)
        self.empty_page = QWidget()
        empty_layout = QVBoxLayout(self.empty_page)
        empty_layout.setContentsMargins(28, 80, 28, 80)
        empty_layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty_state = QLabel("先从一句问候开始吧\n我会在这里陪你聊天、记录和思考")
        self.empty_state.setObjectName("empty-state")
        self.empty_state.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty_state.setWordWrap(True)
        empty_layout.addWidget(self.empty_state)
        self.timeline_host = QWidget()
        self.message_host_layout = QVBoxLayout(self.timeline_host)
        self.message_host_layout.setContentsMargins(22, 24, 22, 24)
        self.message_host_layout.setSpacing(16)
        self.message_host_layout.addStretch(1)
        self.message_stack.addWidget(self.empty_page)
        self.message_stack.addWidget(self.timeline_host)
        self.scroll.setWidget(self.message_view)
        self.scroll.setAutoFillBackground(True)
        root.addWidget(self.scroll, 1)

        self.composer = ChatComposer(self)
        self.input = self.composer.input
        self.send = self.composer.send
        root.addWidget(self.composer)

        self.title = self.title_label
        self._set_empty_state(True)

    def _connect(self) -> None:
        self.minimize_button.clicked.connect(self.showMinimized)
        self.close_button.clicked.connect(self.close)
        self.pin_button.clicked.connect(self.toggle_always_on_top)
        self.new_session_button.clicked.connect(self.new_session)
        self.rename_session_button.clicked.connect(self.rename_current_session)
        self.delete_session_button.clicked.connect(self.delete_current_session)
        self.clear_button.clicked.connect(self.clear_session)
        self.follow_button.toggled.connect(self.set_follow_pet)
        self.session_combo.currentIndexChanged.connect(self._on_session_changed)
        self.composer.send_requested.connect(self.send_message)
        # prepend 锚定：加载更早消息后内容高度异步变化时追平视口
        self.scroll.verticalScrollBar().rangeChanged.connect(self._on_scroll_range_changed)
        # 用户上翻阅读时暂停自动滚底（与 modern 窗口同款）
        self.scroll.verticalScrollBar().valueChanged.connect(self._on_scroll_value_changed)
        self.service.started.connect(self._started)
        self.service.delta.connect(self._delta)
        self.service.activity.connect(self._activity)
        self.service.finished.connect(self._finished)
        self.service.discarded.connect(self._controller.discard_reply)
        self.service.error.connect(self._error)
        self.service.stopped.connect(self._stopped)
        # 受控执行 v2 §2.7.3：执行卡片（与 widgets.py 同款：100ms 节流 + 有界队列）。
        self._exec_deck = None
        self._exec_cards: dict = {}
        self._exec_timer = QTimer(self)
        self._exec_timer.setInterval(EXEC_CARD_INTERVAL_MS)
        self._exec_timer.timeout.connect(self._drain_exec_cards)
        try:
            from .exec_card import card_bus

            card_bus().signal.connect(self._exec_snapshot, Qt.ConnectionType.QueuedConnection)
        except Exception:  # noqa: BLE001 - 卡片只是展示层，失败不影响对话
            logging.getLogger(__name__).exception("执行卡片总线接线失败")

    # ---- 执行卡片（受控执行 v2 §2.7.3） ---------------------------------

    def _exec_snapshot(self, snapshot) -> None:
        from .exec_card import ExecCardDeck

        owner = str(getattr(snapshot, "session_id", "") or "")
        current = str(getattr(getattr(self, "session", None), "session_id", "") or "")
        if owner and owner != current:
            return  # 别的窗口的会话：卡片不串窗
        if self._exec_deck is None:
            self._exec_deck = ExecCardDeck()
        ready = self._exec_deck.apply(snapshot)
        if ready is not None:
            self._render_exec_card(*ready)
        if not self._exec_timer.isActive():
            self._exec_timer.start()

    def _drain_exec_cards(self) -> None:
        if self._exec_deck is None:
            self._exec_timer.stop()
            return
        ready = self._exec_deck.drain()
        if ready is None:
            self._exec_timer.stop()
            return
        self._render_exec_card(*ready)

    def _render_exec_card(self, key: str, snapshot) -> None:
        from .exec_card import ExecTaskCard

        card = self._exec_cards.get(key)
        if card is None:
            bubble = self._bubble
            if bubble is None:
                return
            card = ExecTaskCard()
            self._exec_cards[key] = card
            bubble.add_exec_card(card.widget)
        card.apply(snapshot)
        # legacy 面没有 modern 的会话高度调解器：直接跟随视口（与工具状态行同款）。
        self._bottom()

    def _style(self) -> None:
        try:
            stylesheet = (Path(__file__).with_name("legacy_styles.qss")).read_text(encoding="utf-8")
            self._bg_pixmap = self._resolve_bg_pixmap()
            self._bg_scaled = None
            self._set_background_surface_transparency(self._bg_pixmap is not None)
            if self._bg_pixmap is not None:
                overlay_theme = self._bg_theme or {"accent": self._base_accent, "dark": False}
                self.accent_color = overlay_theme["accent"]
                stylesheet += chat_themes.build_overlay_qss(overlay_theme)
            else:
                self.accent_color = self._base_accent
            self.setStyleSheet(stylesheet.replace("@ACCENT@", self.accent_color))
        except OSError:
            pass
        self._apply_avatar_style(self.avatar_label, self.accent_color)
        self._apply_session_palette(self.session_combo)
        self._apply_session_palette(self.session_combo.view())
        for bubble in self._bubbles:
            self._apply_avatar_style(bubble.avatar, self.accent_color if bubble.role == "assistant" else "#2b75d6")
        self.update()

    def _set_background_surface_transparency(self, enabled: bool) -> None:
        """Let the wallpaper show through the classic scroll viewport."""
        for widget in (
            self.phone_shell, self.scroll, self.scroll.viewport(), self.message_view,
            self.empty_page, self.timeline_host,
        ):
            widget.setAutoFillBackground(not enabled)

    def _resolve_bg_pixmap(self):
        return self._read_background("chat_background", chat_themes.resolve_background_pixmap)

    @staticmethod
    def _apply_session_palette(widget: QWidget) -> None:
        """Keep the session selector readable on light and dark host palettes."""
        palette = widget.palette()
        dark_text = QColor("#1f2937")
        disabled_text = QColor("#9ca3af")
        white = QColor("#ffffff")
        highlight = QColor("#e7f1ff")

        for group in (
            QPalette.ColorGroup.Active,
            QPalette.ColorGroup.Inactive,
            QPalette.ColorGroup.Disabled,
        ):
            text = disabled_text if group == QPalette.ColorGroup.Disabled else dark_text
            palette.setColor(group, QPalette.ColorRole.WindowText, text)
            palette.setColor(group, QPalette.ColorRole.Text, text)
            palette.setColor(group, QPalette.ColorRole.ButtonText, text)
            palette.setColor(group, QPalette.ColorRole.Base, white)
            palette.setColor(group, QPalette.ColorRole.Button, white)
            palette.setColor(group, QPalette.ColorRole.Window, white)
            palette.setColor(group, QPalette.ColorRole.Highlight, highlight)
            palette.setColor(group, QPalette.ColorRole.HighlightedText, dark_text)

        widget.setPalette(palette)
        widget.setAutoFillBackground(True)

    def _apply_avatar_style(self, label: QLabel, color: str) -> None:
        label.setStyleSheet(f"background-color: {color}; color: #ffffff; border-radius: {label.width() // 2}px;")

    def _apply_character_theme(self) -> None:
        root = Path(__file__).resolve().parents[2] / "assets" / "characters"
        self._character_manifest = load_character_manifest(root, self.character_id)
        chat = self._character_manifest.get("chat", {})
        chat = chat if isinstance(chat, dict) else {}
        # 显示名口径与 modern 窗（``widgets.py::_apply_character_theme``）**同一个**：
        # 用户别名 > 角色包 manifest name > 角色 id。issue #370 报的就是这里少了第一档。
        alias = self.config.character_alias(self.character_id)
        self.character_name = alias or str(
            self._character_manifest.get("name") or chat.get("name") or self.character_id)
        self.accent_color = _safe_color(chat.get("theme_color"))
        self._base_accent = self.accent_color
        self.title_label.setText(f"{self.character_name} · AI 对话")
        initial = _initial(self.character_name)
        self.avatar_label.setText(initial)
        # 已经在屏上的消息气泡跟着改名走：顶栏换了名字、底下气泡还顶着旧首字母
        # 就是同一个 bug 的另一种样子（``refresh_settings`` 不重载消息，只重跑本段）。
        for bubble in getattr(self, "_bubbles", ()):
            if getattr(bubble, "role", "") != "user":
                bubble.avatar.setText(initial)
        self._apply_avatar_style(self.avatar_label, self.accent_color)

    def _prepend(self, role: str, text: str) -> MessageBubble:
        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        bubble = MessageBubble(role, text, self.character_id, character_name=self.character_name)
        bubble.pin_requested.connect(lambda bubble=bubble: self._pin_bubble(bubble))
        self._apply_avatar_style(bubble.avatar, self.accent_color if role == "assistant" else "#2b75d6")
        if role == "user":
            row.addStretch(1)
            row.addWidget(bubble)
        else:
            row.addWidget(bubble)
            row.addStretch(1)
        index = 1 if self._load_earlier_row is not None else 0
        self.message_host_layout.insertLayout(index, row)
        self._bubbles.insert(0, bubble)
        self._set_bubble_width(bubble)
        return bubble

    def _set_empty_state(self, empty: bool) -> None:
        self.message_stack.setCurrentWidget(self.empty_page if empty else self.timeline_host)
        self.empty_state.setVisible(empty)

    def _add(self, role: str, text: str) -> MessageBubble:
        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        bubble = MessageBubble(role, text, self.character_id, character_name=self.character_name)
        bubble.pin_requested.connect(lambda bubble=bubble: self._pin_bubble(bubble))
        self._apply_avatar_style(bubble.avatar, self.accent_color if role == "assistant" else "#2b75d6")
        if role == "user":
            row.addStretch(1)
            row.addWidget(bubble)
        else:
            row.addWidget(bubble)
            row.addStretch(1)
        self.message_host_layout.insertLayout(max(0, self.message_host_layout.count() - 1), row)
        self._bubbles.append(bubble)
        self._set_empty_state(False)
        if self._bulk_loading:
            # 批量加载：每条只设自己的宽度，全量刷新由批量末尾统一做一次
            self._set_bubble_width(bubble)
        else:
            self._update_bubble_widths()
        return bubble

    def _set_bubble_width(self, bubble: MessageBubble) -> None:
        bubble.setMaximumWidth(max(320, int(self.scroll.viewport().width() * 0.72)))

    def _project_sessions(self, sessions) -> None:
        self.session_combo.blockSignals(True)
        self.session_combo.clear()
        selected = -1
        for index, session in enumerate(sessions):
            self.session_combo.addItem(_short_title(session), session.session_id)
            # 设置列表项前景色：让会话标题在浅色弹层中清晰可读
            self.session_combo.setItemData(index, QColor("#1f2937"), Qt.ItemDataRole.ForegroundRole)
            if session.session_id == self.session.session_id:
                selected = index
        if selected < 0:
            selected = 0
        self.session_combo.setCurrentIndex(selected)
        self.session_combo.blockSignals(False)
        self.session_combo.setToolTip(f"当前会话：{self.session.session_id[:8]}")

    def _on_session_changed(self, index: int) -> None:
        if index < 0:
            return
        self.select_session(str(self.session_combo.itemData(index)))

    def rename_current_session(self) -> None:
        """重命名当前会话（与新版窗口一致的交互：输入框预填当前标题）。"""
        session_id = self._current_session_id()
        title, accepted = QInputDialog.getText(
            self, "重命名会话", "会话名称", text=_short_title(self.session),
        )
        if not accepted:
            return
        self._controller.update_session_labels((session_id,), title=str(title).strip()[:60])
        self._refresh_sessions()

    def _refresh_provider_label(self) -> None:
        self.provider_label.setText(self.settings.active_config.name)

    def _clear_remember_input(self) -> None:
        self.input.clear()

    def _after_remember_command(self) -> None:
        self._bottom()

    def _send_input(self, text: str) -> None:
        if self._reply_pending():
            return
        if self._controller.commit_user_message(text, text):
            self.input.clear()
            self._begin_generation(text)

    def _show_memory_pin_notice(self, notice: str) -> None:
        self.composer._flash_hint(notice)

    def _after_generation_submit(self, _config, _roleplay_on, _summary) -> None:
        self._bottom(always=True)

    def _activity(self, request_id: str, kind: str, text: str) -> None:
        # 经典窗口只在状态栏提示思考/联网进度，思维链不进正文
        if request_id != self._active_request_id or self._text:
            return
        self.status.setText("深度思考中…" if kind == "reasoning" else str(text).strip()[:30])

    def _delta(self, request_id: str, text: str) -> None:
        if request_id != self._active_request_id:
            return
        # 每次 delta 只更新文本；若用户停留在底部则跟随滚动
        follow_output = self._is_near_bottom()
        self._text += text
        if self._bubble:
            self._bubble.set_content(self._text)
            self._bubble.set_state("streaming")
        self.status.setText("生成中…")
        self.pet_link.streaming(self._text)
        if follow_output:
            self._bottom()

    def _finished(self, request_id: str, text: str) -> None:
        if not self._controller.begin_reply_settlement(request_id):
            return
        follow_output = self._is_near_bottom()
        self._controller.complete_reply(request_id, ChatMessage("assistant", text),
                                        follow_output=lambda: follow_output)

    def _render_error(self, text: str) -> None:
        if self._bubble:
            self._bubble.set_content("请求失败：" + str(text))
            self._bubble.set_state("error")

    def _render_stopped_reply(self) -> None:
        if self._bubble:
            if self._text:
                self._bubble.set_content(self._text)
                self._bubble.set_state("stopped")
            else:
                self._remove_bubble(self._bubble)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._update_bubble_widths()
