# -*- coding: utf-8 -*-
"""肥鱼助手面板（S4）：一个能真正对话、能干活的独立窗口。

**不复用 `ChatWindow`**（设计稿 §11-1）：聊天窗那 2777 行里有会话多选、历史分页、
跟随桌宠、背景主题、无边框缩放、滚动贴底欠账——助手要的是任务型的一格
（结论 + 步骤 + 思考折叠 + 执行卡片）。能复用的**叶子**照旧复用：Markdown 渲染、
`ThinkingPanel`、`ExecTaskCard`、执行卡片总线，以及**唯一的授权面**（确认卡在
`exec_runtime` → `exec_confirm`，本面板不碰授权）。

四条硬要求（§7.2，4.5.0 UX 返工后仍成立）：

1. 顶部常驻一行**轻量事实**：模型名 · 工作区（默认配置下就这两项；只有用户真的关掉
   了什么才追加「只读 / 工具已关闭」，执行开着时旁边一枚「命令需确认」小 chip）。读的
   就是 `build_agent_runtime` 那批键，摘要和真实闸门不会各说一套；这里**不再**有
   「权限 只读」式的警句墙（用户反馈：一屏安全警告太丑、太吓人）；
2. 中间是消息区（含执行卡片落点）+ 真正的空态，左侧是助手会话列表 + 新建，底部是
   悬浮输入面；
3. reasoning 折叠的标题是「思考中… / 思考过程」（`ThinkingPanel`，助手这格关掉表情
   前缀），正文过 `safe_reasoning` 的凭据闸；
4. 失败/被拒**照实显示**（原因码原样上屏），不卖萌遮盖、不把没做到的显示成完成。

生命周期（与聊天窗同一条）：每窗一个 `ChatService`；关窗走
`release_window_when_idle`——**在飞 worker 未退出前不销毁**（QThread 运行中被销毁
会让进程直接崩），退出后再删。
"""

from __future__ import annotations

import logging
import uuid
from pathlib import Path

from PySide6.QtCore import QEvent, Qt, QTimer, Signal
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
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from ..chat import agent_progress
from ..chat.activity_view import ExecCardPresenter
from ..chat.lifecycle import release_window_when_idle
from ..chat.models import ChatMessage
from ..chat.service import ChatService
from . import notes as notes_mod
from . import session as session_view
from . import turn as turn_mod
from .cards import (
    AVATAR_SIZE,
    ROLE_ASSISTANT,
    ROLE_USER,
    STATE_FAILED,
    STATE_STOPPED,
    STATE_STREAMING,
    AssistantBubble,
    AssistantEmptyState,
    AvatarView,
)
from .persona import resolve_persona

log = logging.getLogger(__name__)

#: 默认强调色（取不到主题时用；与 `pet/chat/modern_styles.qss` 的鲸鱼蓝一致）。
DEFAULT_ACCENT = "#4a5fa8"

#: 顶部高度与侧栏宽度（4.5.0 UX 返工的布局令牌；与 `assistant_styles.qss` 同值）。
HEADER_HEIGHT = 78
SIDEBAR_WIDTH = 210
#: 右侧抽屉（设置 / 任务记录）：380px，够放两张卡片又不把消息区挤没。
DRAWER_WIDTH = 380

#: 会话列表里一条的标题长度上限（长标题会把侧栏挤宽）。
TITLE_CHARS = 28

#: 失败/停止终态的**正文标记**：一屏与落盘同源，重开会话一眼看出这轮没做完。
#: 失败/停止是助手会话的一部分（只留在当前窗口会让重开的历史只剩用户问题），
#: 但它们绝不能读成一条完整回复——所以标记写进正文，而不是只挂在消息格状态上。
TERMINAL_FAILED_MARK = "（本轮失败，未完成）"
TERMINAL_STOPPED_MARK = "（本轮已按用户要求停下，未完成）"


