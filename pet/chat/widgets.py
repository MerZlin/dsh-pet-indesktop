from __future__ import annotations

import logging
import re
import time
from datetime import datetime, timedelta
from pathlib import Path

from PySide6.QtCore import QEvent, QPoint, QRect, QRectF, QSize, Qt, Signal, QTimer
from PySide6.QtGui import QColor, QGuiApplication, QMouseEvent, QPainter, QPainterPath, QPalette, QPixmap
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QFileDialog,
    QFrame,
    QGraphicsDropShadowEffect,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QPushButton,
    QScrollArea,
    QSizeGrip,
    QStyle,
    QSizePolicy,
    QSpacerItem,
    QStackedLayout,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from .activity_view import ExecCardPresenter, ThinkingPanel
from .attachment_prepare import AttachmentPreparer, PREPARE_BUSY, PREPARE_CLOSED
from .attachment_tray import (
    AttachmentChip,  # noqa: F401 - 向后兼容再导出（tests 从 pet.chat.widgets 取它）
    AttachmentTextEdit,
    AttachmentTray,
    tool_button,
)
from .compaction import (previous_summary, render_summary_block,
                         schedule_compaction)
from .composer_hint import ComposerHint
from .delete_confirm import DeleteConversationDialog  # noqa: F401 - compatibility export
from .geometry import best_position_near_pet
from .markdown_view import markdown_to_html
from .models import ChatMessage
from .pet_link import PetChatLink
from .prompt import PromptBuilder, load_character_manifest
from .roleplay_state import dispatch_scene, guard_fragments, thread_fragments
from .screen_access import QtScreenAccess
from .scroll_pin import ScrollPin
from . import themes as chat_themes
from .service import ChatService
from .session_controller import SessionController
from .session_store import SessionStore
from .window_base import ChatWindowView
from .utils import _short_title
from ..context_menus.icons import vector_widget_icon


_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")
_DEFAULT_ACCENT = "#3994ff"



def resolve_bg_pixmap(config_value: str):
    """Backward-compatible shared background resolver."""
    return chat_themes.resolve_background_pixmap(config_value)


def _safe_color(value: object) -> str:
    value = str(value or "")
    return value if _COLOR_RE.fullmatch(value) else _DEFAULT_ACCENT


def _initial(character_id: str) -> str:
    text = str(character_id or "宠").strip()
    return text[:1].upper() or "宠"


def _session_group(session, now: datetime | None = None) -> str:
    try:
        updated = datetime.fromisoformat(session.updated_at)
    except (TypeError, ValueError):
        return "更早"
    now = now or datetime.now(updated.tzinfo)
    age = now - updated
    if bool(getattr(session, "pinned", False)):
        return "置顶"
    if updated.date() == now.date():
        return "今天"
    if age < timedelta(days=7):
        return "7 天内"
    if age < timedelta(days=30):
        return "30 天内"
    return "更早"


_chat_tool_button = tool_button

#: UI-1（2026-10-29）内容列契约，取自 ``docs/ASSISTANT-UI-DESIGN-2026-10-26.md``
#: §4.1 / §5.1。窗口比内容列更宽时，多出来的宽度变成**两侧留白**而不是把正文行长
#: 一起拉长——中文正文超过约 75 字/行就开始丢行返回，长回复尤其明显。
CONTENT_MAX_WIDTH = 720

#: 内容轴最小左右边距（窗口窄到内容列装不下时用它）。
CONTENT_SIDE_MARGIN = 32

#: 紧凑布局（侧栏收成抽屉）时的内容轴边距，与窗口宽度无关。
COMPACT_SIDE_MARGIN = 22

#: 紧凑布局阈值：窗口窄于此值把侧栏收进抽屉。侧栏自身的重排见 ``_update_responsive_layout``。
COMPACT_BREAKPOINT = 880

#: 用户消息气泡的独立上限：视觉重量必须低于肥鱼回合，不和助手正文等宽。
USER_BUBBLE_MAX_WIDTH = 500


