from __future__ import annotations

import json
import logging
import re
import uuid
from pathlib import Path

from PySide6.QtCore import QEvent, QPoint, QRectF, Qt, Signal, QTimer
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
from .lifecycle import release_window_when_idle
from .markdown_view import markdown_to_html
from .agent_tools import build_agent_runtime
#: 执行卡片的渲染节流（受控执行 v2 §2.7.3：每 100ms 最多一次）。
EXEC_CARD_INTERVAL_MS = 100
from .memory import (
    ChatMemory, MemoryPayload, memory_payload, parse_remember_command, reject_notice,
)
from .memory_extract import schedule_extraction
from .models import ChatMessage
from .pet_link import PetChatLink
from .prompt import PromptBuilder, load_character_manifest, roleplay_inputs
from .roleplay_state import explicit_clear, guard_fragments, sync_session, thread_fragments
from .thought_style import thought_mode
from .service import ChatService
from .session_store import SessionStore
from .utils import _short_title
from ..context_menus.icons import vector_widget_icon
from ..window_alerts import quiet_suppressed
from . import themes as chat_themes


_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")
_DEFAULT_ACCENT = "#3994ff"

# 历史消息分页（与 modern widgets.py 同款）：首屏只渲染最新一页
_PAGE_SIZE = 50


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

    def __init__(self, role: str, content: str = "", character_id: str = "", parent=None):
        super().__init__(parent)
        self.role = role
        self.character_id = character_id
        self.state = "normal"
        self._raw_text = ""
        self.setObjectName("message-bubble")
        self.setProperty("role", role)
        self.setProperty("state", self.state)
        self.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Minimum)

        root = QHBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(10)

        self.avatar = QLabel("你" if role == "user" else _initial(character_id))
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


