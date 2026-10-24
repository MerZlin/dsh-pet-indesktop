# -*- coding: utf-8 -*-
"""肥鱼助手面板（S4）：一个能真正对话、能干活的独立窗口。

**不复用 `ChatWindow`**（设计稿 §11-1）：聊天窗那 2777 行里有会话多选、历史分页、
跟随桌宠、背景主题、无边框缩放、滚动贴底欠账——助手要的是任务型的一格
（结论 + 步骤 + 思考折叠 + 执行卡片）。能复用的**叶子**照旧复用：Markdown 渲染、
`ThinkingPanel`、`ExecTaskCard`、执行卡片总线，以及**唯一的授权面**（确认卡在
`exec_runtime` → `exec_confirm`，本面板不碰授权）。

四条硬要求（§7.2）：

1. 顶部常驻：**模型名 · 工作区 · 权限状态**（读的就是 `build_agent_runtime` 那批键，
   摘要和真实闸门不会各说一套）；
2. 中间是消息区（含执行卡片落点），左侧是助手会话列表 + 新建，底部是输入；
3. reasoning 折叠的标题是「思考中… / 思考过程」（`ThinkingPanel` 自带），正文过
   `safe_reasoning` 的凭据闸；
4. 失败/被拒**照实显示**（原因码原样上屏），不卖萌遮盖、不把没做到的显示成完成。

生命周期（与聊天窗同一条）：每窗一个 `ChatService`；关窗走
`release_window_when_idle`——**在飞 worker 未退出前不销毁**（QThread 运行中被销毁
会让进程直接崩），退出后再删。
"""

from __future__ import annotations

import logging
import uuid
from pathlib import Path