def terminal_state_of(text: str) -> str:
    """从（落盘或屏上）正文认出终态：失败/停止 → 消息格状态，正常回复 → 空串。"""
    value = str(text or "")
    if TERMINAL_FAILED_MARK in value:
        return STATE_FAILED
    if TERMINAL_STOPPED_MARK in value:
        return STATE_STOPPED
    return ""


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

    #: 后台滚动摘要完成 → GUI 线程刷新内存快照：(session_id, summary, updated_at)
    compaction_applied = Signal(str, dict, str)

    def __init__(self, config, parent=None, *, pet_window=None, service=None) -> None:
        super().__init__(parent)
        self.config = config
        self.pet_window = pet_window
        self.setObjectName("assistant-window")
        self.setWindowTitle("肥鱼助手")
        self.setWindowFlags(Qt.WindowType.Window)
        self.setMinimumSize(820, 560)
        self.resize(900, 640)
        # 关闭即销毁（与聊天窗同一条）：销毁时机由 lifecycle 判定，不挂 WA_DeleteOnClose
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, False)
        self._release_scheduled = False

        self.settings = config.chat_settings()
        self.store = session_view.store(config)
        self.session = self._get_session()
        self.service = service if service is not None else ChatService(parent=self)
        # 助手任务正文**不进**进程级「回复完成」广播（4.5.0 终审阻断 B）：那条广播的
        # 消费者是 AI 回复朗读与灵动岛的 AI 预览/动效，两者都以"这是一条 AI 对话回复"
        # 为前提。助手沿用同一个 ChatService 实现（不复制第二套网络层），只在构造后
        # 关掉广播；自己的 finished 信号、会话落盘、档 B 提炼都不受影响。
        # 注入的 service 也照关：它同样是助手的会话（不是 AI 三前端之一）。
        _mute = getattr(self.service, "set_broadcast_finished", None)
        if callable(_mute):
            _mute(False)
        # 档 B 静默记忆提炼（4.5.0）：与 AI 对话同一套实现、同一套护栏，只有两点不同——
        # 记忆文件是助手自己的 `sessions[-inst]/assistant/memory.json`，模块闸读
        # `feature_id="assistant"`（关掉助手就不提炼）。
        self.service.memory_extract_hook = self._schedule_memory_extract
        self._bubbles: list[AssistantBubble] = []
        self._active_request_id: str | None = None
        #: 本轮 agent 运行环境（关闭时要拿它的执行协调器发布回合失效）
        self._active_runtime = None
        self._busy = False
        #: 视图是否"贴在底部"（用户往上翻就停跟；有新内容/自己滚到底就恢复）
        self._stick_to_bottom = True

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

        outer.addWidget(self._build_header())

        body = QHBoxLayout()
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(0)
        outer.addLayout(body, 1)

        body.addWidget(self._build_sidebar())

        # 主区（消息 + 输入）是一张白底的大面：窗口底是暖灰白，主区纯白，
        # 侧栏浅灰绿——三块面的层级靠色温与 1px 边框，不靠阴影或圆角卡片阵。
        self.main_frame = QFrame(self)
        self.main_frame.setObjectName("assistant-main")
        main = QVBoxLayout(self.main_frame)
        main.setContentsMargins(18, 16, 18, 12)
        main.setSpacing(10)
        body.addWidget(self.main_frame, 1)

        # 消息区与空态共用一个栈：没有消息时是真正的欢迎面（居中的头像 + 标题 +
        # 三个建议），而不是一片空白加一个"新对话"按钮。
        self.conversation = QScrollArea(self)
        self.conversation.setObjectName("assistant-conversation")
        self.conversation.setWidgetResizable(True)
        self.conversation.setFrameShape(QFrame.Shape.NoFrame)
        # 竖着滚就好：气泡自己会换行，横向滚动条只会是一条永远不该出现的干扰线。
        self.conversation.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.conversation_body = QWidget(self.conversation)
        self.conversation_body.setObjectName("assistant-conversation-body")
        self.conversation_layout = QVBoxLayout(self.conversation_body)
        self.conversation_layout.setContentsMargins(2, 2, 2, 2)
        self.conversation_layout.setSpacing(12)
        self.conversation_layout.addStretch(1)
        self.conversation.setWidget(self.conversation_body)

        self.empty_state = AssistantEmptyState(self)
        self.empty_state.suggestion_picked.connect(self._on_suggestion)
        self.conversation_stack = QStackedWidget(self)
        self.conversation_stack.setObjectName("assistant-conversation-stack")
        self.conversation_stack.addWidget(self.empty_state)
        self.conversation_stack.addWidget(self.conversation)
        main.addWidget(self.conversation_stack, 1)

        # 一轮的状态行（就绪 / 正在处理… / 完成 / 失败：原因原文）：贴着输入区上方
        # 右对齐。失败原因可能很长，所以它占的是整行宽度、可换行——不做省略号。
        state_row = QHBoxLayout()
        state_row.setContentsMargins(2, 0, 2, 0)
        state_row.addStretch(1)
        self.state_label = QLabel("就绪", self)
        self.state_label.setObjectName("assistant-state")
        self.state_label.setWordWrap(True)
        self.state_label.setTextFormat(Qt.TextFormat.PlainText)
        self.state_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse)
        state_row.addWidget(self.state_label, 0)
        main.addLayout(state_row)

        composer = QFrame(self)
        composer.setObjectName("assistant-composer")
        composer_layout = QHBoxLayout(composer)
        composer_layout.setContentsMargins(14, 8, 10, 8)
        composer_layout.setSpacing(8)
        self.input = QPlainTextEdit(composer)
        self.input.setObjectName("assistant-input")
        self.input.setPlaceholderText("要肥鱼帮你做什么？ Enter 发送")
        self.input.setFrameShape(QFrame.Shape.NoFrame)
        self.input.setFixedHeight(44)
        self.send_button = QPushButton("↑", composer)
        self.send_button.setObjectName("assistant-send")
        self.send_button.setFixedSize(34, 34)
        self.send_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.send_button.setToolTip("发送（Enter）")
        self.send_button.setAccessibleName("发送")
        self.send_button.setAutoDefault(False)
        self.send_button.setDefault(False)
        self.stop_button = QPushButton("停止", composer)
        self.stop_button.setObjectName("assistant-stop")
        self.stop_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.stop_button.hide()
        composer_layout.addWidget(self.input, 1)
        composer_layout.addWidget(self.stop_button, 0, Qt.AlignmentFlag.AlignBottom)
        composer_layout.addWidget(self.send_button, 0, Qt.AlignmentFlag.AlignBottom)
        main.addWidget(composer)

        # 右侧抽屉（裁决 6：抽屉，**不是**常驻第三栏）。**首次打开才建**：
        # 两页加起来近百个控件，而多数回合根本不打开抽屉——构造期不该付这份钱
        # （S4 实测：常建抽屉把面板构造从 29 ms / 28 控件抬到 290 ms / 131 控件）。
        self.drawer = None
        self.drawer_stack = None
        self.settings_drawer = None
        self.task_log_drawer = None
        self._body_layout = body
        self._sync_empty_state()

    def _build_header(self) -> QFrame:
        """78px 顶部：圆形头像 + 「肥鱼助手」+ 一行事实（模型 · 工作区）+ 轻量按钮。

        4.5.0 UX 返工：这里**不再**是"权限 只读"这种警句式大字墙，默认也看不到任何
        安全警告——默认配置下的这一行只有模型与工作区；执行开着时旁边一枚
        「命令需确认」小 chip 把"执行仍要确认"这件事说清楚（事实，不是警告）。
        """
        header = QFrame(self)
        header.setObjectName("assistant-header")
        header.setFixedHeight(HEADER_HEIGHT)
        row = QHBoxLayout(header)
        row.setContentsMargins(18, 10, 18, 10)
        row.setSpacing(12)

        self.header_avatar = AvatarView(AVATAR_SIZE, header)
        row.addWidget(self.header_avatar, 0, Qt.AlignmentFlag.AlignVCenter)

        titles = QVBoxLayout()
        titles.setContentsMargins(0, 0, 0, 0)
        titles.setSpacing(3)
        self.title_label = QLabel("肥鱼助手", header)
        self.title_label.setObjectName("assistant-title")
        self.status_label = QLabel("", header)
        self.status_label.setObjectName("assistant-status")
        titles.addWidget(self.title_label)
        titles.addWidget(self.status_label)
        row.addLayout(titles, 0)
        row.addStretch(1)

        self.exec_chip = QLabel("命令需确认", header)
        self.exec_chip.setObjectName("assistant-chip")
        self.exec_chip.setToolTip("执行命令前每次都弹确认框；确认只覆盖那一次")
        self.exec_chip.hide()
        row.addWidget(self.exec_chip, 0, Qt.AlignmentFlag.AlignVCenter)

        # 顶部右侧：设置 / 任务记录（右侧抽屉的两页，S5-2 / S6-6）——两个轻量描边
        # pill，不是两块灰色方块。
        self.settings_button = QPushButton("设置", header)
        self.settings_button.setObjectName("assistant-open-settings")
        self.settings_button.setProperty("variant", "pill")
        self.settings_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.settings_button.setAutoDefault(False)
        self.task_log_button = QPushButton("任务记录", header)
        self.task_log_button.setObjectName("assistant-open-tasklog")
        self.task_log_button.setProperty("variant", "pill")
        self.task_log_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.task_log_button.setAutoDefault(False)
        row.addWidget(self.settings_button, 0, Qt.AlignmentFlag.AlignVCenter)
        row.addWidget(self.task_log_button, 0, Qt.AlignmentFlag.AlignVCenter)
        return header

    def _build_sidebar(self) -> QFrame:
        """210px 会话栏：全宽的「新对话」pill + 会话列表（选中浅 accent 底）。"""
        sidebar = QFrame(self)
        sidebar.setObjectName("assistant-sidebar")
        sidebar.setFixedWidth(SIDEBAR_WIDTH)
        sidebar_layout = QVBoxLayout(sidebar)
        sidebar_layout.setContentsMargins(12, 14, 12, 12)
        sidebar_layout.setSpacing(10)
        self.new_session_button = QPushButton("＋ 新对话", sidebar)
        self.new_session_button.setObjectName("assistant-new-session")
        self.new_session_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.new_session_button.setAutoDefault(False)
        self.session_list = QListWidget(sidebar)
        self.session_list.setObjectName("assistant-session-list")
        self.session_list.setFrameShape(QFrame.Shape.NoFrame)
        # 会话标题是单行：过长就省略，不要在侧栏里长出一条横向滚动条
        self.session_list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.session_list.setTextElideMode(Qt.TextElideMode.ElideRight)
        self.session_list.setWordWrap(False)
        sidebar_layout.addWidget(self.new_session_button)
        sidebar_layout.addWidget(self.session_list, 1)
        return sidebar

    def _style(self) -> None:
        self.setStyleSheet(load_stylesheet(self.config))

    def _connect(self) -> None:
        self.send_button.clicked.connect(self.send_message)
        self.stop_button.clicked.connect(self.stop_message)
        self.new_session_button.clicked.connect(self.new_session)
        self.session_list.currentRowChanged.connect(self._on_session_row_changed)
        self.settings_button.clicked.connect(self.open_settings)
        self.task_log_button.clicked.connect(self.open_task_log)
        self.compaction_applied.connect(self._on_compaction_applied)
        self.input.installEventFilter(self)
        self.input.textChanged.connect(self._sync_send_enabled)
        # 消息区的可用宽度会随窗口与抽屉变化：视口一变就把气泡的宽度上限重算一遍。
        self.conversation.viewport().installEventFilter(self)
        bar = self.conversation.verticalScrollBar()
        bar.rangeChanged.connect(self._on_scroll_range_changed)
        bar.valueChanged.connect(self._on_scroll_value_changed)
        self._sync_send_enabled()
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
        elif obj is self.conversation.viewport() and event.type() == QEvent.Type.Resize:
            self._sync_bubble_widths()
        return super().eventFilter(obj, event)

    # ------------------------------------------------------------ 顶部摘要
    def status_text(self) -> str:
        return turn_mod.status_summary(self.config)

    def refresh_status(self) -> None:
        self.settings = self.config.chat_settings()
        self.status_label.setText(self.status_text())
        # 「命令需确认」只在执行真的开着时出现：默认配置下顶部一枚警告也不该有。
        self.exec_chip.setVisible(turn_mod.needs_confirmation(self.config))

    def chip_visible(self) -> bool:
        """顶部的「命令需确认」chip 现在看得见吗（测试/视觉自审用）。"""
        return not self.exec_chip.isHidden()

    def state_text(self) -> str:
        return self.state_label.text()

    def _set_state(self, text: str, *, kind: str = "") -> None:
        self.state_label.setText(str(text))
        self.state_label.setProperty("state", kind)
        style = self.state_label.style()
        if style is not None:
            style.unpolish(self.state_label)
            style.polish(self.state_label)

    # ------------------------------------------------------------ 抽屉与只读对话框
    def _ensure_drawer(self, page: int):
        """按需建抽屉（两页共用同一个抽屉容器；page: 0=设置 1=任务记录）。"""
        if self.drawer is None:
            from .settings import AssistantSettingsDrawer
            from .task_log import TaskLogDrawer

            self.drawer = QFrame(self)
            self.drawer.setObjectName("assistant-drawer")
            self.drawer.setFixedWidth(DRAWER_WIDTH)
            drawer_layout = QVBoxLayout(self.drawer)
            drawer_layout.setContentsMargins(0, 0, 0, 0)
            drawer_layout.setSpacing(0)
            self.settings_drawer = AssistantSettingsDrawer(self.config, self.drawer)
            self.task_log_drawer = TaskLogDrawer(self.config, self.drawer)
            self.drawer_stack = QStackedWidget(self.drawer)
            self.drawer_stack.setObjectName("assistant-drawer-stack")

            def _scroll_page(page: QWidget) -> QScrollArea:
                """抽屉页必须能滚：九条权限/人设的说明都长，硬塞进一屏会把行压扁。"""
                scroll = QScrollArea(self.drawer)
                scroll.setObjectName("assistant-drawer-scroll")
                scroll.setWidgetResizable(True)
                scroll.setFrameShape(QFrame.Shape.NoFrame)
                scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
                scroll.setWidget(page)
                return scroll

            self.drawer_stack.addWidget(_scroll_page(self.settings_drawer))
            self.drawer_stack.addWidget(_scroll_page(self.task_log_drawer))
            drawer_layout.addWidget(self.drawer_stack)
            self.drawer.hide()
            self._body_layout.addWidget(self.drawer)
            # 抽屉内的入口按钮：设置页 ↔ 任务记录页
            self.settings_drawer.settings_saved.connect(self._on_settings_saved)
            self.settings_drawer.exec_status_requested.connect(self.open_exec_status)
            self.settings_drawer.task_log_requested.connect(self.open_task_log)
        return self.drawer_stack

    def open_settings(self) -> None:
        """打开右侧「设置」抽屉（再点一次收起）。"""
        stack = self._ensure_drawer(0)
        # 用 isHidden 而不是 isVisible：面板本身没 show 过时子控件 isVisible 恒 False，
        # 那会让"再点一次收起"永远失效（也让测试读不到抽屉状态）。
        if not self.drawer.isHidden() and stack.currentIndex() == 0:
            self.drawer.hide()
            return
        self.settings_drawer.refresh()
        stack.setCurrentIndex(0)
        self.drawer.show()

    def open_task_log(self) -> None:
        """打开右侧「任务记录」抽屉并刷新一次（只读、不轮询）。"""
        stack = self._ensure_drawer(1)
        self.task_log_drawer.refresh()
        stack.setCurrentIndex(1)
        self.drawer.show()

    def drawer_page(self) -> str:
        """当前抽屉页（测试/面板状态用）：``""`` / ``"settings"`` / ``"task_log"``。"""
        if self.drawer is None or self.drawer.isHidden():
            return ""
        return "settings" if self.drawer_stack.currentIndex() == 0 else "task_log"

    def _on_settings_saved(self) -> None:
        """设置保存后刷新顶部摘要（权限/模型可能都变了）。"""
        self.refresh_status()

    def open_exec_status(self) -> None:
        """「可用配方与执行状态」：只读（复用 AI 侧那个对话框，不新造）。"""
        from ..chat.exec_status_dialog import ExecStatusDialog

        dialog = ExecStatusDialog(self.config, parent=self)
        dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        dialog.show()
        return dialog

    def open_agent_timeline(self) -> None:
        """「任务记录」的独立窗口版（与抽屉同源：只要 assistant 的条目）。"""
        from ..chat.agent_timeline_dialog import AgentTimelineDialog

        dialog = AgentTimelineDialog(
            self.config.dir,
            getattr(self.config, "instance_id", "") or "",
            session_view.character_id(),
            parent=self,
            # 严格归属：助手不继承角色的匿名老审计行（见 `agent_timeline.load_day`）。
            strict_ownership=True,
        )
        dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        dialog.show()
        return dialog

    # ------------------------------------------------------------ 输入
    def set_input_text(self, text: str) -> None:
        self.input.setPlainText(str(text or ""))

    def input_text(self) -> str:
        return self.input.toPlainText()

    def input_enabled(self) -> bool:
        """现在还能不能发下一句（忙的时候不能）。"""
        return not self._busy and self.input.isEnabled()

    def send_enabled(self) -> bool:
        """发送键是不是活的：空输入 / 忙的时候都禁用（空输入按下去只会什么都不发生）。"""
        return self.send_button.isEnabled()

    def _sync_send_enabled(self) -> None:
        self.send_button.setEnabled(
            not self._busy and bool(self.input_text().strip()))

    def _set_busy(self, busy: bool) -> None:
        self._busy = bool(busy)
        self.stop_button.setVisible(self._busy)
        self._sync_send_enabled()

    # ------------------------------------------------------------ 空态
    def empty_state_visible(self) -> bool:
        """消息区现在显示的是空态（欢迎面）吗。"""
        return self.conversation_stack.currentWidget() is self.empty_state

    def _sync_empty_state(self) -> None:
        """有消息就看消息区，没消息就看欢迎面。"""
        self.conversation_stack.setCurrentWidget(
            self.conversation if self._bubbles else self.empty_state)

    def suggestion_texts(self) -> list[str]:
        return self.empty_state.suggestion_texts()

    def pick_suggestion(self, text: str) -> None:
        """点一枚建议 chip：**只填进输入框并聚焦**，绝不替用户按发送。"""
        self.set_input_text(str(text))
        self.input.setFocus(Qt.FocusReason.OtherFocusReason)

    def _on_suggestion(self, text: str) -> None:
        self.pick_suggestion(text)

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
        self._sync_empty_state()

    def _add_bubble(self, role: str, text: str = "") -> AssistantBubble:
        bubble = AssistantBubble(role, text, self.conversation_body)
        self.conversation_layout.insertWidget(self.conversation_layout.count() - 1, bubble)
        self._bubbles.append(bubble)
        self._sync_empty_state()
        self._sync_bubble_widths()
        self._scroll_to_bottom()
        return bubble

    def _sync_bubble_widths(self) -> None:
        """把消息区的可用宽度发给每一格（内容宽度 + 角色上限 + 可用宽度三者取小）。

        这一步是必需的：富文本自动换行的 `QLabel` 自己报的首选宽度很小，不夹一遍的
        话气泡会被布局挤成一条窄柱（真机截图里正是这样）。
        """
        available = max(0, self.conversation.viewport().width() - 8)
        for bubble in self._bubbles:
            bubble.apply_available_width(available)

    def _load_session(self) -> None:
        self._clear_bubbles()
        for message in getattr(self.session, "messages", ()):
            bubble = self._add_bubble(message.role, message.content)
            if message.role != ROLE_ASSISTANT:
                continue
            if message.reasoning or message.activity:
                bubble.thinking.restore(message.reasoning, list(message.activity or ()))
            # 落盘的终态要恢复成终态：重开时"这轮失败了/被停下了"仍看得见，
            # 不会被画成一条正常完成的回复。
            state = terminal_state_of(message.content)
            if state:
                bubble.set_state(state)
        self._scroll_to_bottom()

    def _scroll_to_bottom(self) -> None:
        """贴底：用户没往上翻的时候，内容长高多少就跟到多底。

        只 `setValue(maximum())` 是不够的——此刻布局还没算完，`maximum()` 是**旧**
        范围（失败原因、步骤行都会让这一格瞬间长高）。所以真正负责跟底的是
        `rangeChanged`：范围一变就跳到底，除非用户自己往上滚了（`_stick_to_bottom`
        在 `valueChanged` 里按"是否还在底部"重算）。
        """
        self._stick_to_bottom = True
        bar = self.conversation.verticalScrollBar()
        bar.setValue(bar.maximum())

    def _scroll_to_bottom_soon(self) -> None:
        """等这一轮的布局算完再滚一次（贴底标志先立上，范围变化会自己跟上去）。"""
        self._stick_to_bottom = True
        QTimer.singleShot(0, self._scroll_to_bottom)

    def _on_scroll_range_changed(self, _minimum: int, _maximum: int) -> None:
        if self._stick_to_bottom:
            bar = self.conversation.verticalScrollBar()
            bar.setValue(bar.maximum())

    def _on_scroll_value_changed(self, value: int) -> None:
        bar = self.conversation.verticalScrollBar()
        self._stick_to_bottom = value >= bar.maximum() - 4

    # ------------------------------------------------------------ 发送
    def send_message(self) -> None:
        if self._busy:
            return
        text = self.input_text().strip()
        if not text:
            return
        self.refresh_status()
        if self._handle_remember(text):
            return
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
        self._active_runtime = plan.runtime
        self.service.send(plan.messages, plan.provider_config, request_id=request_id)
        # 发送侧滚动摘要（与 AI 对话同一条纪律：只改发给模型的那一份，原文不动）。
        # 助手没有扮演状态 → roleplay_active=False，不抽取扮演字段。
        try:
            turn_mod.schedule_compaction_for(
                self.config, plan, store=self.store, provider=self.service.provider,
                on_summary=self.compaction_applied.emit,
            )
        except Exception:  # noqa: BLE001 - 压缩是旁路，坏了不许影响对话
            log.exception("助手摘要调度失败（已跳过）")

    def _handle_remember(self, text: str) -> bool:
        """「记住：…」是**本地指令**，不发给模型（与 AI 对话同一口径）。

        返回 True 表示这条输入已经被指令吃掉（不再走回合装配）。
        """
        from ..chat.memory import parse_remember_command

        command = parse_remember_command(text)
        if command is None:
            return False
        reply = notes_mod.remember(session_view.memory(self.config), str(command))
        self._add_bubble(ROLE_USER, text)
        self._add_bubble(ROLE_ASSISTANT, reply)
        self._append_turn_to_session(text, reply)
        self._set_state("已记下" if "记住" in reply else "没记下")
        self.set_input_text("")
        return True

    def _append_turn_to_session(self, user_text: str, reply: str) -> None:
        """把一问一答写进助手会话（本地指令也要在历史里看得见）。"""
        messages = [ChatMessage(ROLE_USER, user_text), ChatMessage(ROLE_ASSISTANT, reply)]
        synced, _absorbed = self.store.append_messages(self.session, messages)
        if synced is None:
            self.session.messages.extend(messages)
            self.store.save(self.session)
        else:
            self.session = synced
        self.refresh_sessions()

    def pin_last_reply(self) -> bool:
        """「钉为记忆」：把最近一条**助手回复**钉进助手记忆。

        返回是否真的写成功（含"已经有了"也算成功——幂等）。
        """
        for bubble in reversed(self._bubbles):
            if bubble.role != ROLE_ASSISTANT:
                continue
            text = bubble.text().strip()
            if not text:
                continue
            reply = notes_mod.pin(session_view.memory(self.config), text)
            self._set_state("已钉为记忆" if "已钉" in reply else reply[:40])
            return "已钉" in reply
        return False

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
            reasoning, activity = self._bubble_records(bubble)
        self._persist_assistant_message(text, reasoning, activity)
        self._active_request_id = None
        self._active_runtime = None
        self._set_busy(False)
        self._set_state("完成")
        self.refresh_sessions()
        self._scroll_to_bottom_soon()

    def _on_error(self, request_id: str, text: str) -> None:
        if not self._is_current(request_id):
            return
        # 失败原因会**落盘**（正文 + 步骤行 activity），下一轮还会作为历史进模型上下文：
        # 先过既有的凭据闸（服务端错误正文常把请求内容原样回显，包括 key）。闸只替换
        # 命中凭据的那段文字，失败事实与"未完成"结构一个字都不改。
        reason = agent_progress.safe_error_text(text) or text
        bubble = self._active_bubble()
        reasoning, activity = "", []
        if bubble is not None:
            bubble.fail(reason)
            reasoning, activity = self._bubble_records(bubble)
        # 失败也是会话的一部分：落盘一条**明确标着未完成**的助手消息。只留在当前窗口
        # 的话，重开会话就只剩用户那句问题，用户会以为回复丢了（或做完了）。
        self._persist_assistant_message(
            self._terminal_content(bubble, TERMINAL_FAILED_MARK, reason), reasoning, activity)
        self._active_request_id = None
        self._active_runtime = None
        self._set_busy(False)
        # 失败照实写进状态行（含原因原文，只过凭据闸），不美化
        self._set_state(f"失败：{reason}", kind=STATE_FAILED)
        self.refresh_sessions()
        # 原因原文可能很长：滚到底，别让它被裁在视口下面
        self._scroll_to_bottom_soon()

    def _on_stopped(self, request_id: str) -> None:
        if not self._is_current(request_id):
            return
        bubble = self._active_bubble()
        reasoning, activity = "", []
        if bubble is not None:
            bubble.stopped()
            reasoning, activity = self._bubble_records(bubble)
        # 停下同理：落盘并标成"未完成"，不把半截正文当成一条完整回复。
        self._persist_assistant_message(
            self._terminal_content(bubble, TERMINAL_STOPPED_MARK), reasoning, activity)
        self._active_request_id = None
        self._active_runtime = None
        self._set_busy(False)
        self._set_state("已停下（未完成）", kind="stopped")
        self.refresh_sessions()
        self._scroll_to_bottom_soon()

    @staticmethod
    def _bubble_records(bubble) -> tuple[str, list]:
        """本格可见的证据（思考记录 + 状态行）：成功与失败/停止落盘同源。"""
        reasoning, activity = bubble.thinking.record
        return reasoning, list(activity) + [line for line in bubble.steps_text().splitlines()]

    @staticmethod
    def _terminal_content(bubble, mark: str, reason: str = "") -> str:
        """终态正文：已经流出来的半截正文照留，后面接一句"这轮没做完"的标记。

        标记一屏与落盘同源，`terminal_state_of` 靠它把重开的历史画回失败/停止态。
        """
        partial = str(bubble.text() if bubble is not None else "").strip()
        note = f"{mark}原因：{reason}" if str(reason or "").strip() else mark
        return f"{partial}\n\n{note}" if partial else note

    def _on_compaction_applied(self, session_id: str, summary: dict, _updated_at: str) -> None:
        """后台压缩成功：把内存快照对齐到盘上那份（摘要 + 可能被并发的消息）。"""
        if session_id != self._current_session_id():
            return
        fresh = self.store.load(session_id, session_view.character_id())
        if fresh is None:
            return
        self.session = fresh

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

    def _schedule_memory_extract(self, user_text: str, reply_text: str, provider,
                                 provider_config) -> None:
        """档 B：回复完成后的静默记忆提炼（护栏/后台线程都在 `memory_extract` 里）。

        `ChatService` 只给两样东西：本轮**用户原文**与**助手最终可见正文**——
        工具 stdout / 文件正文 / 附件 / 审计行 / 步骤播报都不在这条链上，所以提炼
        永远不会把"工具看到的东西"当成对话记下来。这里**不额外读** `activity`。

        静默是硬要求：任何异常只写日志，绝不影响对话与落盘。
        """
        try:
            from ..chat.memory_extract import schedule_extraction

            schedule_extraction(
                config=self.config,
                memory_path=session_view.memory_path_for(self.config),
                user_text=user_text,
                reply_text=reply_text,
                provider=provider,
                provider_config=provider_config,
                feature_id="assistant",
            )
        except Exception:  # noqa: BLE001 - 提炼是旁路，坏了不许影响对话
            log.exception("助手记忆提炼调度失败（已静默）")

    # ------------------------------------------------------------ 收口
    def _supersede_in_flight_turn(self) -> None:
        """关窗 = 放弃本回合：向执行协调器发布一条**新回合**，让旧回合作废。

        语义与"用户又输入了一句"完全相同（`ExecRuntime.bind_turn` 的同一条闸）：
        旧 `turn_uid` 的迟到确认/提交会被协调器以 `turn_superseded` 硬拒，
        而不是在用户关掉面板之后继续执行。没有执行器（默认关）时是空操作。
        """
        runtime = getattr(self, "_active_runtime", None)
        coordinator = getattr(runtime, "exec_coordinator", None)
        if coordinator is None:
            return
        try:
            coordinator.request_turn_supersede(f"closed-{uuid.uuid4().hex}")
        except Exception:  # noqa: BLE001 - 收口路径不许抛
            log.exception("助手关窗时发布回合失效失败（不影响关窗）")
        self._active_runtime = None

    def _release(self) -> None:
        """关窗收口：先停，再交给 lifecycle 判"现在删还是等 worker 退"。

        幂等（`_release_scheduled` 在 lifecycle 里钉一次），所以 `done()` 与
        `closeEvent()` 都调它是安全的。
        """
        self._supersede_in_flight_turn()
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