def content_side_margin(viewport_width: int, *, compact: bool = False) -> int:
    """内容轴左右边距：优先保住内容列上限，空间不够时才退到布局的最小边距。

    顺序很重要——先算「装下 720 后两侧各能留多少」，再取至少最小边距。反过来写
    （紧凑布局直接返回 22）会让 860px 的窗口拿到 800px 的正文列：窗口明明装得下
    内容列，却因为侧栏刚收成抽屉就把正文拉到上限之外。
    """
    minimum = COMPACT_SIDE_MARGIN if compact else CONTENT_SIDE_MARGIN
    spare = int(viewport_width) - CONTENT_MAX_WIDTH
    return max(minimum, spare // 2)


class SessionListRow(QFrame):
    action_requested = Signal(str, str)
    selection_requested = Signal(str, bool)

    def __init__(self, session, parent=None):
        super().__init__(parent)
        self.session_id = session.session_id
        self.setObjectName("session-row")
        layout = QHBoxLayout(self)
        layout.setContentsMargins(10, 0, 4, 0)
        layout.setSpacing(5)
        self.selector = QToolButton(self)
        self.selector.setObjectName("session-select-button")
        self.selector.setCheckable(True)
        self.selector.setFixedSize(22, 22)
        self.selector.setText("✓")
        self.selector.setAccessibleName("选择会话")
        self.selector.toggled.connect(
            lambda checked: self.selection_requested.emit(self.session_id, checked)
        )
        self.selector.hide()
        layout.addWidget(self.selector)
        self.title = QLabel(_short_title(session), self)
        self.title.setObjectName("session-row-title")
        self.title.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        layout.addWidget(self.title, 1)
        self.more = _chat_tool_button(self, "session-more-button", "more", "会话操作")
        self.more.clicked.connect(self._show_menu)
        self.more.hide()
        layout.addWidget(self.more)

    def set_selection_mode(self, enabled: bool, selected: bool = False) -> None:
        self.selector.blockSignals(True)
        self.selector.setChecked(bool(selected))
        self.selector.blockSignals(False)
        self.selector.setVisible(bool(enabled))
        self.more.setVisible(False)

    def enterEvent(self, event) -> None:  # noqa: N802
        if self.selector.isHidden():
            self.more.show()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:  # noqa: N802
        if not self.more.underMouse():
            self.more.hide()
        super().leaveEvent(event)

    def _show_menu(self) -> None:
        menu = QMenu(self)
        menu.setObjectName("session-action-menu")
        # popup 后无人持有菜单引用：关闭即销毁，否则每次右键泄漏一个顶层菜单
        menu.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        # 浅色小菜单（深色聊天主题下仍为浅色，属已知小瑕疵；无 QSS 覆盖）。
        # color 必须显式给出：深色系统 palette 文字为白色，白底上看不见。
        menu.setStyleSheet(
            "QMenu{background:#fff;color:#252a32;border:1px solid #e1e5eb;border-radius:10px;padding:5px;}"
            "QMenu::item{min-height:25px;padding:3px 24px 3px 9px;border-radius:7px;color:#252a32;}"
            "QMenu::item:selected{background:#f0f3f8;color:#252a32;}"
            "QMenu::item:disabled{color:#9aa1ab;}"
            "QMenu::separator{height:1px;background:#eef0f4;margin:4px 8px;}"
        )
        for key, text, icon in (
            ("rename", "重命名", "rename"),
            ("pin", "置顶 / 取消置顶", "pin"),
            ("delete", "删除", "clear"),
        ):
            action = menu.addAction(vector_widget_icon(menu, icon, 16), text)
            action.triggered.connect(
                lambda _checked=False, key=key: self.action_requested.emit(self.session_id, key)
            )
        menu.popup(self.more.mapToGlobal(self.more.rect().bottomRight()))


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
    pin_requested = Signal()  # 「钉为记忆」：把气泡原文写进对话全局记忆（pet/chat/memory）

    def __init__(self, role: str, content: str = "", character_id: str = "", parent=None):
        super().__init__(parent)
        self.role = role
        self.character_id = character_id
        self.state = "normal"
        self.setObjectName("message-bubble")
        self.setProperty("role", role)
        self.setProperty("state", self.state)
        self.setSizePolicy(
            QSizePolicy.Policy.Expanding if role == "assistant" else QSizePolicy.Policy.Maximum,
            # 纵向必须可收缩（Preferred）：Minimum 会把 sizeHint 当最小高度，而折行文本的
            # sizeHint 是按非实际宽度估的（偏高），QScrollArea 取整条时间线最小高度撑大内容，
            # 最新消息下方留出大片空白（#191）。可收缩后布局按 heightForWidth 取真实高度。
            QSizePolicy.Policy.Preferred,
        )

        root = QHBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(10)

        # 现代气泡不显示头像/署名（身份行是 classic 气泡的设计，见 legacy_widgets）：
        # 这里只排正文面板。早期实现建了 bubble-avatar / bubble-meta 两个 QLabel
        # 却从不入布局、也没有父控件——每个气泡留两个隐藏顶层窗，关窗后仍存活到
        # 下次开窗，纯泄漏，已删除（4.4.1）。
        panel = QVBoxLayout()
        panel.setContentsMargins(0, 0, 0, 0)
        panel.setSpacing(5)

        self.surface = QFrame(self)
        self.surface.setObjectName("message-surface")
        self.surface.setProperty("role", role)
        self.surface.setProperty("state", self.state)
        surface_layout = QVBoxLayout(self.surface)
        self.surface_layout = surface_layout
        surface_layout.setContentsMargins(0, 0, 0, 0)
        surface_layout.setSpacing(0)
        # 思考过程 / 联网检索过程（activity 展示归 pet/chat/activity_view.ThinkingPanel）：
        # 默认隐藏，收到对应事件才出现；可点击折叠。面板按原次序把两个控件挂进
        # surface 布局（不加容器控件，控件树与拆分前逐字节相同），事件分发仍在本窗
        # （_activity）。标题是中性文案（「思考中…」/「思考过程」），不做人设塑形。
        self.thinking_panel = ThinkingPanel(self.surface, surface_layout, self)
        self.thinking_toggle = self.thinking_panel.toggle
        self.thinking_body = self.thinking_panel.body
        self.body = QLabel(self.surface)
        self.body.setObjectName("bubble-body")
        self.body.setWordWrap(True)
        self.body.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
            | Qt.TextInteractionFlag.TextSelectableByKeyboard)
        self.body.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
        # AI 回复按 Markdown 渲染（链接可点、可选中复制）；用户消息保持纯文本
        if role == "assistant":
            self.body.setTextInteractionFlags(Qt.TextInteractionFlag.TextBrowserInteraction)
            self.body.setOpenExternalLinks(True)
        self._raw_text = ""
        self._markdown = False
        self._render_cost_ms = 0.0
        # 流式输出时 Markdown 重排的节流：长回答单次渲染+排版可达 20ms 以上（6000 字实测
        # 20.6ms），超过打字机 18ms 一拍就会卡；渲染变慢时合并到定时器里做。
        self._render_timer = QTimer(self)
        self._render_timer.setSingleShot(True)
        self._render_timer.timeout.connect(self._render_body)
        self.set_content(content)
        self.body.setMinimumWidth(360 if role == "assistant" else 120)
        surface_layout.addWidget(self.body)
        panel.addWidget(self.surface)

        self.tools = QFrame(self)
        self.tools.setObjectName("message-tools")
        tools = QHBoxLayout(self.tools)
        tools.setContentsMargins(0, 0, 0, 0)
        tools.setSpacing(2)
        self.pin_button = _chat_tool_button(self.tools, "message-pin-button", "pin", "钉为记忆")
        self.pin_button.clicked.connect(self.pin_requested)
        tools.addWidget(self.pin_button)
        self.copy_button = _chat_tool_button(self.tools, "message-copy-button", "copy", "复制")
        self.copy_button.clicked.connect(
            lambda: QApplication.clipboard().setText(self._raw_text)
        )
        tools.addWidget(self.copy_button)
        if role == "user":
            tools.insertStretch(0, 1)
        else:
            tools.addStretch(1)
        panel.addWidget(self.tools)

        self.error_actions = QFrame(self.surface)
        self.error_actions.setObjectName("error-actions")
        error_actions_layout = QHBoxLayout(self.error_actions)
        error_actions_layout.setContentsMargins(0, 6, 0, 0)
        error_actions_layout.setSpacing(8)
        self.status_label = QLabel(self.error_actions)
        self.status_label.setObjectName("bubble-status")
        error_actions_layout.addWidget(self.status_label)
        error_actions_layout.addStretch(1)
        self.retry_button = QPushButton("重试", self.error_actions)
        self.retry_button.setObjectName("retry-button")
        self.retry_button.clicked.connect(self.retry_requested)
        error_actions_layout.addWidget(self.retry_button)
        self.error_actions.hide()
        surface_layout.addWidget(self.error_actions)
        root.addLayout(panel, 1)

        if role == "user":
            root.setDirection(QHBoxLayout.Direction.RightToLeft)

    @property
    def content(self) -> str:
        """原始文本（Markdown 源码）；复制按钮与外部读取都用它，而不是渲染后的 HTML。"""
        return self._raw_text

    def content_width_hint(self) -> int:
        """正文自然宽度（最长一行 + 气泡左右内边距）。

        用户气泡按它取宽：只靠 ``sizeHint`` 会被 QLabel 的换行策略压碎——中文长句
        可以在任意字之间断行，于是 sizeHint 退化成「最短词宽」，实测 1200px 窗口下
        一句 30 字的话被折成 5 行、气泡只剩 141px。宽度仍由
        ``USER_BUBBLE_MAX_WIDTH`` 封顶。
        """
        metrics = self.body.fontMetrics()
        widest = max(
            (metrics.horizontalAdvance(line)
             for line in str(self._raw_text or "").splitlines()),
            default=0,
        )
        # QSS 里 `QFrame#message-surface[role="user"]` 的左右 padding 是 12 + 12。
        return int(widest) + 24

    def set_content(self, text: str, *, markdown: bool | None = None) -> None:
        self._raw_text = str(text)
        self._markdown = (self.role == "assistant") if markdown is None else bool(markdown)
        if self._markdown and getattr(self, "state", "normal") == "streaming" and self._render_cost_ms > 8.0:
            if not self._render_timer.isActive():
                self._render_timer.start(int(min(250.0, max(50.0, self._render_cost_ms * 4))))
            return
        self._render_body()

    def _render_body(self) -> None:
        self._render_timer.stop()
        if self._markdown and self._raw_text:
            started = time.perf_counter()
            self.body.setTextFormat(Qt.TextFormat.RichText)
            self.body.setText(markdown_to_html(self._raw_text))
            self.body.heightForWidth(max(1, self.body.width()))
            self._render_cost_ms = (time.perf_counter() - started) * 1000.0
        else:
            self.body.setTextFormat(Qt.TextFormat.PlainText)
            self.body.setText(self._raw_text)

    # ---- 思考 / 联网过程（面板归 activity_view.ThinkingPanel，这里只做转发） ----
    @property
    def has_thinking(self) -> bool:
        return self.thinking_panel.has_content

    @property
    def thinking_record(self) -> tuple[str, list[str]]:
        """(思考过程, 联网进度行)，随回复一起落盘，重新打开会话时回显。"""
        return self.thinking_panel.record

    def append_reasoning(self, text: str) -> None:
        self.thinking_panel.append_reasoning(text)

    def add_activity(self, text: str) -> None:
        self.thinking_panel.add_activity(text)

    def add_exec_card(self, widget) -> None:
        """把执行卡片插进气泡（思考面板之上）：卡片是独立控件，正文与折叠面板不受影响。"""
        target = getattr(self, "surface_layout", None)
        if target is None:
            target = self.layout()
        target.insertWidget(0, widget)

    def restore_thinking(self, reasoning: str, activity: list[str] | None = None) -> None:
        """从会话记录恢复思考 / 联网面板（收起状态）。"""
        self.thinking_panel.restore(reasoning, activity)

    def finish_thinking(self) -> None:
        """正文开始输出或本轮结束：面板收起为一行摘要，点击可展开。"""
        self.thinking_panel.finish()

    def _refresh_thinking(self) -> None:
        self.thinking_panel.refresh()

    def set_state(self, state: str) -> None:
        # 打字机每 tick 都会调本方法：状态未变时全部视觉副作用都是冗余
        # （unpolish/polish 是重活），直接短路（审查 DS-M8 的安全刀）
        if state == getattr(self, "state", None):
            return
        self.state = state
        if self._render_timer.isActive():  # 离开流式状态：立刻渲染最终内容，不等节流
            self._render_body()
        self.setProperty("state", state)
        self.surface.setProperty("state", state)
        is_error = state == "error"
        if is_error:
            self.surface_layout.setContentsMargins(12, 10, 12, 10)
        else:
            self.surface_layout.setContentsMargins(0, 0, 0, 0)
        # Error/streaming rows own their status controls inside the surface;
        # the ordinary copy toolbar would otherwise float below the card.
        self.tools.setVisible(state not in {"error", "streaming"})
        if state == "streaming":
            self.status_label.setText("正在生成…")
            self.error_actions.show()
            self.retry_button.setVisible(False)
        elif state == "error":
            self.status_label.setText("本次回复未保存")
            self.error_actions.show()
            self.retry_button.setVisible(True)
        elif state == "stopped":
            self.status_label.setText("已停止生成")
            self.error_actions.show()
            self.retry_button.setVisible(False)
        else:
            self.error_actions.hide()
        self.surface.style().unpolish(self.surface)
        self.surface.style().polish(self.surface)
        self.style().unpolish(self)
        self.style().polish(self)
        self.update()