from PySide6.QtCore import QEvent, Qt
from PySide6.QtWidgets import (
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QPlainTextEdit,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from ..chat.activity_view import ExecCardPresenter
from ..chat.lifecycle import release_window_when_idle
from ..chat.models import ChatMessage
from ..chat.service import ChatService
from . import session as session_view
from . import turn as turn_mod
from .cards import (
    ROLE_ASSISTANT,
    ROLE_USER,
    STATE_FAILED,
    STATE_STREAMING,
    AssistantBubble,
)
from .persona import resolve_persona

log = logging.getLogger(__name__)

#: 默认强调色（取不到主题时用；与 `pet/chat/modern_styles.qss` 的鲸鱼蓝一致）。
DEFAULT_ACCENT = "#4a5fa8"

#: 会话列表里一条的标题长度上限（长标题会把侧栏挤宽）。
TITLE_CHARS = 28


def accent_for(config) -> str:
    """沿用现有主题的强调色：`modern_chat_background=builtin:<theme>` 命中主题就取它。"""
    try:
        from ..chat.themes import get_theme

        value = str(config.get("modern_chat_background", "") or "").strip()
        if value.startswith("builtin:"):
            theme = get_theme(value[8:])
            if theme and theme.get("accent"):
                return str(theme["accent"])
    except Exception:  # noqa: BLE001 - 取色失败只影响观感
        log.debug("助手取主题色失败（用默认）", exc_info=True)
    return DEFAULT_ACCENT


def load_stylesheet(config) -> str:
    """读同目录的 `assistant_styles.qss` 并把 `__ACCENT__` 换成当前主题色。"""
    path = Path(__file__).resolve().parent / "assistant_styles.qss"
    try:
        template = path.read_text(encoding="utf-8")
    except OSError:
        log.warning("助手样式文件读取失败（用空样式）：%s", path)
        return ""
    return template.replace("__ACCENT__", accent_for(config))


class AssistantPanel(QDialog):
    """助手主面板（非模态；关闭即销毁）。"""

    def __init__(self, config, parent=None, *, pet_window=None, service=None) -> None:
        super().__init__(parent)
        self.config = config
        self.pet_window = pet_window
        self.setObjectName("assistant-window")
        self.setWindowTitle("肥鱼助手")
        self.setWindowFlags(Qt.WindowType.Window)
        self.setMinimumSize(720, 520)
        self.resize(900, 640)
        # 关闭即销毁（与聊天窗同一条）：销毁时机由 lifecycle 判定，不挂 WA_DeleteOnClose
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, False)
        self._release_scheduled = False

        self.settings = config.chat_settings()
        self.store = session_view.store(config)
        self.session = self._get_session()
        self.service = service if service is not None else ChatService(parent=self)
        self._bubbles: list[AssistantBubble] = []
        self._active_request_id: str | None = None
        self._busy = False

        self._build()
        self._style()
        self._connect()
        self.refresh_status()
        self.refresh_sessions()
        self._load_session()

    # ------------------------------------------------------------ 数据
    def _get_session(self):
        latest = self.store.latest(session_view.character_id())
        if latest is not None:
            return latest
        return session_view.new_session(
            self.config,
            provider_id=self.settings.active_provider,
            system_prompt=resolve_persona(self._persona_raw()),
        )

    def _persona_raw(self) -> str:
        value = self.config.get("assistant_persona", "")
        return value if isinstance(value, str) else ""

    # ------------------------------------------------------------ 构建
    def _build(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        header = QFrame(self)
        header.setObjectName("assistant-header")
        header_layout = QVBoxLayout(header)
        header_layout.setContentsMargins(14, 10, 14, 10)
        header_layout.setSpacing(3)
        self.title_label = QLabel("肥鱼助手", header)
        self.title_label.setObjectName("assistant-title")
        self.status_label = QLabel("", header)
        self.status_label.setObjectName("assistant-status")
        self.state_label = QLabel("就绪", header)
        self.state_label.setObjectName("assistant-state")
        header_layout.addWidget(self.title_label)
        header_layout.addWidget(self.status_label)
        header_layout.addWidget(self.state_label)
        outer.addWidget(header)

        body = QHBoxLayout()
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(0)
        outer.addLayout(body, 1)

        sidebar = QFrame(self)
        sidebar.setObjectName("assistant-sidebar")
        sidebar.setFixedWidth(190)
        sidebar_layout = QVBoxLayout(sidebar)
        sidebar_layout.setContentsMargins(10, 10, 10, 10)
        sidebar_layout.setSpacing(8)
        self.new_session_button = QPushButton("+ 新对话", sidebar)
        self.new_session_button.setObjectName("assistant-new-session")
        self.session_list = QListWidget(sidebar)
        self.session_list.setObjectName("assistant-session-list")
        # 会话标题是单行：过长就省略，不要在侧栏里长出一条横向滚动条
        self.session_list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.session_list.setTextElideMode(Qt.TextElideMode.ElideRight)
        self.session_list.setWordWrap(False)
        sidebar_layout.addWidget(self.new_session_button)
        sidebar_layout.addWidget(self.session_list, 1)
        body.addWidget(sidebar)

        main = QVBoxLayout()
        main.setContentsMargins(12, 12, 12, 12)
        main.setSpacing(8)
        body.addLayout(main, 1)

        self.conversation = QScrollArea(self)
        self.conversation.setObjectName("assistant-conversation")
        self.conversation.setWidgetResizable(True)
        self.conversation_body = QWidget(self.conversation)
        self.conversation_body.setObjectName("assistant-conversation-body")
        self.conversation_layout = QVBoxLayout(self.conversation_body)
        self.conversation_layout.setContentsMargins(6, 6, 6, 6)
        self.conversation_layout.setSpacing(10)
        self.conversation_layout.addStretch(1)
        self.conversation.setWidget(self.conversation_body)
        main.addWidget(self.conversation, 1)

        composer = QFrame(self)
        composer.setObjectName("assistant-composer")
        composer_layout = QHBoxLayout(composer)
        composer_layout.setContentsMargins(10, 8, 10, 8)
        composer_layout.setSpacing(8)
        self.input = QPlainTextEdit(composer)
        self.input.setObjectName("assistant-input")
        self.input.setPlaceholderText("要它做什么？（Enter 发送，Shift+Enter 换行）")
        self.input.setFixedHeight(64)
        self.send_button = QPushButton("发送", composer)
        self.send_button.setObjectName("assistant-send")
        self.stop_button = QPushButton("停止", composer)
        self.stop_button.setObjectName("assistant-stop")
        self.stop_button.hide()
        composer_layout.addWidget(self.input, 1)
        composer_layout.addWidget(self.send_button, 0)
        composer_layout.addWidget(self.stop_button, 0)
        main.addWidget(composer)

    def _style(self) -> None:
        self.setStyleSheet(load_stylesheet(self.config))

    def _connect(self) -> None:
        self.send_button.clicked.connect(self.send_message)
        self.stop_button.clicked.connect(self.stop_message)
        self.new_session_button.clicked.connect(self.new_session)
        self.session_list.currentRowChanged.connect(self._on_session_row_changed)
        self.input.installEventFilter(self)
        self.service.started.connect(self._on_started)
        self.service.delta.connect(self._on_delta)
        self.service.activity.connect(self._on_activity)
        self.service.finished.connect(self._on_finished)
        self.service.error.connect(self._on_error)
        self.service.stopped.connect(self._on_stopped)
        # 执行卡片：归属过滤 + 100ms 节流都在既有 Presenter 里，本窗只给它两个读数
        self.exec_cards = ExecCardPresenter(
            session_id_provider=self._current_session_id,
            bubble_provider=self._active_bubble,
            parent=self,
        )
        self.exec_cards.attach()

    def eventFilter(self, obj, event):  # noqa: N802 (Qt 命名)
        if obj is self.input and event.type() == QEvent.Type.KeyPress:
            if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
                if not (event.modifiers() & Qt.KeyboardModifier.ShiftModifier):
                    self.send_message()
                    return True
        return super().eventFilter(obj, event)

    # ------------------------------------------------------------ 顶部摘要
    def status_text(self) -> str:
        model = self.settings.active_config.model
        return (
            f"模型 {model} · 工作区 {turn_mod.workspace_summary(self.config)}"
            f" · 权限 {turn_mod.permission_summary(self.config)}"
        )

    def refresh_status(self) -> None:
        self.settings = self.config.chat_settings()
        self.status_label.setText(self.status_text())

    def state_text(self) -> str:
        return self.state_label.text()

    def _set_state(self, text: str, *, kind: str = "") -> None:
        self.state_label.setText(str(text))
        self.state_label.setProperty("state", kind)
        style = self.state_label.style()
        if style is not None:
            style.unpolish(self.state_label)
            style.polish(self.state_label)

    # ------------------------------------------------------------ 输入
    def set_input_text(self, text: str) -> None:
        self.input.setPlainText(str(text or ""))

    def input_text(self) -> str:
        return self.input.toPlainText()

    def input_enabled(self) -> bool:
        return self.send_button.isEnabled()

    def _set_busy(self, busy: bool) -> None:
        self._busy = bool(busy)
        self.send_button.setEnabled(not self._busy)
        self.stop_button.setVisible(self._busy)

    # ------------------------------------------------------------ 会话
    def _current_session_id(self) -> str:
        return str(getattr(self.session, "session_id", "") or "")

    def refresh_sessions(self) -> None:
        self.session_list.blockSignals(True)
        try:
            self.session_list.clear()
            metas = self.store.list_meta(session_view.character_id())
            current = self._current_session_id()
            for index, meta in enumerate(metas):
                title = (meta.custom_title or meta.preview or "新对话")[:TITLE_CHARS]
                item = QListWidgetItem(title)
                item.setData(Qt.ItemDataRole.UserRole, meta.session_id)
                self.session_list.addItem(item)
                if meta.session_id == current:
                    self.session_list.setCurrentRow(index)
        finally:
            self.session_list.blockSignals(False)

    def _on_session_row_changed(self, row: int) -> None:
        if row < 0:
            return
        item = self.session_list.item(row)
        if item is None:
            return
        session_id = str(item.data(Qt.ItemDataRole.UserRole) or "")
        if not session_id or session_id == self._current_session_id():
            return
        self.select_session(session_id)

    def select_session(self, session_id: str) -> None:
        if self._busy:
            return
        session = self.store.load(session_id, session_view.character_id())
        if session is None:
            return
        self.session = session
        self._load_session()
        self.refresh_sessions()

    def new_session(self) -> None:
        if self._busy:
            return
        self.session = session_view.new_session(
            self.config,
            provider_id=self.settings.active_provider,
            system_prompt=resolve_persona(self._persona_raw()),
        )
        self._load_session()
        self.refresh_sessions()

    # ------------------------------------------------------------ 消息格
    def _active_bubble(self):
        return self._bubbles[-1] if self._bubbles else None

    def _clear_bubbles(self) -> None:
        for bubble in self._bubbles:
            bubble.setParent(None)
            bubble.deleteLater()
        self._bubbles = []

    def _add_bubble(self, role: str, text: str = "") -> AssistantBubble:
        bubble = AssistantBubble(role, text, self.conversation_body)
        self.conversation_layout.insertWidget(self.conversation_layout.count() - 1, bubble)
        self._bubbles.append(bubble)
        self._scroll_to_bottom()
        return bubble

    def _load_session(self) -> None:
        self._clear_bubbles()
        for message in getattr(self.session, "messages", ()):
            bubble = self._add_bubble(message.role, message.content)
            if message.role == ROLE_ASSISTANT and (message.reasoning or message.activity):
                bubble.thinking.restore(message.reasoning, list(message.activity or ()))
        self._scroll_to_bottom()

    def _scroll_to_bottom(self) -> None:
        bar = self.conversation.verticalScrollBar()
        bar.setValue(bar.maximum())

    # ------------------------------------------------------------ 发送
    def send_message(self) -> None:
        if self._busy:
            return
        text = self.input_text().strip()
        if not text:
            return
        self.refresh_status()
        try:
            plan = turn_mod.prepare_turn(
                self.config, user_text=text, session=self.session,
            )
        except Exception as exc:  # noqa: BLE001 - 装配失败要如实显示，不能静默
            log.exception("助手回合装配失败")
            self._set_state(f"失败：{exc}", kind=STATE_FAILED)
            return

        self.session = plan.session
        # 先落盘再发：装配/网络任何一步挂掉，用户的问题都还在。
        # `append_messages` 对"还没落盘的新会话"返回 (None, False)（那是并发删除路径的
        # 语义），所以新会话要走本地追加 + save 的兜底——与聊天窗同一条。
        synced, _absorbed = self.store.append_messages(self.session, [plan.user_message])
        if synced is None:
            self.session.messages.append(plan.user_message)
            self.store.save(self.session)
        else:
            self.session = synced
        self._add_bubble(ROLE_USER, plan.user_message.content)
        self._add_bubble(ROLE_ASSISTANT).set_state(STATE_STREAMING)
        self.set_input_text("")
        self._set_state("正在处理…")
        self._set_busy(True)

        request_id = uuid.uuid4().hex
        self._active_request_id = request_id
        self.service.send(plan.messages, plan.provider_config, request_id=request_id)

    def stop_message(self) -> None:
        if not self._busy:
            return
        try:
            self.service.stop()
        except Exception:  # noqa: BLE001 - 停止失败不许炸窗口
            log.exception("助手停止失败")

    def _is_current(self, request_id: str) -> bool:
        return self._active_request_id is not None and request_id == self._active_request_id

    # ------------------------------------------------------------ 服务信号
    def _on_started(self, request_id: str) -> None:
        if not self._is_current(request_id):
            return
        self._set_state("正在处理…")

    def _on_delta(self, request_id: str, text: str) -> None:
        if not self._is_current(request_id):
            return
        bubble = self._active_bubble()
        if bubble is None:
            return
        bubble.append_text(text)
        bubble.thinking.finish()
        self._scroll_to_bottom()

    def _on_activity(self, request_id: str, kind: str, text: str) -> None:
        if not self._is_current(request_id):
            return
        bubble = self._active_bubble()
        if bubble is None:
            return
        if kind == "reasoning":
            bubble.thinking.append_reasoning(text)
        else:
            bubble.add_step(text)
        self._scroll_to_bottom()

    def _on_finished(self, request_id: str, text: str) -> None:
        if not self._is_current(request_id):
            return
        bubble = self._active_bubble()
        reasoning, activity = "", []
        if bubble is not None:
            bubble.finish(text)
            reasoning, activity = bubble.thinking.record
            activity = list(activity) + [line for line in bubble.steps_text().splitlines()]
        self._persist_assistant_message(text, reasoning, activity)
        self._active_request_id = None
        self._set_busy(False)
        self._set_state("完成")
        self.refresh_sessions()

    def _on_error(self, request_id: str, text: str) -> None:
        if not self._is_current(request_id):
            return
        bubble = self._active_bubble()
        if bubble is not None:
            bubble.fail(text)
        self._active_request_id = None
        self._set_busy(False)
        # 失败照实写进状态行（含原因原文），不美化
        self._set_state(f"失败：{text}", kind=STATE_FAILED)
        self.refresh_sessions()

    def _on_stopped(self, request_id: str) -> None:
        if not self._is_current(request_id):
            return
        bubble = self._active_bubble()
        if bubble is not None:
            bubble.stopped()
        self._active_request_id = None
        self._set_busy(False)
        self._set_state("已停下（未完成）", kind="stopped")
        self.refresh_sessions()

    def _persist_assistant_message(self, text: str, reasoning: str, activity: list) -> None:
        message = ChatMessage(
            ROLE_ASSISTANT, str(text or ""), reasoning=str(reasoning or ""),
            activity=[str(line) for line in (activity or ())],
        )
        synced, _absorbed = self.store.append_messages(self.session, [message])
        if synced is None:
            # 会话文件不在（新会话尚未落盘 / 被并发删除）：本地追加 + 整份保存
            self.session.messages.append(message)
            self.store.save(self.session)
        else:
            self.session = synced

    # ------------------------------------------------------------ 收口
    def _release(self) -> None:
        """关窗收口：先停，再交给 lifecycle 判"现在删还是等 worker 退"。

        幂等（`_release_scheduled` 在 lifecycle 里钉一次），所以 `done()` 与
        `closeEvent()` 都调它是安全的。
        """
        try:
            self.service.stop()
        except Exception:  # noqa: BLE001 - 停止失败不许拦住关窗
            log.exception("助手关窗停止失败")
        release_window_when_idle(self, self.service)

    def done(self, result: int) -> None:  # noqa: N802 (Qt 命名)
        self._release()
        super().done(result)

    def closeEvent(self, event) -> None:  # noqa: N802 (Qt 命名)
        # 隐藏窗口也会收到 closeEvent；`closeEvent → reject → done()` 只在可见时发生，
        # 所以这里自己收口一次，保证"没 show 过就关"也不会漏掉销毁。
        self._release()
        super().closeEvent(event)