class ChatWindow(QDialog):
    def __init__(self, config, character_id: str, parent=None, pet_window=None, notifier=None, auth_callback=None):
        super().__init__(parent)
        self.config = config
        self.character_id = str(character_id)
        self._system_notifier = notifier
        self._auth_callback = auth_callback
        # 屏幕感知：与 modern 窗口共用 widgets.QtScreenAccess（GUI marshal 抓屏）。
        from .widgets import QtScreenAccess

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
        self.session = self._get_session()
        self.service = ChatService(parent=self)
        self.service.memory_extract_hook = self._schedule_memory_extract
        self.pet_link = PetChatLink(pet_window)
        self._bubble: MessageBubble | None = None
        self._bubbles: list[MessageBubble] = []
        # 历史分页状态 + 批量加载守卫（与 modern 窗口同款）
        self._hidden_count = 0
        self._load_earlier_row: QPushButton | None = None
        self._bulk_loading = 0
        # prepend 视口锚点（与 modern 窗口同款）
        self._prepend_anchor: tuple | None = None
        self._text = ""
        self._active_request_id: str | None = None
        self._last_user_text = ""
        #: 本轮待答用户消息的 message_id（提示词边界/审计 turn 的固定锚点）
        self._turn_user_id = ""
        self.accent_color = _DEFAULT_ACCENT
        self._base_accent = _DEFAULT_ACCENT
        self._bg_pixmap = None
        self._bg_theme = None
        self._bg_value = ""
        self._bg_scaled = None
        self._bg_scaled_size = None
        self.character_name = self.character_id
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

    def set_pet_window(self, pet_window=None) -> None:
        old = self._follow_pet_window
        if old is not None and hasattr(old, "remove_position_listener"):
            old.remove_position_listener(self._on_pet_moved)
        self._follow_pet_window = None
        self.pet_link.set_window(pet_window)
        if self.follow_pet and pet_window is not None and hasattr(pet_window, "add_position_listener"):
            pet_window.add_position_listener(self._on_pet_moved)
            self._follow_pet_window = pet_window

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

    def _on_pet_moved(self, _pet=None) -> None:
        if self.follow_pet and self.isVisible() and not self._follow_reposition_timer.isActive():
            self._follow_reposition_timer.start()

    def _reposition_after_pet_move(self) -> None:
        if self.follow_pet and self.isVisible():
            self.position_near_pet()

    def toggle_always_on_top(self) -> None:
        on = self.pin_button.isChecked()
        self.config.set("chat_always_on_top", on)
        self.config.save()
        self.set_chat_always_on_top(on)

    def set_chat_always_on_top(self, on: bool) -> None:
        """切换聊天窗置顶；保留位置、尺寸与可见/激活状态。"""
        was_visible = self.isVisible()
        was_active = self.isActiveWindow()
        geometry = self.geometry()
        self.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, bool(on))
        self.setGeometry(geometry)
        if was_visible:
            self.show()
            if was_active:
                self.activateWindow()
        self.pin_button.blockSignals(True)
        self.pin_button.setChecked(bool(on))
        self.pin_button.blockSignals(False)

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

    def _get_session(self):
        # 只整份加载最近一条（元信息排的序），不全量反序列化该角色所有会话。
        session = self.store.latest(self.character_id)
        return session if session is not None else self._new_session()

    def _new_session(self):
        session = self.store.create(
            self.character_id,
            self.settings.active_provider,
            self.prompt_builder.effective_system_prompt(self.settings, self.character_id),
        )
        self.store.save(session)
        return session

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
        self.avatar_label = QLabel(_initial(self.character_id))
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
        self.service.started.connect(self._started)
        self.service.delta.connect(self._delta)
        self.service.activity.connect(self._activity)
        self.service.finished.connect(self._finished)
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
        self._bg_value = str(self.config.get("chat_background", "") or "").strip()
        try:
            opacity = int(self.config.get("chat_background_opacity", 100))
        except (TypeError, ValueError):
            opacity = 100
        self._bg_opacity = max(10, min(100, opacity)) / 100.0
        fill = str(self.config.get("chat_background_fill", "cover") or "cover")
        self._bg_fill = fill if fill in {"cover", "contain", "stretch"} else "cover"
        self._bg_theme = (
            chat_themes.get_theme(self._bg_value[8:])
            if self._bg_value.startswith("builtin:") else None
        )
        return chat_themes.resolve_background_pixmap(self._bg_value)

    def paintEvent(self, event) -> None:  # noqa: N802
        if self._bg_pixmap is None:
            return super().paintEvent(event)
        target = self.phone_shell.geometry()
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        clip = QPainterPath()
        clip.addRoundedRect(QRectF(target), 20.0, 20.0)
        painter.setClipPath(clip)
        painter.fillPath(clip, QColor("#ffffff"))
        if self._bg_scaled is None or self._bg_scaled_size != target.size():
            self._bg_scaled = chat_themes.scale_background_pixmap(
                self._bg_pixmap, target.width(), target.height(), self._bg_fill,
            )
            self._bg_scaled_size = target.size()
        focus = chat_themes.background_focus_rect(
            self._bg_theme, self.config.get('chat_bg_crops', {}), self._bg_value,
        )
        x, y = chat_themes.background_draw_offset(
            target.x(), target.y(), target.width(), target.height(),
            self._bg_scaled.width(), self._bg_scaled.height(), focus, self._bg_fill,
        )
        painter.setOpacity(self._bg_opacity)
        painter.drawPixmap(x, y, self._bg_scaled)
        painter.setOpacity(1.0)
        if self._bg_theme is not None:
            painter.fillPath(clip, QColor(*chat_themes.scrim_rgba(self._bg_theme)))
        painter.end()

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
        self.character_name = str(self._character_manifest.get("name") or chat.get("name") or self.character_id)
        self.accent_color = _safe_color(chat.get("theme_color"))
        self._base_accent = self.accent_color
        self.title_label.setText(f"{self.character_name} · AI 对话")
        self.avatar_label.setText(_initial(self.character_id))
        self._apply_avatar_style(self.avatar_label, self.accent_color)

    def _load(self) -> None:
        self._clear_message_rows()
        messages = self.session.messages
        self._hidden_count = max(0, len(messages) - _PAGE_SIZE)
        self._bulk_loading += 1
        try:
            if self._hidden_count:
                self._insert_load_earlier_row()
            for message in messages[-_PAGE_SIZE:]:
                self._add(message.role, message.content)
        finally:
            self._bulk_loading -= 1
        self._set_empty_state(not messages)
        # 批量结束统一一次全量宽度刷新（批量期间每条只设自己的宽度，消 O(n²)）
        self._update_bubble_widths()
        self._bottom()

    def _insert_load_earlier_row(self) -> None:
        row = QPushButton(self.timeline_host)
        row.setObjectName("load-earlier-button")
        row.setCursor(Qt.CursorShape.PointingHandCursor)
        row.clicked.connect(self._load_earlier)
        self.message_host_layout.insertWidget(0, row, 0, Qt.AlignmentFlag.AlignHCenter)
        self._load_earlier_row = row
        self._update_load_earlier_row()

    def _update_load_earlier_row(self) -> None:
        if self._load_earlier_row is not None:
            self._load_earlier_row.setText(f"加载更早消息（还有 {self._hidden_count} 条）")

    def _remove_load_earlier_row(self) -> None:
        row = self._load_earlier_row
        self._load_earlier_row = None
        if row is not None:
            self.message_host_layout.removeWidget(row)
            row.deleteLater()

    def _load_earlier(self) -> None:
        """把再往前一页插入到已有气泡之上；视口锚定在原第一条，不滚回底部。"""
        if self._hidden_count <= 0:
            return
        messages = self.session.messages
        start = max(0, self._hidden_count - _PAGE_SIZE)
        chunk = messages[start:self._hidden_count]
        anchor = self._bubbles[0] if self._bubbles else None
        anchor_y = anchor.y() if anchor is not None else 0
        old_value = self.scroll.verticalScrollBar().value()
        self._bulk_loading += 1
        try:
            for message in reversed(chunk):
                self._prepend(message.role, message.content)
            self._hidden_count = start
            if self._hidden_count:
                self._update_load_earlier_row()
            else:
                self._remove_load_earlier_row()
        finally:
            self._bulk_loading -= 1
        self._set_empty_state(False)
        self._update_bubble_widths()
        if anchor is not None:
            # 视口锚定（与 modern 同款）：内容高度异步继续长时由 rangeChanged 追平
            self._prepend_anchor = (anchor, anchor_y - old_value)
            QTimer.singleShot(0, self, self._apply_prepend_anchor)

    def _prepend(self, role: str, text: str) -> MessageBubble:
        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        bubble = MessageBubble(role, text, self.character_id)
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

    def _clear_message_rows(self) -> None:
        while self.message_host_layout.count() > 1:
            item = self.message_host_layout.takeAt(0)
            self._delete_layout_item(item)
        self._bubbles.clear()
        self._bubble = None
        self._load_earlier_row = None
        self._hidden_count = 0
        self._prepend_anchor = None

    @staticmethod
    def _delete_layout_item(item) -> None:
        if item is None:
            return
        layout = item.layout()
        if layout is not None:
            ChatWindow._delete_layout(layout)
            return
        widget = item.widget()
        if widget is not None:
            widget.deleteLater()

    @staticmethod
    def _delete_layout(layout) -> None:
        while layout.count():
            ChatWindow._delete_layout_item(layout.takeAt(0))

    def _set_empty_state(self, empty: bool) -> None:
        self.message_stack.setCurrentWidget(self.empty_page if empty else self.timeline_host)
        self.empty_state.setVisible(empty)

    def _add(self, role: str, text: str) -> MessageBubble:
        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        bubble = MessageBubble(role, text, self.character_id)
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

    def _update_bubble_widths(self) -> None:
        for bubble in self._bubbles:
            self._set_bubble_width(bubble)

    def _remove_bubble(self, bubble: MessageBubble | None) -> None:
        if bubble is None:
            return
        for index in range(max(0, self.message_host_layout.count() - 1)):
            item = self.message_host_layout.itemAt(index)
            row = item.layout() if item else None
            if row is None:
                continue
            found = any(row.itemAt(i).widget() is bubble for i in range(row.count()))
            if found:
                self.message_host_layout.takeAt(index)
                self._delete_layout(row)
                break
        if bubble in self._bubbles:
            self._bubbles.remove(bubble)
        bubble.deleteLater()
        if bubble is self._bubble:
            # 悬挂引用防护（与 modern 窗口同款）
            self._bubble = None
        self._set_empty_state(not self._bubbles)

    def _refresh_sessions(self) -> None:
        # 下拉框只读元信息（标题/顺序）：不反序列化任何会话的消息体。
        sessions = self.store.list_meta(self.character_id)
        # 空列表同样是「会话身份变了」（最后一条会话被外部删掉，兜底新建一条）：
        # 必须走下面的取消+重载+重置，否则气泡留着已删会话的正文、在飞请求不取消、
        # 旧回复写进新会话（与 modern 窗口同一条缝）。
        reloaded = None
        if not sessions:
            reloaded = self._new_session()
            sessions = [reloaded]
        # 当前会话已不在列表里（被删/换角色）：先按列表顺序挑一条读得出来的完整
        # 会话并走完整加载，高亮随后按 id 落到它那一项——两者同源。
        if reloaded is None and not any(
            meta.session_id == self.session.session_id for meta in sessions
        ):
            reloaded = self._fallback_session(sessions)
        if reloaded is not None:
            self.session = reloaded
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
        if reloaded is not None:
            # 切换（含空列表新建）必须是一次完整的会话加载：先取消在飞请求，再
            # 重载气泡、重置打字机。只改高亮不重载时，高亮已经是新会话、气泡却
            # 还是那条已被删掉的会话的内容；不取消则旧请求的回复还会写进新会话。
            if self.service.busy:
                self._active_request_id = None
                self.service.stop()
            self._load()
            self._reset()

    def _fallback_session(self, sessions):
        """列表里没有当前会话时，按列表顺序挑第一条读得出来的**完整**会话。

        下选项是轻量元信息（没有消息体），兜底也必须重取完整对象。列表与磁盘之间
        的并发删除可能让一条都读不出来：那时新建一条并插到列表头部，保证高亮有项
        可落、气泡有会话可加载——高亮与实际加载的会话永远同源。
        """
        for meta in sessions:
            session = self.store.load(meta.session_id, self.character_id)
            if session is not None:
                return session
        session = self._new_session()
        sessions.insert(0, session)
        return session

    def _on_session_changed(self, index: int) -> None:
        if index < 0:
            return
        self.select_session(str(self.session_combo.itemData(index)))

    def new_session(self) -> None:
        if self.service.busy:
            self._active_request_id = None
            self.service.stop()
        self.session = self._new_session()
        self._clear_message_rows()
        self._set_empty_state(True)
        self._refresh_sessions()
        self._reset()

    def rename_current_session(self) -> None:
        """重命名当前会话（与新版窗口一致的交互：输入框预填当前标题）。"""
        title, accepted = QInputDialog.getText(
            self, "重命名会话", "会话名称", text=_short_title(self.session),
        )
        if not accepted:
            return
        self.session.custom_title = str(title).strip()[:60]
        self.store.save(self.session)
        self._refresh_sessions()

    def select_session(self, session_id: str) -> None:
        if not session_id or session_id == self.session.session_id:
            return
        if self.service.busy:
            self._active_request_id = None
            self.service.stop()
        session = self.store.load(session_id, self.character_id)
        if session is None:
            self._refresh_sessions()
            return
        self.session = session
        self._load()
        self._refresh_sessions()
        self._reset()

    def delete_current_session(self) -> None:
        if self.service.busy:
            self._active_request_id = None
            self.service.stop()
        self.store.delete(self.session)
        # 幻影消息防护（审查 DS-M6）：停打字机丢弃未排空输出，再加载新会话
        self._reset()
        session = self.store.latest(self.character_id)
        self.session = session if session is not None else self._new_session()
        self._load()
        self._refresh_sessions()

    def clear_session(self) -> None:
        if self.service.busy:
            self._active_request_id = None
            self.service.stop()
        self.store.clear(self.session)
        self._clear_message_rows()
        self._set_empty_state(True)
        self._refresh_sessions()
        self._reset()

    def append_look_sync(self, user_text: str, reply: str) -> bool:
        """「看看屏幕」的问答同步进当前会话，之后可在聊天历史里回看。

        正在生成回答时不插入（避免与在飞请求的流式输出交错），返回 False——调用方
        必须自行落盘兜底。"""
        if self.service.busy:
            logging.getLogger(__name__).warning(
                "对话正在生成，本次同步未插入当前会话（%s），由调用方落盘兜底",
                self.session.session_id)
            return False
        synced, absorbed = self.store.append_messages(
            self.session, [ChatMessage("user", user_text), ChatMessage("assistant", reply)]
        )
        if synced is None:
            self.session.messages.append(ChatMessage("user", user_text))
            self.session.messages.append(ChatMessage("assistant", reply))
            self.store.save(self.session)
        else:
            self.session = synced
        if self.isVisible():
            self._load()
            self._refresh_sessions()
            self._bottom()
        return True

    def refresh_settings(self) -> None:
        self.settings = self.config.chat_settings()
        self.provider_label.setText(self.settings.active_config.name)
        self._apply_character_theme()
        self._style()
        self._refresh_sessions()
        desired_pin = bool(self.config.get("chat_always_on_top", False))
        if desired_pin != bool(self.windowFlags() & Qt.WindowType.WindowStaysOnTopHint):
            self.set_chat_always_on_top(desired_pin)
        else:
            self.pin_button.setChecked(desired_pin)

    def switch_character(self, character_id: str) -> None:
        if not character_id or character_id == self.character_id:
            return
        if self.service.busy:
            self._active_request_id = None
            self.service.stop()
        self.character_id = str(character_id)
        self._apply_character_theme()
        self.session = self._get_session()
        self._refresh_sessions()
        self._load()
        self._style()
        self._reset()

    def send_message(self) -> None:
        if self.service.busy:
            self.service.stop()
            return
        text = self.input.toPlainText().strip()
        if not text:
            return
        remember = parse_remember_command(text)
        if remember is not None:
            # 「记住：……」指令（中英文冒号都认）：不发给模型，写全局记忆并给一条
            # 确认气泡（零网络）；指令与确认都入会话记录。
            self.input.clear()
            self._handle_remember_command(text, remember)
            return
        self.input.clear()
        # 陈旧快照防护（DS-M7 → R3 P1 硬修）：原子「读-追加-提交」
        message = ChatMessage("user", text)
        synced, absorbed = self.store.append_message(self.session, message)
        if synced is None:
            self.session.messages.append(message)
        else:
            self.session = synced
            if absorbed:
                self._load()
                self._refresh_sessions()
        self._add("user", text)
        self._last_user_text = text
        # 本轮待答用户消息的锚点：重试用它（不是「本次吸收条数」）定位提示词边界
        # 与审计 turn，跨多次重试不变（与 widgets.py 同款，复核 R2 P2）。
        self._turn_user_id = message.message_id
        self._begin_generation(text)

    def _chat_memory(self) -> ChatMemory:
        """当前角色的对话全局记忆（与会话文件同目录；按需构造——实例很轻，锁按路径共享）。"""
        return ChatMemory(self.store.root / self.character_id / "memory.json")

    def _schedule_memory_extract(self, user_text: str, reply_text: str, provider, provider_config) -> None:
        """档 B：回复完成后的静默记忆提炼（护栏/后台线程都在 memory_extract 内）。"""
        schedule_extraction(
            config=self.config,
            memory_path=self.store.root / self.character_id / "memory.json",
            user_text=user_text, reply_text=reply_text,
            provider=provider, provider_config=provider_config)

    def _memory_injection(self) -> MemoryPayload:
        """本轮注入快照；chat_memory_enabled 关 / 无记忆 → 空 payload。

        与 modern 聊天窗同口径（v2b：显式 payload 取代线程暂存），经典界面
        同样拿到 fact/lesson/topic 的按需命中段。
        """
        return memory_payload(
            self._chat_memory(),
            bool(self.config.get("chat_memory_enabled", True)),
        )

    def _handle_remember_command(self, display_text: str, command: str) -> None:
        """「记住：……」指令落记忆 + 确认气泡；存储/读回失败如实告知，不静默。

        v2d B7：凭据拒写与锁冲突分开说——前者重试也没用，后者才值得再试；
        两种文案都不回显被拒正文。
        """
        if command:
            store = self._chat_memory()
            result = store.add(command)
            if result is None:
                reply = reject_notice(
                    store.last_reject,
                    fallback="这条我没存下来（记忆文件正被占用），稍后再试一次？")
            else:
                _entry, created = result
                reply = f"好，我记住了：{command}" if created else f"这条我本来就记得：{command}"
        else:
            reply = "要记点什么？在「记住：」后面写上内容，比如「记住：我不吃辣」。"
        # 与 send_message 同款的原子「读-追加-提交」（吸收外部写入时整页重载）
        synced, absorbed = self.store.append_messages(
            self.session, [ChatMessage("user", display_text), ChatMessage("assistant", reply)]
        )
        if synced is None:
            self.session.messages.append(ChatMessage("user", display_text))
            self.session.messages.append(ChatMessage("assistant", reply))
        else:
            self.session = synced
            if absorbed:
                self._load()
                self._refresh_sessions()
        self._add("user", display_text)
        self._add("assistant", reply)
        self._bottom()

    def _pin_bubble(self, bubble: MessageBubble) -> None:
        """气泡右键「钉为记忆」：原文写入当前角色的全局记忆（source=manual）。

        v2d B7：含凭据的气泡钉不进去，提示要说"含凭据"而不是"文件被占用"。
        """
        text = (bubble.content or "").strip()
        if not text:
            return
        store = self._chat_memory()
        result = store.add(text, source="manual")
        if result is None:
            self.composer._flash_hint(reject_notice(
                store.last_reject,
                fallback="这条没钉上（记忆文件正被占用），稍后再试"))
        else:
            _entry, created = result
            self.composer._flash_hint("已钉为记忆" if created else "这条已在记忆里")

    def retry_last(self) -> None:
        if self.service.busy:
            return
        text = self._last_user_text or next((m.content for m in reversed(self.session.messages) if m.role == "user"), "")
        if not text:
            return
        self._remove_bubble(self._bubble)
        self._begin_generation(text)

    def _turn_user_index(self) -> int | None:
        """本轮待答用户消息在 ``self.session.messages`` 里的下标（无则 ``None``）。

        与 widgets.py 同款：锚点 ``_turn_user_id`` 跨重试不变，不用「本次吸收条数」
        回推（复核 R2 P2：第二次重试 absorbed=0 时会把外部摘要当成待答消息）。
        锚点找不到时退回「最后一条用户消息」，一条用户消息都没有则返回 ``None``；
        这条兜底与修复前的旧兜底（按吸收条数回退一位、不区分角色）**不同口径**，
        详见 widgets.py 同方法的说明（复核 R3 P2）。
        """
        messages = self.session.messages
        if self._turn_user_id:
            for index in range(len(messages) - 1, -1, -1):
                if messages[index].message_id == self._turn_user_id:
                    return index
        for index in range(len(messages) - 1, -1, -1):
            if messages[index].role == "user":
                return index
        return None

    def _begin_generation(self, text: str) -> None:
        # 扮演状态 v1（4.5.0 P2-1）：与现代窗同一个 seam——指纹对得上就沿用，
        # 对不上就地重建，只改内存，随下面既有的 save_absorbing 一起落盘。
        # 扮演关着时一个字节都不动已存的状态。
        roleplay_on, roleplay_scene, roleplay_cast = roleplay_inputs(self.config)
        roleplay_state = {}
        # 显式清空（扮演开着、两张卡都空）要传给 save_absorbing：与 widgets.py 同款，
        # 否则盘上旧状态会被当成缺失补回来（第二轮复核缺陷 A）。
        roleplay_cleared = roleplay_on and explicit_clear(roleplay_scene, roleplay_cast)
        if roleplay_on:
            roleplay_state, _changed = sync_session(
                self.session, scene=roleplay_scene, cast=roleplay_cast,
                anchor=self.session.messages[-1].message_id if self.session.messages else "")
        # 整会话冗余 save：与 widgets.py 同款——append_message 已原子落盘，
        # 此处仅作「会话被并发删除后本地兜底」的复活机制（R3 复审：保留）。
        # 保存前先吸收外部追加，别让旧内存快照覆盖 busy 期间落盘的写入（复核 F2）。
        _saved, absorbed = self.store.save_absorbing(
            self.session, roleplay_cleared=roleplay_cleared)
        if roleplay_on:
            roleplay_state = self.session.roleplay  # 压缩刚落盘的 v2 已由 save_absorbing 合并回内存
        if absorbed:
            self._load()  # 吸收到外部消息：先按最新会话重绘，气泡随后再挂
        self._bubble = self._add("assistant", "")
        self._bubble.set_state("streaming")
        self._bubble.retry_requested.connect(self.retry_last)
        self._text = ""
        config = self.settings.active_config
        config.api_key = self.config.resolve_api_key(config)
        # 工具循环运行环境（chat_agent_* 全局键）：与 widgets.py 同款接线
        # v1-beta：审计归属用用户消息的 message_id；request_id 仍在下面生成。
        # 与 widgets.py 同款：待答用户消息用固定锚点定位，跨重试不变。
        anchor_index = self._turn_user_index()
        pending_history = self.session.messages[:anchor_index]
        turn_id = (self.session.messages[anchor_index].message_id
                   if anchor_index is not None else "")
        # v4 播报：与现代窗同款——场景卡/人物卡只作为「播报里不许出现」的片段下传，
        # 完整私人 system prompt 不进 agent 运行环境。扮演状态本身也不进 agent
        # （红线）；它对 agent 的唯一形态是下面两档 guard。
        config.agent = build_agent_runtime(
            self.config, self.character_id, screen_access=self._screen_access,
            turn=turn_id, session=self.session.session_id,
            # 线索走宽松档（整串命中、拆开要 ≥4 字）：它是句子，进严格档会被拆出
            # 「文件」这类通用词，把正常播报一起杀光（见 roleplay_state.thread_fragments）。
            status_guard=(roleplay_scene, roleplay_cast, *thread_fragments(roleplay_state)))
        # 人物卡与场景卡的**敏感度不同**：人物姓名通常 2-3 个字，走场景卡那条 4 字阈值
        # 等于把真名放行。场景卡走宽松一档（guard），人物卡另走严格一档
        # （`agent_status_guard_strict`，任何非空片段都算命中）。经典窗漏了这一步时，
        # 启用工具后模型播报复述人物姓名会一路放行（默认空 guard）。
        # 状态里的在场人物姓名（v2）与人物卡同一档。
        config.agent_status_guard_strict = (roleplay_cast, *guard_fragments(roleplay_state))
        messages = self.prompt_builder.build_messages(
            self.settings, self.character_id, pending_history, text,
            memory_payload=self._memory_injection(),
            # 每宠键：config 可能是 slot 路由视图，必须从 get 逐键读（chat_settings()
            # 转发主配置，读不到这只宠的场景卡）。与 widgets.py / quick_chat.py 同口径。
            roleplay_enabled=bool(self.config.get("roleplay_enabled", False)),
            roleplay_scene=str(self.config.get("roleplay_scene", "") or ""),
            roleplay_cast=str(self.config.get("roleplay_cast", "") or ""),
            roleplay_state=roleplay_state,
            roleplay_turn_id=turn_id,
            # 与现代窗同一口径（`thought_style.thought_mode`）：扮演 → 角色的心里话，
            # 否则 → 大肥鱼干活的嘀咕。经典窗只把它进 system，不新增任何请求。
            thought_style=thought_mode(roleplay_on),
        )
        # 与 widgets.py 同款：id 必须先落本窗在途状态再 send（`started` 在
        # send() 内同步发出，晚赋值会让 `_started` 的 id 过滤恒命中）。
        request_id = uuid.uuid4().hex
        self._active_request_id = request_id
        self.service.send(messages, config, request_id=request_id)
        self._bottom()

    def _focus_chat(self) -> None:
        """把聊天窗口带回前台，供系统通知点击后跳回页面处理。"""
        if self.isMinimized():
            self.showNormal()
        self.show()
        self.raise_()
        self.activateWindow()

    def _focus_auth_settings(self) -> None:
        if callable(self._auth_callback):
            self._auth_callback()
        else:
            self._focus_chat()

    def _show_system_notice(self, title: str, message: str, *, on_click=None) -> None:
        """仅在聊天窗口不是当前活动窗口时弹系统通知；点击默认跳回本窗口。

        免打扰（手动或 ``quiet_also_on_fullscreen`` 的全屏等效）期间**直接跳过**：
        不进暂存队列、不延后补发（与 modern 窗同一口径，判据同为
        ``window_alerts.quiet_suppressed``）。
        """
        if (self._system_notifier is None
                or not bool(self.config.get("system_notifications_enabled", True))
                or self.isActiveWindow()
                or quiet_suppressed(self.config)):
            return
        try:
            self._system_notifier(title, message, on_click=on_click or self._focus_chat)
        except Exception:
            logging.getLogger(__name__).exception("系统通知发送失败")

    @staticmethod
    def _looks_like_authorization_error(text: str) -> bool:
        lowered = str(text or "").lower()
        return any(
            token in lowered
            for token in ("401", "403", "unauthorized", "authentication", "api key",
                          "认证失败", "未授权", "授权")
        )

    def _started(self, request_id: str) -> None:
        if request_id != self._active_request_id:
            return
        self.status.setText("思考中…")
        self.status_dot.setProperty("state", "busy")
        self.composer.set_busy(True)
        if self._bubble:
            self._bubble.set_state("streaming")
        self.pet_link.thinking()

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
        if request_id != self._active_request_id:
            return
        follow_output = self._is_near_bottom()
        if self._bubble:
            self._bubble.set_content(text)
            self._bubble.set_state("normal")
        synced, _absorbed = self.store.append_message(self.session, ChatMessage("assistant", text))
        if synced is None:
            self.session.messages.append(ChatMessage("assistant", text))
            self.store.save(self.session)
        else:
            self.session = synced
        self._refresh_sessions()
        self._reset()
        self.pet_link.success()
        self._show_system_notice("对话完成", "AI 已回复完成，点击查看。")
        if follow_output:
            self._bottom()

    def _error(self, request_id: str, text: str) -> None:
        if request_id != self._active_request_id:
            return
        if self._bubble:
            self._bubble.set_content("请求失败：" + str(text))
            self._bubble.set_state("error")
        self._reset()
        self.pet_link.error(text)
        if self._looks_like_authorization_error(text):
            self._show_system_notice(
                "需要授权",
                "模型服务返回认证失败，点击打开 AI 设置检查 API Key。",
                on_click=self._focus_auth_settings,
            )
        else:
            self._show_system_notice("生成失败", f"对话生成失败：{str(text)[:100]}")
        self._bottom()

    def _stopped(self, request_id: str) -> None:
        if request_id != self._active_request_id:
            return
        if self._bubble:
            if self._text:
                self._bubble.set_content(self._text)
                self._bubble.set_state("stopped")
            else:
                self._remove_bubble(self._bubble)
        self._reset()

    def _reset(self) -> None:
        self._active_request_id = None
        self.status.setText("就绪")
        self.status_dot.setProperty("state", "ready")
        self.composer.set_busy(False)
        self._refresh_status_style()

    def _refresh_status_style(self) -> None:
        self.status_dot.style().unpolish(self.status_dot)
        self.status_dot.style().polish(self.status_dot)

    def _is_near_bottom(self, threshold: int = 24) -> bool:
        bar = self.scroll.verticalScrollBar()
        return bar.value() >= bar.maximum() - threshold

    def _apply_prepend_anchor(self) -> None:
        """把视口追平到 prepend 前的锚点气泡位置（与 modern 窗口同款）。"""
        pending = self._prepend_anchor
        if pending is None:
            return
        anchor, offset = pending
        try:
            self.message_host_layout.activate()
            anchor_y = anchor.y()
        except RuntimeError:
            self._prepend_anchor = None  # 锚点气泡已随会话切换销毁
            return
        bar = self.scroll.verticalScrollBar()
        target = max(0, anchor_y - offset)
        if bar.value() != target:
            bar.setValue(target)

    def _on_scroll_range_changed(self, _minimum: int, _maximum: int) -> None:
        if self._prepend_anchor is not None:
            self._apply_prepend_anchor()

    def _bottom(self) -> None:
        self._prepend_anchor = None  # 显式贴底：解除 prepend 视口锚定
        bar = self.scroll.verticalScrollBar()
        bar.setValue(bar.maximum())
        # 切会话后布局更新可能晚于当前事件循环拍；加一拍兜底，
        # 保证切回长会话时落在底部（与新版窗口一致）。
        from PySide6.QtCore import QTimer
        QTimer.singleShot(80, self, lambda bar=bar: bar.setValue(bar.maximum()))

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._update_bubble_widths()

    def done(self, result: int) -> None:
        """所有收口路径（X / Esc / reject）统一「收尾 + 收起即销毁」（与 modern
        同款）。Esc 走 ``reject() → done()`` 不经过 closeEvent——收尾（停止生成、
        解除桌宠位置监听）必须挂在公共出口上（发版终审 A1）。
        """
        self.service.stop()
        self.set_pet_window(None)
        super().done(result)
        release_window_when_idle(self, self.service)

    def closeEvent(self, event) -> None:
        """收尾与销毁统一在 ``done()``，这里只转发（super 在可见时 reject →
        done）。不先 hide：先隐藏会绕过整条收口语义（同 modern 窗口）。"""
        super().closeEvent(event)