class ChatComposer(QFrame):
    send_requested = Signal()
    notice = Signal(str)  # 附件超限等需要明确提示用户的事件

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("chat-composer")
        self.setAcceptDrops(True)
        self._busy = False
        self._ime_composing = False  # 输入法组合中（防止回车误发送）
        root = QVBoxLayout(self)
        root.setContentsMargins(12, 7, 9, 7)
        root.setSpacing(3)

        # 附件托盘与助手面板共用同一份（pet/chat/attachment_tray.py）：路径列表是唯一
        # 真值，芯片只是它的投影。B5：删除位常显这个值两个入口必须相同（助手同一个值）。
        self.attachment_strip = AttachmentTray(self, always_show_remove=True)
        self.attachments = self.attachment_strip
        self.attachment_layout = self.attachments.attachment_layout
        self.attachments.notice.connect(self._flash_notice)
        self.attachments.changed.connect(self._update_enabled)
        root.addWidget(self.attachment_strip)

        self.input = AttachmentTextEdit(self)
        self.input.setObjectName("chat-input")
        self.input.setPlaceholderText("和桌宠说点什么…  Enter 发送，Shift+Enter 换行")
        self.input.setMinimumHeight(38)
        self.input.setMaximumHeight(68)
        self.input.installEventFilter(self)
        self.attachments.bind_input(self.input)
        root.addWidget(self.input)

        self.toolbar = QFrame(self)
        self.toolbar.setObjectName("composer-toolbar")
        footer = QHBoxLayout(self.toolbar)
        footer.setContentsMargins(0, 0, 0, 0)
        footer.setSpacing(5)
        self.attach_button = _chat_tool_button(self.toolbar, "composer-attach-button", "attach", "添加附件")
        self.attach_button.clicked.connect(self.choose_attachments)
        self.mode_button = None
        footer.addWidget(self.attach_button)
        self.hint = ComposerHint()
        self.hint.setObjectName("composer-hint")
        footer.addWidget(self.hint)
        footer.addStretch(1)
        self.send = QToolButton(self)
        self.send.setObjectName("send-button")
        self.send.setProperty("modernDark", True)  # 强调色底 → 浅色图标
        self.send.setIcon(vector_widget_icon(self.send, "send", 17))
        self.send.setFixedSize(34, 34)
        self.send.setToolTip("发送")
        self.send.clicked.connect(self.send_requested)
        footer.addWidget(self.send)
        root.addWidget(self.toolbar)
        self.input.textChanged.connect(self._update_enabled)
        self._update_enabled()

    # ---- 附件集合：真值在托盘里，这里只做转发（外部老调用点不必改） -----------
    @property
    def attachment_paths(self) -> list[Path]:
        return self.attachments.attachment_paths

    @attachment_paths.setter
    def attachment_paths(self, paths) -> None:
        self.attachments.attachment_paths = list(paths or [])
        self.attachments.refresh()

    def choose_attachments(self) -> None:
        # 可选项来自 `attachments.dialog_filter()`——与接受面同一份清单，不许再抄
        # 第二份字面量：拖放/粘贴已经能收表格、幻灯片与 PDF，选择器必须同步，
        # 否则"宣称支持"与"实际支持"会再次分裂。
        from . import attachments as attachments_mod

        paths, _selected = QFileDialog.getOpenFileNames(
            self,
            "选择附件",
            "",
            attachments_mod.dialog_filter(),
        )
        self.add_attachments(paths)

    def add_attachments(self, paths) -> None:
        self.attachments.add_attachments(paths)

    def _flash_notice(self, message: str) -> None:
        """超限提示：发出信号并在输入区底部提示栏短暂显示（写法见 `ComposerHint`）。"""
        self.notice.emit(message)
        if getattr(self, "hint", None) is not None:
            self.hint.show_notice(message)
            # 带上下文对象：hint 销毁（聊天窗关闭即销毁）时定时器自动取消，
            # 不再回调到已删控件（关闭即销毁前窗口永不销毁，此隐患是潜伏态）
            QTimer.singleShot(5000, self.hint, self.hint.reset_notice)

    def remove_attachment(self, path: Path) -> None:
        self.attachments.remove_attachment(path)

    def clear_attachments(self) -> None:
        self.attachments.clear_attachments()

    def attachment_prompt(self, *, strict: bool = False) -> str:
        return self.attachments.attachment_prompt(strict=strict)

    def image_payloads(self, *, strict: bool = False) -> list[dict]:
        return self.attachments.image_payloads(strict=strict)

    def dragEnterEvent(self, event) -> None:  # noqa: N802
        if event.mimeData().hasUrls() and any(url.isLocalFile() for url in event.mimeData().urls()):
            event.acceptProposedAction()
            return
        super().dragEnterEvent(event)

    def dropEvent(self, event) -> None:  # noqa: N802
        paths = [url.toLocalFile() for url in event.mimeData().urls() if url.isLocalFile()]
        self.add_attachments(paths)
        event.acceptProposedAction()

    def eventFilter(self, obj, event):
        # 输入法组合状态跟踪：组合中回车用于上屏候选，不应触发发送
        if event.type() == QEvent.Type.InputMethod:
            self._ime_composing = bool(event.preeditString())
            if event.commitString():
                self._ime_composing = False
        elif obj is getattr(self, "input", None) and event.type() == QEvent.Type.KeyPress:
            if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter) and not event.modifiers() & Qt.KeyboardModifier.ShiftModifier:
                if getattr(self, "_ime_composing", False):
                    return False  # 交给输入法上屏候选
                self.send_requested.emit()
                return True
        return super().eventFilter(obj, event)

    def _update_enabled(self) -> None:
        self.send.setEnabled(self._busy or bool(self.input.toPlainText().strip()) or bool(self.attachment_paths))

    def set_busy(self, busy: bool) -> None:
        self._busy = bool(busy)
        self.send.setIcon(vector_widget_icon(self.send, "stop" if self._busy else "send", 17))
        self.send.setToolTip("停止" if self._busy else "发送")
        self.send.setProperty("busy", self._busy)
        self._update_enabled()
        self.send.style().unpolish(self.send)
        self.send.style().polish(self.send)


class SidebarScrim(QFrame):
    clicked = Signal()

    def mousePressEvent(self, event) -> None:  # noqa: N802
        self.clicked.emit()
        event.accept()


class ChatWindow(ChatWindowView, QDialog):
    # 后台压缩完成 → GUI 线程刷新内存快照（信号跨线程自动排队）：
    # (session_id, summary, 落盘后的 session.updated_at)。
    compaction_applied = Signal(str, dict, str)

    def __init__(self, config, character_id: str, parent=None, pet_window=None, notifier=None, auth_callback=None):
        super().__init__(parent)
        self.config = config
        self._system_notifier = notifier
        self._auth_callback = auth_callback
        # 屏幕感知：抓屏适配器在 GUI 线程创建，工具循环经它的 marshal 回 GUI 抓屏。
        self._screen_access = QtScreenAccess(self)
        self.setObjectName("chat-window")
        self.setWindowTitle("AI 对话")
        # 窗口级图标主题：QSS 表面为浅色，深色系统 palette 前景是白色，
        # 会让关闭/最小化/新建/删除等图标白底白图不可见（见 icons._icon_theme）
        self.setProperty("menuStyle", "modern")
        self.setWindowFlags(Qt.WindowType.FramelessWindowHint | Qt.WindowType.Window)
        # Desktop AI-chat workspace: conversation navigation on the left and
        # the focused message canvas on the right.
        self.setMinimumSize(560, 480)
        self.setMaximumSize(1600, 1200)
        self.resize(960, 700)
        # Frameless window has no system resize border on Windows; track the
        # mouse so edge hover can switch to the resize cursor and drags resize.
        self.setMouseTracking(True)
        self._resize_edges: set[str] = set()
        self._resize_global_start: QPoint | None = None
        self._resize_start_geometry: QRect | None = None
        # 关闭即销毁（见 lifecycle.release_window_when_idle）。**不挂
        # WA_DeleteOnClose**：Qt 那一条会在 close() 里无条件 deleteLater，可能
        # 赶在在飞 worker 退出之前把窗口（连同 worker 的宿主对象）删掉；销毁
        # 时机必须由 lifecycle 判定，所以这里只留生命周期标记。
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, False)
        self._release_scheduled = False
        # 无边框圆角窗：窗口自身透明（QSS #chat-window 背景同步置 transparent），
        # 只显示圆角的 phone-shell，去掉窗外一圈方形背景（浅色系统白框/深色系统黑框）
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAutoFillBackground(False)
        # 边缘缩放光标改用 hover 事件持续刷新：子控件无鼠标跟踪时窗口的
        # mouseMoveEvent 会停更，导致从窗口外进入后光标卡在缩放双箭头
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)

        self.settings = config.chat_settings()
        self.prompt_builder = PromptBuilder(Path(__file__).resolve().parents[2] / "assets" / "characters")
        self.store = SessionStore(config.dir, getattr(config, "instance_id", ""))
        self._controller = SessionController(self, character_id)
        self.service = ChatService(parent=self)
        self.service.set_memory_extract_hook(self._controller.schedule_memory_extract)
        self.compaction_applied.connect(self._on_compaction_applied)
        self.pet_link = PetChatLink(pet_window)
        self._bubble: MessageBubble | None = None
        self._bubbles: list[MessageBubble] = []
        # 历史分页状态：未渲染的更早消息条数 / 顶部加载行 / 批量加载守卫
        # （批量期间 _add 不做全量宽度刷新、不排逐条 singleShot）
        self._hidden_count = 0
        self._load_earlier_row: QPushButton | None = None
        self._bulk_loading = 0
        # prepend 视口锚点：(锚点气泡, 锚点相对视口顶部的偏移)；内容高度异步
        # 继续长时由 rangeChanged 反复追平，用户滚动/贴底/清会话时解除
        self._prepend_anchor: tuple | None = None
        self._text = ""
        #: 发送前的附件取材（GUI 线程只给快照，读取在短命 worker 上，见
        #: `pet/chat/attachment_prepare.py`）。不是新建的线程/定时器：worker 每条消息
        #: 一条且即刻退出，超时兜底是一次性 QTimer（父对象是它，随窗口一起消失）。
        self._attachments_prep = AttachmentPreparer(self)
        #: 关窗收口标记：等待期间窗口开始关闭 → 迟到的结果不许再往屏上写任何东西。
        self._prep_closing = False
        self._pending_output = ""
        self._pending_finish_text: str | None = None
        self._stream_follow_output = True
        # 贴底时机：内容高度要等布局落定才更新（QLabel 换行高度、气泡插入），
        # 此刻立刻写 scrollbar 只能滚到**旧的** maximum；补拍由窗口持有的单发计时器
        # 排（可取消、可合并），布局继续长高时由 rangeChanged 追平。判据只有一条：
        # 用户没接管滚动（``_stream_follow_output``）就贴底，接管了就一律不动。
        #: 贴底补偿拍的句柄（窗口级一个实例，可取消、可合并）：内容高度要等布局
        #: 落定才更新，此刻写 scrollbar 只能滚到旧的 maximum；这一拍补「下一轮事件
        #: 循环」，之后继续长高由 rangeChanged 追平。
        self._scroll_pin_timer = ScrollPin(self, self._apply_bottom)
        self._auto_scrolling = False
        self._typewriter_timer = QTimer(self)
        self._typewriter_timer.setInterval(18)
        self._typewriter_timer.timeout.connect(self._typewriter_tick)
        self._compact_layout = False
        self._sidebar_open = True
        self._multi_select_mode = False
        self._selected_session_ids: set[str] = set()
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

    def _on_pet_window_changed(self) -> None:
        if hasattr(self, "avatar_label"):
            self._update_header_avatar()

    def set_follow_pet(self, enabled: bool, persist: bool = True) -> None:
        self.follow_pet = bool(enabled)
        self.follow_button.blockSignals(True)
        self.follow_button.setChecked(self.follow_pet)
        self.follow_button.blockSignals(False)
        # 勾选后按钮底变为强调色，图标需换成浅色；未勾选为浅色底深色图标
        self.follow_button.setProperty("modernDark", self.follow_pet)
        self.follow_button.setIcon(vector_widget_icon(self.follow_button, "pin", 14))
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
        # Preserve the two-pane layout on compact displays while leaving room
        # to place the chat beside the visible pet instead of covering it.
        if available.width() < 1000 and self.width() > available.width() - 140:
            self.resize(max(self.minimumWidth(), available.width() - 140), self.height())
        size = self.frameGeometry().size()
        self.move(best_position_near_pet(pet_rect, size, available, gap))

    def _build(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(7, 7, 7, 7)
        outer.setSpacing(0)
        self.phone_shell = QFrame(self)
        self.phone_shell.setObjectName("phone-shell")
        self.phone_shell.setAutoFillBackground(True)
        outer.addWidget(self.phone_shell)

        root = QHBoxLayout(self.phone_shell)
        self.root_layout = root
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # DeepSeek-style persistent navigation rail.
        context = QFrame(self.phone_shell)
        context.setObjectName("deepseek-sidebar")
        context.setFixedWidth(238)
        self.sidebar = context
        context_layout = QVBoxLayout(context)
        context_layout.setContentsMargins(14, 16, 14, 14)
        context_layout.setSpacing(10)

        brand = QHBoxLayout()
        brand.setContentsMargins(2, 0, 2, 2)
        brand.setSpacing(9)
        self.avatar_label = QLabel(_initial(self.character_id))
        self.avatar_label.setObjectName("avatar-label")
        self.avatar_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.avatar_label.setFixedSize(34, 34)
        brand.addWidget(self.avatar_label)
        self.brand_label = QLabel("鲸语 AI")
        self.brand_label.setObjectName("brand-label")
        brand.addWidget(self.brand_label)
        brand.addStretch(1)
        context_layout.addLayout(brand)

        self.new_session_button = QPushButton("开启新对话", self.phone_shell)
        self.new_session_button.setObjectName("new-conversation-button")
        self.new_session_button.setIcon(vector_widget_icon(self.new_session_button, "add", 16))
        self.new_session_button.setToolTip("新建会话")
        self.new_session_button.setAccessibleName("新建会话")
        self.new_session_button.setFixedHeight(34)
        new_session_shadow = QGraphicsDropShadowEffect(self.new_session_button)
        new_session_shadow.setBlurRadius(14)
        new_session_shadow.setOffset(0, 4)
        new_session_shadow.setColor(QColor(35, 45, 68, 30))
        self.new_session_button.setGraphicsEffect(new_session_shadow)
        context_layout.addWidget(self.new_session_button)

        self.session_caption = QLabel("会话")
        self.session_caption.setObjectName("session-section-title")
        session_heading = QHBoxLayout()
        session_heading.setContentsMargins(0, 0, 0, 0)
        session_heading.setSpacing(4)
        session_heading.addWidget(self.session_caption, 1)
        self.multi_select_button = _chat_tool_button(
            context, "session-multi-select-button", "multi_select", "批量管理会话"
        )
        session_heading.addWidget(self.multi_select_button)
        context_layout.addLayout(session_heading)
        self.session_list = QListWidget(context)
        self.session_list.setObjectName("session-list")
        self.session_list.setFrameShape(QFrame.Shape.NoFrame)
        self.session_list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.session_list.setSpacing(2)
        context_layout.addWidget(self.session_list, 1)
        # Compatibility alias for callers that only need count/current session.
        self.session_combo = self.session_list

        self.batch_action_bar = QFrame(context)
        self.batch_action_bar.setObjectName("session-batch-action-bar")
        batch_layout = QHBoxLayout(self.batch_action_bar)
        batch_layout.setContentsMargins(4, 8, 4, 0)
        batch_layout.setSpacing(8)
        self.batch_pin_button = QPushButton("置顶", self.batch_action_bar)
        self.batch_pin_button.setObjectName("batch-pin-button")
        self.batch_pin_button.setIcon(vector_widget_icon(self.batch_pin_button, "pin", 16))
        self.batch_delete_button = QPushButton("删除", self.batch_action_bar)
        self.batch_delete_button.setObjectName("batch-delete-button")
        self.batch_delete_button.setIcon(vector_widget_icon(self.batch_delete_button, "clear", 16))
        batch_layout.addWidget(self.batch_pin_button)
        batch_layout.addWidget(self.batch_delete_button)
        self.batch_action_bar.hide()
        context_layout.addWidget(self.batch_action_bar)

        sidebar_footer = QFrame(context)
        sidebar_footer.setObjectName("sidebar-footer")
        footer_layout = QVBoxLayout(sidebar_footer)
        footer_layout.setContentsMargins(9, 8, 9, 8)
        footer_layout.setSpacing(7)
        footer_actions = QHBoxLayout()
        footer_actions.setSpacing(6)
        self.follow_button = QToolButton(sidebar_footer)
        self.follow_button.setObjectName("follow-pet-button")
        self.follow_button.setText("跟随桌宠")
        self.follow_button.setCheckable(True)
        self.follow_button.setChecked(self.follow_pet)
        self.follow_button.setToolTip("聊天窗口跟随桌宠移动")
        self.follow_button.setAccessibleName("聊天窗跟随桌宠")
        self.follow_button.setIcon(vector_widget_icon(self.follow_button, "pin", 14))
        self.follow_button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.follow_button.setMinimumHeight(30)
        footer_actions.addWidget(self.follow_button, 1)
        self.delete_session_button = QToolButton(self)
        self.delete_session_button.setObjectName("delete-session-button")
        self.delete_session_button.setIcon(vector_widget_icon(self.delete_session_button, "remove", 15))
        self.delete_session_button.setToolTip("删除当前会话")
        self.delete_session_button.setAccessibleName("删除当前会话")
        footer_actions.addWidget(self.delete_session_button)
        self.clear_button = QToolButton(self)
        self.clear_button.setObjectName("clear-session-button")
        self.clear_button.setIcon(vector_widget_icon(self.clear_button, "clear", 15))
        self.clear_button.setToolTip("清空当前会话")
        self.clear_button.setAccessibleName("清空当前会话")
        footer_actions.addWidget(self.clear_button)
        footer_layout.addLayout(footer_actions)
        context_layout.addWidget(sidebar_footer)
        root.addWidget(context)

        chat_main = QFrame(self.phone_shell)
        chat_main.setObjectName("chat-main")
        self.chat_main = chat_main
        chat_main_layout = QVBoxLayout(chat_main)
        self.chat_main_layout = chat_main_layout
        chat_main_layout.setContentsMargins(0, 0, 0, 0)
        chat_main_layout.setSpacing(0)
        root.addWidget(chat_main, 1)

        # Compact conversation header doubles as the frameless drag handle.
        self.title_bar = ChatTitleBar(chat_main)
        self.title_bar.setObjectName("chat-main-header")
        title_layout = QHBoxLayout(self.title_bar)
        self.title_layout = title_layout
        title_layout.setContentsMargins(20, 13, 13, 11)
        title_layout.setSpacing(8)
        title_text = QVBoxLayout()
        title_text.setSpacing(1)
        self.title_label = QLabel("初次问候")
        self.title_label.setObjectName("title-label")
        self.subtitle_label = QLabel("✦ 快速模式")
        self.subtitle_label.setObjectName("subtitle-label")
        title_text.addWidget(self.title_label)
        self.header_status = QFrame(self.title_bar)
        self.header_status.setObjectName("header-status")
        header_status_layout = QHBoxLayout(self.header_status)
        header_status_layout.setContentsMargins(0, 0, 0, 0)
        header_status_layout.setSpacing(5)
        header_status_layout.addWidget(self.subtitle_label)
        self.status_dot = QLabel("●", self.header_status)
        self.status_dot.setObjectName("status-dot")
        header_status_layout.addWidget(self.status_dot)
        self.status = QLabel("就绪", self.header_status)
        self.status.setObjectName("status-label")
        header_status_layout.addWidget(self.status)
        self.provider_label = QLabel(self.settings.active_config.model, self.header_status)
        self.provider_label.setObjectName("provider-label")
        self.provider_label.setMaximumWidth(150)
        self.provider_label.setToolTip(self.settings.active_config.model)
        header_status_layout.addWidget(self.provider_label)
        header_status_layout.addStretch(1)
        title_text.addWidget(self.header_status)
        title_layout.addLayout(title_text)
        title_layout.addStretch(1)
        self.sidebar_toggle_button = QToolButton(self.title_bar)
        self.sidebar_toggle_button.setObjectName("sidebar-toggle-button")
        self.sidebar_toggle_button.setIcon(vector_widget_icon(self.sidebar_toggle_button, "sidebar", 17))
        self.sidebar_toggle_button.setToolTip("显示或隐藏会话侧栏")
        self.sidebar_toggle_button.setAccessibleName("显示或隐藏会话侧栏")
        title_layout.addWidget(self.sidebar_toggle_button)
        self.pin_button = QToolButton(self.title_bar)
        self.pin_button.setObjectName("window-pin-button")
        self.pin_button.setIcon(vector_widget_icon(self.pin_button, "pin", 16))
        self.pin_button.setToolTip("窗口置顶")
        self.pin_button.setAccessibleName("切换聊天窗口置顶")
        self.pin_button.setCheckable(True)
        self.pin_button.setChecked(bool(self.config.get("chat_always_on_top", False)))
        title_layout.addWidget(self.pin_button)
        self.minimize_button = QToolButton(self.title_bar)
        self.minimize_button.setObjectName("window-minimize-button")
        self.minimize_button.setIcon(vector_widget_icon(self.minimize_button, "minimize", 16))
        self.minimize_button.setToolTip("最小化")
        self.minimize_button.setAccessibleName("最小化聊天窗口")
        self.close_button = QToolButton(self.title_bar)
        self.close_button.setObjectName("window-close-button")
        self.close_button.setIcon(vector_widget_icon(self.close_button, "exit", 16))
        self.close_button.setToolTip("关闭")
        self.close_button.setAccessibleName("关闭聊天窗口")
        title_layout.addWidget(self.minimize_button)
        title_layout.addWidget(self.close_button)
        chat_main_layout.addWidget(self.title_bar)

        self.content_top_spacer = QSpacerItem(
            0, 0, QSizePolicy.Policy.Minimum, QSizePolicy.Policy.Expanding
        )
        chat_main_layout.addSpacerItem(self.content_top_spacer)

        self.scroll = QScrollArea()
        self.scroll.setObjectName("message-scroll")
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.message_view = QWidget()
        self.message_view.setObjectName("message-view")
        self.message_stack = QStackedLayout(self.message_view)
        self.empty_page = QWidget()
        empty_layout = QVBoxLayout(self.empty_page)
        # The empty prompt lives in a deliberately compact viewport so the
        # prompt and composer can be centred as one unit without creating a
        # meaningless scrollbar before any conversation exists.
        empty_layout.setContentsMargins(60, 20, 60, 20)
        empty_layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty_state = QLabel("有什么可以帮你的吗？\n和桌宠开始一段新的对话")
        self.empty_state.setObjectName("empty-state")
        self.empty_state.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty_state.setWordWrap(True)
        empty_layout.addWidget(self.empty_state)
        self.timeline_host = QWidget()
        self.timeline_host.setObjectName("message-timeline")
        self.message_host_layout = QVBoxLayout(self.timeline_host)
        # UI-1：初始值只是建窗时的兜底，真实边距由 ``_apply_content_axis`` 按
        # viewport 宽度算（宽窗居中、窄窗最小轴、紧凑布局小边距）。
        self.message_horizontal_margin = CONTENT_SIDE_MARGIN
        self.message_host_layout.setContentsMargins(
            self.message_horizontal_margin, 30, self.message_horizontal_margin, 30
        )
        self.message_host_layout.setSpacing(24)
        self.message_bottom_spacer = QSpacerItem(
            0, 0, QSizePolicy.Policy.Minimum, QSizePolicy.Policy.Expanding
        )
        self.message_host_layout.addSpacerItem(self.message_bottom_spacer)
        self.message_stack.addWidget(self.empty_page)
        self.message_stack.addWidget(self.timeline_host)
        self.scroll.setWidget(self.message_view)
        # 用户上翻阅读历史时暂停自动滚底；回到底部或开始新回复时恢复跟随
        self.scroll.verticalScrollBar().valueChanged.connect(self._on_scroll_value_changed)
        # 内容高度（maximum）变化时补上贴底：只在用户没有手动上翻（跟随中）时动手，
        # 否则会把正在读历史的用户一次次拽回底部。
        self.scroll.verticalScrollBar().rangeChanged.connect(self._on_scroll_range_changed)
        self.scroll.setAutoFillBackground(True)
        self.scroll.viewport().installEventFilter(self)
        self.scroll.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        chat_main_layout.addWidget(self.scroll)

        self.composer_card = QFrame(chat_main)
        self.composer_card.setObjectName("floating-composer")
        composer_card_layout = QVBoxLayout(self.composer_card)
        self.composer_card_layout = composer_card_layout
        composer_card_layout.setContentsMargins(76, 8, 76, 20)
        self.composer = ChatComposer(self.composer_card)
        shadow = QGraphicsDropShadowEffect(self.composer)
        shadow.setBlurRadius(22)
        shadow.setOffset(0, 5)
        shadow.setColor(QColor(32, 42, 61, 35))
        self.composer.setGraphicsEffect(shadow)
        composer_card_layout.addWidget(self.composer)
        self.input = self.composer.input
        self.send = self.composer.send
        chat_main_layout.addWidget(self.composer_card)
        self.content_bottom_spacer = QSpacerItem(
            0, 0, QSizePolicy.Policy.Minimum, QSizePolicy.Policy.Expanding
        )
        chat_main_layout.addSpacerItem(self.content_bottom_spacer)

        self.sidebar_scrim = SidebarScrim(self.phone_shell)
        self.sidebar_scrim.setObjectName("sidebar-scrim")
        self.sidebar_scrim.hide()

        self.title = self.title_label
        self._set_empty_state(True)

    def _connect(self) -> None:
        self.minimize_button.clicked.connect(self.showMinimized)
        self.close_button.clicked.connect(self.close)
        self.pin_button.clicked.connect(self.toggle_always_on_top)
        self.new_session_button.clicked.connect(self.new_session)
        self.delete_session_button.clicked.connect(self.delete_current_session)
        self.clear_button.clicked.connect(self.clear_session)
        self.sidebar_toggle_button.clicked.connect(self.toggle_sidebar)
        self.sidebar_scrim.clicked.connect(self.close_sidebar)
        self.follow_button.toggled.connect(self.set_follow_pet)
        self.session_list.currentRowChanged.connect(self._on_session_changed)
        self.session_list.itemClicked.connect(self._on_session_item_clicked)
        self.multi_select_button.clicked.connect(self.toggle_multi_select_mode)
        self.batch_pin_button.clicked.connect(self.pin_selected_sessions)
        self.batch_delete_button.clicked.connect(self.delete_selected_sessions)
        self.composer.send_requested.connect(self.send_message)
        self.service.started.connect(self._started)
        self.service.delta.connect(self._delta)
        self.service.activity.connect(self._activity)
        self.service.finished.connect(self._finished)
        self.service.discarded.connect(self._controller.discard_reply)
        self.service.error.connect(self._error)
        self.service.stopped.connect(self._stopped)
        # 执行卡片（工具进度）的展示归 activity_view.ExecCardPresenter：本窗只提供
        # 「本节对话是谁」与「在途气泡在哪」两个读数，不持有节流/登记逻辑。
        self.exec_cards = ExecCardPresenter(
            session_id_provider=self._current_session_id,
            bubble_provider=lambda: self._bubble,
            on_rendered=self._update_conversation_height,
            parent=self,
        )
        self.exec_cards.attach()

    def toggle_sidebar(self) -> None:
        if self._compact_layout:
            if self.sidebar.isVisible():
                self.close_sidebar()
            else:
                self._show_overlay_sidebar()
            return
        self._sidebar_open = not self.sidebar.isVisible()
        self.sidebar.setVisible(self._sidebar_open)

    def close_sidebar(self) -> None:
        if not self._compact_layout:
            return
        self.sidebar.hide()
        self.sidebar_scrim.hide()

    def _show_overlay_sidebar(self) -> None:
        if not self._compact_layout:
            return
        self._position_overlay_sidebar()
        self.sidebar_scrim.show()
        self.sidebar_scrim.raise_()
        self.sidebar.show()
        self.sidebar.raise_()

    def _position_overlay_sidebar(self) -> None:
        rect = self.phone_shell.rect()
        drawer_width = min(286, max(220, int(rect.width() * 0.76)))
        self.sidebar.setFixedWidth(drawer_width)
        self.sidebar.setGeometry(0, 0, drawer_width, rect.height())
        actual_width = self.sidebar.width()
        self.sidebar_scrim.setGeometry(
            actual_width, 0, max(0, rect.width() - actual_width), rect.height()
        )

    def _update_responsive_layout(self) -> None:
        compact = self.width() < 880
        self.setProperty("compactLayout", compact)
        if compact != self._compact_layout:
            self._compact_layout = compact
            if compact:
                self.root_layout.removeWidget(self.sidebar)
                self.sidebar.setParent(self.phone_shell)
                self.sidebar.setProperty("overlayDrawer", True)
                self.sidebar.hide()
                self.sidebar_scrim.hide()
            else:
                self.sidebar_scrim.hide()
                self.sidebar.setFixedWidth(238)
                self.root_layout.insertWidget(0, self.sidebar)
                self.sidebar.setProperty("overlayDrawer", False)
                self.sidebar.show()
                self._sidebar_open = True
            self.sidebar.style().unpolish(self.sidebar)
            self.sidebar.style().polish(self.sidebar)
        if compact and self.sidebar.isVisible():
            self._position_overlay_sidebar()

    def _style(self) -> None:
        try:
            stylesheet = (Path(__file__).with_name("modern_styles.qss")).read_text(encoding="utf-8")
            self._bg_pixmap = self._resolve_bg_pixmap()
            self._bg_scaled = None
            self._set_background_surface_transparency(self._bg_pixmap is not None)
            if self._bg_pixmap is not None:
                overlay_theme = self._bg_theme or {"accent": self._base_accent, "dark": False}
                self.accent_color = overlay_theme["accent"]
                stylesheet += chat_themes.build_modern_custom_overlay_qss(
                    self.accent_color,
                    self.config.get("modern_chat_card_opacity", 84),
                )
            else:
                self.accent_color = self._base_accent
            self.setStyleSheet(stylesheet.replace("@ACCENT@", self.accent_color))
        except OSError:
            pass
        self._apply_header_avatar_style()
        self.update()

    def _set_background_surface_transparency(self, enabled: bool) -> None:
        """Prevent palette auto-fill from painting over a configured wallpaper."""
        self.phone_shell.setAutoFillBackground(not enabled)
        # These nested surfaces are already painted by modern_styles.qss. Auto
        # fill uses the native panel palette before QSS and caused the empty
        # page to become a grey band whenever a new conversation was opened.
        for widget in (
            self.scroll, self.scroll.viewport(), self.message_view,
            self.empty_page, self.timeline_host,
        ):
            widget.setAutoFillBackground(False)

    def _resolve_bg_pixmap(self):
        return self._read_background("modern_chat_background", resolve_bg_pixmap)

    def _apply_header_avatar_style(self) -> None:
        self.avatar_label.setStyleSheet("background: transparent; border: none; padding: 0;")

    def _apply_character_theme(self) -> None:
        root = Path(__file__).resolve().parents[2] / "assets" / "characters"
        self._character_manifest = load_character_manifest(root, self.character_id)
        chat = self._character_manifest.get("chat", {})
        chat = chat if isinstance(chat, dict) else {}
        alias = self.config.character_alias(self.character_id)
        self.character_name = alias or str(self._character_manifest.get("name") or chat.get("name") or self.character_id)
        self.accent_color = _safe_color(chat.get("theme_color"))
        self._base_accent = self.accent_color
        self.brand_label.setText(f"{self.character_name} AI")
        self._update_header_avatar()
        self._apply_header_avatar_style()

    def _update_header_avatar(self) -> None:
        pet_window = self.pet_link.pet_window
        icon_pixmap = getattr(pet_window, "icon_pixmap", None)
        pixmap = icon_pixmap(34) if callable(icon_pixmap) else QPixmap()
        if pixmap is not None and not pixmap.isNull():
            self.avatar_label.setText("")
            self.avatar_label.setPixmap(
                pixmap.scaled(
                    30, 30,
                    Qt.AspectRatioMode.KeepAspectRatio,
                    Qt.TransformationMode.SmoothTransformation,
                )
            )
            return
        self.avatar_label.clear()
        # issue #370：桌宠取不到画面时退回**显示名**首字（别名 → manifest → 目录 id），
        # 与经典窗同一口径；此前这里用 `character_id`，用户改过别名后会看到目录名的
        # 英文首字母（`S`）而不是「小」。
        self.avatar_label.setText(_initial(self.character_name))

    def _render_history_message(self, message) -> None:
        bubble = self._add(message.role, message.content)
        if message.reasoning or message.activity:
            bubble.restore_thinking(message.reasoning, message.activity)

    def _prepend_history_message(self, message) -> None:
        self._prepend(message.role, message.content, reasoning=message.reasoning, activity=message.activity)

    def _prepend(self, role: str, text: str, *, reasoning: str = "", activity: list[str] | None = None) -> MessageBubble:
        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        bubble = MessageBubble(role, text, self.character_id)
        bubble.pin_requested.connect(lambda bubble=bubble: self._pin_bubble(bubble))
        if reasoning or activity:
            bubble.restore_thinking(reasoning, activity)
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
        if not self._bulk_loading:
            QTimer.singleShot(0, self, self._update_conversation_height)

    def _add(self, role: str, text: str) -> MessageBubble:
        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        bubble = MessageBubble(role, text, self.character_id)
        bubble.pin_requested.connect(lambda bubble=bubble: self._pin_bubble(bubble))
        if role == "user":
            row.addStretch(1)
            row.addWidget(bubble)
        else:
            row.addWidget(bubble)
            row.addStretch(1)
        self.message_host_layout.insertLayout(self.message_host_layout.count() - 1, row)
        self._bubbles.append(bubble)
        self._set_empty_state(False)
        if self._bulk_loading:
            # 批量加载（_load / 加载更早）：每条只设自己的宽度，全量宽度刷新、
            # 高度重算与贴底由批量末尾统一做一次，消 O(n²) 与定时器风暴。
            self._set_bubble_width(bubble)
            return bubble
        self._update_bubble_widths()
        QTimer.singleShot(0, self, self._update_conversation_height)
        # 新内容必须入视：旧实现只挂 _update_conversation_height，从不贴底，
        # 于是「用户自己发的那条消息」整条落在视口下方（实测 gap 2773px，
        # 单条超长用户消息即可复现），后续流式回复也就跟着停在半路。
        # _bottom 立即贴底并排一拍补偿，布局落定后由 rangeChanged 继续追平。
        self._bottom(always=role == "user")
        return bubble

    def _update_conversation_height(self) -> None:
        """Center an empty composer; otherwise pin it below a top-down timeline."""
        if not hasattr(self, "scroll"):
            return
        empty = self.message_stack.currentWidget() is self.empty_page
        if empty:
            self.content_top_spacer.changeSize(
                0, 0, QSizePolicy.Policy.Minimum, QSizePolicy.Policy.Expanding
            )
            self.content_bottom_spacer.changeSize(
                0, 0, QSizePolicy.Policy.Minimum, QSizePolicy.Policy.Expanding
            )
            self.scroll.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
            self.scroll.setFixedHeight(150)
            self.chat_main_layout.setStretchFactor(self.scroll, 0)
        else:
            self.content_top_spacer.changeSize(
                0, 0, QSizePolicy.Policy.Minimum, QSizePolicy.Policy.Fixed
            )
            self.content_bottom_spacer.changeSize(
                0, 0, QSizePolicy.Policy.Minimum, QSizePolicy.Policy.Fixed
            )
            self.scroll.setMinimumHeight(0)
            self.scroll.setMaximumHeight(16777215)
            self.scroll.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
            self.chat_main_layout.setStretchFactor(self.scroll, 1)
        self.chat_main_layout.invalidate()
        self.message_host_layout.invalidate()

    def _apply_content_axis(self) -> None:
        """按当前 viewport 宽度落内容轴边距：消息区与输入区**同一条轴**。

        UI-1 契约（``docs/ASSISTANT-UI-DESIGN-2026-10-26.md`` §4.1）：标题、消息、
        输入共享同一边缘；宽窗多出来的宽度变成两侧留白（居中），正文列不越过
        ``CONTENT_MAX_WIDTH``。改前消息区固定 76（紧凑 22）、输入区固定 76（紧凑
        20），既不居中也不共享轴。
        """
        viewport_width = self.scroll.viewport().width() if self.scroll else self.width()
        axis = content_side_margin(viewport_width, compact=self._compact_layout)
        composer_margins = self.composer_card_layout.contentsMargins()
        if (axis == self.message_horizontal_margin
                and composer_margins.left() == axis
                and composer_margins.right() == axis
                and self.title_layout.contentsMargins().left() == axis):
            return
        self.message_horizontal_margin = axis
        self.message_host_layout.setContentsMargins(axis, 24, axis, 24)
        self.composer_card_layout.setContentsMargins(
            axis, 7, axis, 14 if self._compact_layout else 20
        )
        # 顶栏标题也落在同一条轴上（右侧窗口按钮仍贴窗口边缘，不跟着缩进）。
        title_margins = self.title_layout.contentsMargins()
        if title_margins.left() != axis:
            self.title_layout.setContentsMargins(
                axis, title_margins.top(), title_margins.right(), title_margins.bottom()
            )
        self._update_bubble_widths()

    def _set_bubble_width(self, bubble: MessageBubble) -> None:
        available = max(
            320,
            self.scroll.viewport().width() - 2 * self.message_horizontal_margin,
        )
        if bubble.role == "assistant":
            bubble.setMinimumWidth(available)
            bubble.setMaximumWidth(available)
        else:
            # UI-1：按正文自然宽度取宽，再受 500px 封顶——否则中文长句会被 QLabel
            # 压到最短词宽，一行一两个字地碎着排。
            target = min(USER_BUBBLE_MAX_WIDTH, max(220, bubble.content_width_hint()))
            bubble.setMinimumWidth(target)
            bubble.setMaximumWidth(target)

    def _order_session_rows(self, sessions) -> None:
        def session_order(value):
            try:
                stamp = datetime.fromisoformat(value.updated_at).timestamp()
            except (TypeError, ValueError):
                stamp = 0.0
            return (not bool(getattr(value, "pinned", False)), -stamp)

        sessions.sort(key=session_order)

    def _project_sessions(self, sessions) -> None:
        self.session_list.blockSignals(True)
        # QListWidget.clear() 不销毁 setItemWidget 挂上的行控件（viewport 子控件
        # 随每次刷新单调增长，实测泄漏）：先显式摘件再 deleteLater。
        for old_row in range(self.session_list.count()):
            old_item = self.session_list.item(old_row)
            old_widget = self.session_list.itemWidget(old_item)
            if old_widget is not None:
                self.session_list.removeItemWidget(old_item)
                old_widget.deleteLater()
        self.session_list.clear()
        selected = -1
        first_session_row = -1
        current_group = None
        for session in sessions:
            group = _session_group(session)
            if group != current_group:
                header = QListWidgetItem(group)
                header.setFlags(Qt.ItemFlag.NoItemFlags)
                header.setData(Qt.ItemDataRole.UserRole, None)
                header.setSizeHint(QSize(1, 27))
                self.session_list.addItem(header)
                current_group = group
            item = QListWidgetItem()
            item.setData(Qt.ItemDataRole.UserRole, session.session_id)
            item.setToolTip(session.session_id)
            item.setSizeHint(QSize(1, 36))
            self.session_list.addItem(item)
            if first_session_row < 0:
                first_session_row = self.session_list.row(item)
            row = SessionListRow(session, self.session_list)
            row.action_requested.connect(self._session_action)
            row.selection_requested.connect(self.set_session_selected)
            row.set_selection_mode(
                self._multi_select_mode,
                session.session_id in self._selected_session_ids,
            )
            self.session_list.setItemWidget(item, row)
            if session.session_id == self.session.session_id:
                selected = self.session_list.row(item)
        if selected < 0:
            selected = first_session_row
        self.session_list.setCurrentRow(selected)
        self.session_list.blockSignals(False)
        self.title_label.setText(_short_title(self.session))
        self.session_list.setToolTip(f"当前会话：{self.session.session_id[:8]}")

    def _on_session_changed(self, index: int) -> None:
        if index < 0 or self._multi_select_mode:
            return
        item = self.session_list.item(index)
        if item is not None and item.data(Qt.ItemDataRole.UserRole):
            self.select_session(str(item.data(Qt.ItemDataRole.UserRole)))

    def _on_session_item_clicked(self, item: QListWidgetItem) -> None:
        if not self._multi_select_mode:
            return
        session_id = item.data(Qt.ItemDataRole.UserRole)
        if session_id:
            session_id = str(session_id)
            self.set_session_selected(session_id, session_id not in self._selected_session_ids)

    def toggle_multi_select_mode(self) -> None:
        self.set_multi_select_mode(not self._multi_select_mode)

    def set_multi_select_mode(self, enabled: bool) -> None:
        self._multi_select_mode = bool(enabled)
        if not self._multi_select_mode:
            self._selected_session_ids.clear()
        self.batch_action_bar.setVisible(self._multi_select_mode)
        self.multi_select_button.setIcon(
            vector_widget_icon(
                self.multi_select_button,
                "remove" if self._multi_select_mode else "multi_select",
                16,
            )
        )
        self.multi_select_button.setToolTip(
            "退出批量管理" if self._multi_select_mode else "批量管理会话"
        )
        self._update_multi_select_caption()
        self._refresh_sessions()

    def set_session_selected(self, session_id: str, selected: bool) -> None:
        if not self._multi_select_mode:
            return
        if selected:
            self._selected_session_ids.add(str(session_id))
        else:
            self._selected_session_ids.discard(str(session_id))
        self._update_multi_select_caption()
        self._refresh_sessions()

    def _update_multi_select_caption(self) -> None:
        count = len(self._selected_session_ids)
        self.session_caption.setText(f"已选择 {count} 个对话" if self._multi_select_mode else "会话")
        enabled = count > 0
        self.batch_pin_button.setEnabled(enabled)
        self.batch_delete_button.setEnabled(enabled)

    def pin_selected_sessions(self) -> None:
        self._controller.update_session_labels(tuple(self._selected_session_ids), pin=True)
        self.set_multi_select_mode(False)

    def delete_selected_sessions(self) -> None:
        self._delete_sessions(tuple(self._selected_session_ids))

    def _session_action(self, session_id: str, operation: str) -> None:
        if operation == "delete":
            self._delete_sessions((session_id,))
            return
        if operation == "rename":
            session, _status = self.store.read_session(session_id, self.character_id)
            if session is None:
                return
            title, accepted = QInputDialog.getText(
                self, "重命名会话", "会话名称", text=_short_title(session),
            )
            if not accepted:
                return
            self._controller.update_session_labels((session_id,), title=str(title).strip()[:60])
        elif operation == "pin":
            self._controller.update_session_labels((session_id,), toggle_pin=True)
        self._refresh_sessions()

    def _after_session_deletion(self) -> None:
        self._multi_select_mode = False
        self._selected_session_ids.clear()
        self.batch_action_bar.hide()
        self._update_multi_select_caption()

    def _refresh_provider_label(self) -> None:
        self.provider_label.setText(self.settings.active_config.model)
        self.provider_label.setToolTip(self.settings.active_config.model)

    def _has_send_attachments(self) -> bool:
        return bool(self.composer.attachment_paths)

    def _clear_remember_input(self) -> None:
        self.input.clear()
        self.composer.clear_attachments()

    def _send_input(self, text: str) -> None:
        if self._reply_pending():
            return
        session_id = self._current_session_id()
        payload = self._prepare_attachments()
        if payload is not None and session_id == self._current_session_id():
            self._send_prepared(text, payload)

    def attachments_preparing(self) -> bool:
        """有没有一个"发送准备"任务在跑（测试/探针读它；只回答问题，不触发动作）。"""
        return self._attachments_prep.busy()

    def _prepare_attachments(self):
        """把附件取材（校验 + 读文本/ZIP/OOXML/PDF + 图片 base64）交给 worker 做完。

        **为什么不是"按下发送就直接读"**：`attachment_prompt()` / `image_payloads()` 会
        同步读文本、解 ZIP/OOXML、解析 PDF、base64 编码图片（单份 `.docx`/PDF 就是几十
        毫秒到几秒）。整段跑在 GUI 线程上，按下发送的那一下对话窗与桌宠一起停住。

        现在：GUI 线程只拿一份 `send_snapshot()`（纯路径元组，不 stat、不打开文件），
        真正的读取在一条**短命 worker 线程**上（`attachment_prepare.chat_send_payload`），
        结果经排队信号回到 GUI 线程；等待是 `QEventLoop.exec()`（事件循环照常转，
        CPU 不涨——不是 `while: processEvents` 空转）。

        三条纪律（与助手面板同款）：

        * **单飞**：同一时刻只允许一个准备任务（第二次点击只提示，不起第二条线程）；
        * **可取消**：关窗把 `_prep_closing` 立起来并让等待立刻收手，迟到的结果丢掉；
        * **可超时**：上限由附件个数算出来（`pet.prepare_wait`，不再是手写常数），
          完成事件一到就走；到点这一句不发、原因写清等的是什么与怎么重试。

        返回取材结果；**None = 这一句不发**（原因已上屏，输入与附件都留着）。
        """
        if self._attachments_prep.busy():
            self.composer._flash_notice(PREPARE_BUSY)
            return None
        previous = self.status.text()
        self.status.setText("正在准备附件…")
        try:
            outcome = self._attachments_prep.run(self.composer.attachment_paths)
        finally:
            # 关窗收口时窗口正在消失：不再往屏上写任何东西（`_prep_closing` 先于这次
            # 唤醒置位；此处只读 Python 属性，不碰 C++ 对象）。
            if not self._prep_closing:
                self.status.setText(previous)
        if self._prep_closing:
            return None
        if outcome.payload is None:
            retry = "，可以再按一次发送重试" if getattr(outcome, "retryable", False) else ""
            self.composer._flash_notice(
                f"这一句没有发出去：{outcome.reason}（输入与附件都还在{retry}）")
            return None
        payload = outcome.payload
        if payload.problems:
            # 校验被拒（文件被删/改坏/超限）：旧文案原样上屏，输入与附件都不动。
            self.composer._flash_notice("；".join(payload.problems))
            return None
        if payload.error:
            self.composer._flash_notice(payload.error)
            return None
        for reason in payload.notices:
            # 图片超限等"跳过但要说出来"的原因（旧 `image_payloads()` 同一条提示通道）
            self.composer._flash_notice(reason)
        return payload

    def _send_prepared(self, text: str, payload) -> None:
        """取材成功之后才是这一轮真正的发送（旧 `send_message` 的后半段）。

        `payload.paths` 是**这一轮**的附件快照：上屏的附件名、清空托盘、请求正文都以它
        为准——等待期间用户又加了文件，那些属于下一句（托盘里留着，不被这一轮吞掉）。
        """
        attachment_names = [path.name for path in payload.paths]
        display_text = text or "请查看附件"
        if attachment_names:
            display_text += "\n\n附件：" + "、".join(attachment_names)
        request_text = text or "请分析这些附件。"
        if payload.prompt:
            request_text += "\n\n" + payload.prompt
        # 只把这一轮真正交出去的附件从托盘里摘掉（不是一刀 clear）：等待期间新加的文件
        # 属于下一句。输入同理——用户在等待里又打了字，就别把新字一起清掉。
        if not self._controller.commit_user_message(display_text, request_text):
            return
        if self.input.toPlainText().strip() == text:
            self.input.clear()
        for path in payload.paths:
            self.composer.remove_attachment(path)
        self._begin_generation(
            request_text, image_payloads=list(payload.images), spoken_text=text)

    def _on_compaction_applied(self, session_id: str, summary: dict, session_updated_at: str) -> None:
        self._controller.apply_compaction(session_id, summary, session_updated_at)

    def _show_memory_pin_notice(self, notice: str) -> None:
        self.composer._flash_notice(notice)

    def _before_generation(self) -> None:
        self._stream_follow_output = True

    def _generation_summary(self):
        # 发送侧滚动摘要：被 covered 覆盖的消息不再进 history；摘要段插在
        # memory_text 之后、recall 之前。关掉 chat_auto_compact 时完全按旧行为
        # （全量 history、不注入摘要），已落盘的 summary 保留不删。
        auto_compact = bool(self.config.get("chat_auto_compact", True))
        summary_data = self.session.summary if isinstance(self.session.summary, dict) else {}
        summary_block = render_summary_block(summary_data.get("text")) if auto_compact else ""
        covered = set(summary_data.get("covered") or ()) if summary_block else set()
        return auto_compact, summary_data, summary_block, covered

    def _set_generation_input(self, config, spoken_text) -> None:
        # 4.5.0 记忆隐私（与助手面板同一条已定稿的运行时注记）：档 B 提炼只接受**用户
        # 上屏原话**。`text` 是"原话 + 附件正文"的拼接体，`ChatService` 从它反推原话就
        # 会把附件里的文件内容/图片当成用户说过的话提炼进长期记忆。`spoken_text` 为
        # None 的调用方 = 没有注入 → `ChatService` 逐字节沿用旧的"扫描最后一条纯文本
        # user 消息"逻辑（其它前端不变）。这个字段 `to_dict` 明确 pop 掉，不落盘。
        config.memory_extract_text = spoken_text

    def _after_generation_submit(self, config, roleplay_on, summary) -> None:
        auto_compact, summary_data, _summary_block, covered = summary
        if auto_compact:
            # 护栏/后台线程都在 compaction 内；边界可空，派发身份必须传（见 dispatch_scene）。
            prev_summary, prev_dropped = previous_summary(summary_data, self.session.roleplay)
            scene_anchor, scene_expect = dispatch_scene(self.session)
            schedule_compaction(
                config=self.config,
                store=self.store,
                session_id=self.session.session_id,
                character_id=self.character_id,
                messages=self.session.messages[:-1],
                covered_ids=covered,
                prev_summary=prev_summary,
                prev_summary_dropped=prev_dropped,
                roleplay_active=bool(roleplay_on),
                provider=self.service.provider,
                provider_config=config,
                on_summary=self.compaction_applied.emit,
                scene_anchor=scene_anchor,
                expect_identity=scene_expect,
            )
        self._bottom()

    def _activity(self, request_id: str, kind: str, text: str) -> None:
        """思考过程 / 联网进度：进气泡顶部的折叠面板，不进正文（随回复另存，见 _complete_finished）。"""
        if request_id != self._active_request_id or not self._bubble:
            return
        if kind == "reasoning":
            self._bubble.append_reasoning(text)
            self.status.setText("深度思考中…")
        else:
            self._bubble.add_activity(text)
            self.status.setText(str(text).strip()[:40])
        self._update_conversation_height()
        if self._stream_follow_output:
            self._bottom()

    def _delta(self, request_id: str, text: str) -> None:
        if request_id != self._active_request_id:
            return
        if not text:
            return
        if self._bubble:
            self._bubble.finish_thinking()
        self._pending_output += str(text)
        if not self._typewriter_timer.isActive():
            self._typewriter_timer.start()
        self.status.setText("生成中…")

    def _typewriter_tick(self) -> None:
        if self._pending_output:
            # Large SSE chunks are common. Drain them in small adaptive pieces
            # so output remains readable without making long answers sluggish.
            count = max(1, min(10, (len(self._pending_output) + 39) // 40))
            self._text += self._pending_output[:count]
            self._pending_output = self._pending_output[count:]
            if self._bubble:
                self._bubble.set_content(self._text)
                self._bubble.set_state("streaming")
            self._update_conversation_height()
            self.pet_link.streaming(self._text)
            if self._stream_follow_output:
                self._bottom()
        if not self._pending_output and self._pending_finish_text is not None:
            final_text = self._pending_finish_text
            self._pending_finish_text = None
            self._typewriter_timer.stop()
            self._complete_finished(final_text)

    def _finished(self, request_id: str, text: str) -> None:
        if not self._controller.begin_reply_settlement(request_id):
            return
        text = str(text or "")
        if not text.strip():
            self._error(request_id, "模型未返回任何内容，请稍后重试或检查模型配置。")
            return
        self._pending_finish_text = text
        # Reconcile the typewriter queue with the provider's authoritative
        # final response, including providers that emit no delta events.
        if text.startswith(self._text):
            self._pending_output = text[len(self._text):]
        else:
            # final 与已输出不一致（服务端截断/重写）：回到公共前缀处重打，
            # 避免整段重复显示
            common = 0
            limit = min(len(self._text), len(text))
            while common < limit and self._text[common] == text[common]:
                common += 1
            self._text = self._text[:common]
            self._pending_output = text[common:]
        if self._pending_output:
            if not self._typewriter_timer.isActive():
                self._typewriter_timer.start()
            return
        self._pending_finish_text = None
        self._complete_finished(text)

    def _complete_finished(self, text: str, *, closing=False) -> None:
        reasoning, activity = self._bubble.thinking_record if self._bubble else ("", [])
        self._controller.complete_reply(
            self._active_request_id,
            ChatMessage("assistant", text, reasoning=reasoning, activity=activity),
            follow_output=lambda: self._stream_follow_output,
            closing=closing,
        )

    def _render_complete_reply(self, text: str) -> None:
        if self._bubble:
            self._bubble.finish_thinking()
        super()._render_complete_reply(text)

    def _render_error(self, text: str) -> None:
        if self._bubble:
            self._bubble.finish_thinking()
            self._bubble.set_content("请求失败：" + str(text), markdown=False)
            self._bubble.set_state("error")

    def _discard_pending_output(self) -> None:
        self._typewriter_timer.stop()
        self._pending_output = ""
        self._pending_finish_text = None

    def _render_stopped_reply(self) -> None:
        if self._bubble:
            if self._text or self._bubble.has_thinking:
                self._bubble.finish_thinking()
                self._bubble.set_content(self._text)
                self._bubble.set_state("stopped")
            else:
                self._remove_bubble(self._bubble)

    def _move_to_prepend_anchor(self, bar, target: int) -> None:
        self._auto_scrolling = True
        try:
            bar.setValue(target)
        finally:
            self._auto_scrolling = False

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._update_responsive_layout()
        self._apply_content_axis()
        QTimer.singleShot(0, self, self._update_conversation_height)
        # 改尺寸会让所有气泡重新折行（_update_bubble_widths 改的是固定宽度），
        # 内容高度随之变化；原本贴在底部的读者会被留在半空。仍在跟随就重新贴底
        # ——显式改尺寸是有意操作，不该因此把最新消息甩出视口。
        if self._stream_follow_output:
            self._bottom()

    _EDGE_GRIP = 8

    def _edge_at(self, pos) -> set[str]:
        edges: set[str] = set()
        x, y = pos.x(), pos.y()
        if x < self._EDGE_GRIP:
            edges.add("left")
        elif x > self.width() - self._EDGE_GRIP:
            edges.add("right")
        if y < self._EDGE_GRIP:
            edges.add("top")
        elif y > self.height() - self._EDGE_GRIP:
            edges.add("bottom")
        return edges

    def _edge_cursor(self, edges: set[str]) -> Qt.CursorShape:
        if edges == {"left", "top"} or edges == {"right", "bottom"}:
            return Qt.CursorShape.SizeFDiagCursor
        if edges == {"right", "top"} or edges == {"left", "bottom"}:
            return Qt.CursorShape.SizeBDiagCursor
        if "left" in edges or "right" in edges:
            return Qt.CursorShape.SizeHorCursor
        if "top" in edges or "bottom" in edges:
            return Qt.CursorShape.SizeVerCursor
        return Qt.CursorShape.ArrowCursor

    def event(self, event) -> bool:  # noqa: N802
        # Hover 事件（WA_Hover）会持续投递到本窗口，即使光标位于未启用鼠标
        # 跟踪的子控件上方；用它刷新边缘缩放光标，避免进入窗口后光标卡死
        # 在缩放双箭头。位置始终是窗口本地坐标。
        if event.type() == QEvent.Type.HoverMove:
            self.setCursor(self._edge_cursor(self._edge_at(event.position())))
        elif event.type() == QEvent.Type.HoverLeave:
            self.setCursor(Qt.CursorShape.ArrowCursor)
        return super().event(event)

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            edges = self._edge_at(event.position())
            if edges:
                self._resize_edges = edges
                self._resize_global_start = event.globalPosition().toPoint()
                self._resize_start_geometry = self.geometry()
                self.setCursor(self._edge_cursor(edges))
                event.accept()
                return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if self._resize_global_start is not None and self._resize_start_geometry is not None:
            start = self._resize_start_geometry
            delta = event.globalPosition().toPoint() - self._resize_global_start
            x, y, w, h = start.x(), start.y(), start.width(), start.height()
            if "left" in self._resize_edges:
                x = start.x() + delta.x()
                w = start.width() - delta.x()
            if "right" in self._resize_edges:
                w = start.width() + delta.x()
            if "top" in self._resize_edges:
                y = start.y() + delta.y()
                h = start.height() - delta.y()
            if "bottom" in self._resize_edges:
                h = start.height() + delta.y()
            w = min(max(w, self.minimumWidth()), self.maximumWidth())
            h = min(max(h, self.minimumHeight()), self.maximumHeight())
            # 尺寸被 clamp 时位置必须随尺寸回退：左/上边缘止步于对侧边缘，
            # 否则窗口会被推出屏幕（如左边缘右拖越过最小宽度时整体右移）
            if "left" in self._resize_edges:
                x = start.right() - w
            if "top" in self._resize_edges:
                y = start.bottom() - h
            self.setGeometry(QRect(x, y, w, h))
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        self._resize_edges = set()
        self._resize_global_start = None
        self._resize_start_geometry = None
        super().mouseReleaseEvent(event)

    def leaveEvent(self, event) -> None:
        self.setCursor(Qt.CursorShape.ArrowCursor)
        super().leaveEvent(event)

    def eventFilter(self, obj, event):
        scroll = getattr(self, "scroll", None)
        if scroll is not None and obj is scroll.viewport() and event.type() == QEvent.Type.Resize:
            # UI-1：viewport 宽度是内容轴的真源（侧栏开合会改变它，而窗口宽度不变）。
            # 先按它重算边距，内部再按新边距重排气泡宽度。
            QTimer.singleShot(0, self, self._apply_content_axis)
        return super().eventFilter(obj, event)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        # 每次打开都是新构造的窗口（关闭即销毁）；仍保留这一手兜底：show 之后
        # 回到最新一条回复，而不是停在（可能的）旧滚动位置。系统自发的 show
        # （如从最小化还原）保留阅读位置。
        if not event.spontaneous():
            self._bottom(always=True)

    def _before_close(self) -> None:
        self._prep_closing = True
        self._attachments_prep.cancel(PREPARE_CLOSED)
        # Preserve an already received answer on close without replaying its animation.
        if self._pending_finish_text is not None:
            self._complete_finished(self._pending_finish_text, closing=True)
        else:
            super()._before_close()
