# -*- coding: utf-8 -*-
"""助手的消息格、步骤时间线、意图卡与空态（第三版：蓝白工作台）。

方向词：**清爽蓝白，带桌宠本人**。用户在第三轮的原话是"配色走桌宠形象那样""太文艺"
"左上角字印算了，沿用之前做法用桌宠缩略图""设置页太丑太违和"，所以这一版：

- 助手头像、侧栏品牌、空态大图三处都是**同一张桌宠缩略图**（`chrome.PetAvatar`）；
- 消息：用户蓝底白字右对齐；助手是**白色圆角卡**（边 `#E4EBF7`、radius 14）+ 28px 头像；
- 步骤：浅蓝竖线 + 圆点/勾的时间线，整轮结束可折叠（数据一条不丢）；
- 失败：淡红底卡 + 首行人话结论 + 12px 灰字技术细节（原文照留）+「复制详情」；
- 空态：88px 桌宠大图（淡蓝光环）+「今天想让我做什么？」+ 三张**横向意图卡**，
  窄窗自动改竖排；点卡仍然**只填输入框、不替用户发送**。

能复用的叶子照旧复用：Markdown 渲染（`pet/chat/markdown_view`）、思考折叠
（`activity_view.ThinkingPanel`，自带凭据闸）、执行卡（`exec_card`）；授权面只有
`pet/chat/exec_confirm` 一个，本模块不碰。
"""

from __future__ import annotations

from html import escape

from PySide6.QtCore import QPointF, QSize, Qt, Signal
from PySide6.QtGui import QColor, QFont, QFontMetrics, QGuiApplication, QPainter, QPen
from PySide6.QtWidgets import (
    QBoxLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from ..chat.activity_view import ThinkingPanel
from ..chat.markdown_view import markdown_to_html
from . import theme
from .chrome import Chevron, PetAvatar, tinted_icon

#: 状态行最多留几条（越早的工具进度越没用，留最近的）。
MAX_STEP_LINES = 8

#: 消息**角色**常量（聊天协议的 role，与存储命名空间 `ASSISTANT_NAMESPACE` 是两回事）。
ROLE_USER = "user"
ROLE_ASSISTANT = "assistant"

#: 消息格的状态（决定卡片底色/描边与状态小字，**不**决定正文文案）。
STATE_STREAMING = "streaming"
STATE_DONE = "done"
STATE_FAILED = "failed"
STATE_STOPPED = "stopped"

#: 宽度上限（与主题令牌同值；消息区可用宽度还会再夹一层）。
USER_MAX_WIDTH = theme.USER_MAX_WIDTH
ASSISTANT_MAX_WIDTH = theme.ASSISTANT_MAX_WIDTH
#: 气泡的最小宽度与内边距（算首选宽度用）。
BUBBLE_MIN_WIDTH = 140
BUBBLE_PADDING_X = 48

#: 消息里的助手头像尺寸。
AVATAR_MESSAGE = theme.AVATAR_MESSAGE
ROLE_LABEL = "肥鱼助手"

#: 状态的**文字**说明（不单靠颜色区分终态）。
STATE_TAGS = {
    STATE_STREAMING: "进行中",
    STATE_FAILED: "未完成",
    STATE_STOPPED: "已停下",
}

#: 空态：桌宠大图 → 标题 → 一行说明 → 三张意图卡（点击只**填入**输入框）。
EMPTY_TITLE = "今天想让我做什么？"
EMPTY_HINT = "说一句就行——整理文件、读资料、跑命令、定提醒。"
EMPTY_INTENTS = (
    ("整理下载文件夹", "按类型归档截图", "file"),
    ("读一份资料", "提炼要点与结论", "web"),
    ("定个提醒", "到点提醒你", "todo"),
)

# ---------------------------------------------------------------- 步骤
STEP_OK = "ok"
STEP_RUNNING = "running"
STEP_NOTE = "note"
STEP_FAILED = "failed"
STEP_STOPPED = "stopped"

#: 播报行前缀里出现过的工具 glyph（`agent_progress` 的 spec 表）。屏幕上不再显示它们
#: ——图标由自绘节点承担，文本前缀留着会和节点重复画一次。
_STEP_GLYPHS = frozenset({
    "📁", "🔍", "📄", "🧠", "✍", "✍️", "✂", "✂️", "↩", "↩️", "📦",
    "👀", "🖥", "🖥️", "⏰", "🛠", "❗", "🚫", "✓", "✔", "✗", "✕", "×",
    "⚠", "·", "…", "→",
})


def split_step_glyph(line: str) -> tuple[str, str]:
    """把一行播报拆成 (前缀 glyph, 展示正文)。认不出的前缀原样留在正文里。"""
    text = str(line or "").strip()
    if not text:
        return "", ""
    for size in (2, 1):
        head = text[:size]
        if head in _STEP_GLYPHS:
            return head, text[size:].strip()
    token, _, rest = text.partition(" ")
    if token in _STEP_GLYPHS:
        return token, rest.strip()
    return "", text


def step_kind(line: str) -> str:
    """一行步骤的**语义**（只决定节点与颜色，**不改文字**）。

    可靠来源：播报行的前缀 glyph（`❗`/`🚫` = 失败/被拦下）、正文的「正在…」
    （`agent_progress` 的 PHASE_START 模板）、面板自己写的「失败：/已停下」。
    判断不出来的一律当普通记录（`note`）——不猜"未执行"，也不猜"已完成"。
    """
    glyph, body = split_step_glyph(line)
    text = body or str(line or "").strip()
    if text.startswith(("失败", "被拒", "没成功")) or glyph in {"❗", "🚫", "⚠", "×", "✗"}:
        return STEP_FAILED
    if "未完成" in text and ("停下" in text or "按用户要求" in text):
        return STEP_STOPPED
    if text.startswith("正在"):
        return STEP_RUNNING
    if glyph in _STEP_GLYPHS and glyph not in {"…", "·"}:
        return STEP_OK
    if text.startswith("✓"):
        return STEP_OK
    return STEP_NOTE


def step_display_text(line: str) -> str:
    """屏幕上那一行的正文（去掉会与节点重复的前缀 glyph）。"""
    glyph, body = split_step_glyph(line)
    text = body if glyph else str(line or "").strip()
    return text.lstrip("✓ ").strip() if text else text


class _StepNode(QWidget):
    """时间线的一个节点：标记 + **属于自己那一行**的上下两截竖线。

    竖线画在节点里（而不是由 StepBar 统一画）是有原因的：行高由布局稍后算出，
    在 StepBar 层画线会拿到"还没排好"的坐标；节点自己画则跟着行一起重绘，
    首行不画上半、末行不画下半，行紧贴就是一条连续的线。
    """

    WIDTH = 12
    #: 节点圆心距行顶的距离（与步骤文字的 padding + 行高对齐）
    CENTER_Y = 10.0

    def __init__(self, kind: str, parent=None, *, first: bool = False,
                 last: bool = False) -> None:
        super().__init__(parent)
        self.setObjectName("assistant-step-mark")
        self.setFixedWidth(self.WIDTH)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self._first = bool(first)
        self._last = bool(last)
        self._kind = str(kind)
        self._colors = {
            STEP_OK: QColor(theme.PRIMARY),
            STEP_RUNNING: QColor(theme.PRIMARY_DEEP),
            STEP_NOTE: QColor(theme.INK_MUTED),
            STEP_FAILED: QColor(theme.FAIL),
            STEP_STOPPED: QColor(theme.INK_MUTED),
        }

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt API
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        color = self._colors.get(self._kind, QColor(theme.INK_MUTED))
        center_x = self.WIDTH / 2.0
        center_y = self.CENTER_Y
        painter.setPen(QPen(QColor(theme.TIMELINE), 1.0))
        if not self._first:
            painter.drawLine(QPointF(center_x, 0.0), QPointF(center_x, center_y - 4.0))
        if not self._last:
            painter.drawLine(QPointF(center_x, center_y + 4.0),
                             QPointF(center_x, float(self.height())))
        painter.setPen(QPen(color, 1.4))
        painter.setBrush(color)
        if self._kind == STEP_OK:
            painter.drawLine(QPointF(center_x - 3.2, center_y),
                             QPointF(center_x - 0.8, center_y + 2.6))
            painter.drawLine(QPointF(center_x - 0.8, center_y + 2.6),
                             QPointF(center_x + 3.4, center_y - 2.8))
        elif self._kind == STEP_FAILED:
            painter.drawLine(QPointF(center_x - 2.6, center_y - 2.6),
                             QPointF(center_x + 2.6, center_y + 2.6))
            painter.drawLine(QPointF(center_x + 2.6, center_y - 2.6),
                             QPointF(center_x - 2.6, center_y + 2.6))
        elif self._kind == STEP_STOPPED:
            painter.drawLine(QPointF(center_x - 3.0, center_y), QPointF(center_x + 3.0, center_y))
        elif self._kind == STEP_RUNNING:
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(QPen(color, 1.6))
            painter.drawEllipse(QPointF(center_x, center_y), 3.0, 3.0)
        else:
            painter.drawEllipse(QPointF(center_x, center_y), 2.2, 2.2)
        painter.end()


class StepBar(QWidget):
    """步骤**时间线**：一条竖线 + 逐行节点，整轮结束后可以折叠成一行摘要。

    - 竖线由每个节点画自己那一行（行紧贴，线不断）；
    - 数据与显示分离：`lines()` 保留播报原文（含 glyph，落盘与"复制详情"都读它）；
    - 折叠只在**整轮结束**后发生（`collapse()` 由气泡在终态调用），流式过程中始终展开。
    """

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setObjectName("assistant-steps")
        self._lines: list[str] = []
        self._rows: list[QWidget] = []
        self._collapsed = False
        self._finalized = False
        self._rows_host = QWidget(self)
        self._rows_host.setObjectName("assistant-steps-rows")
        self._layout = QVBoxLayout(self)
        self._layout.setContentsMargins(0, 0, 0, 0)
        self._layout.setSpacing(2)
        self._rows_layout = QVBoxLayout(self._rows_host)
        self._rows_layout.setContentsMargins(0, 0, 0, 0)
        # 行与行紧贴：竖线的连续性靠"每行一块"，留出行距就等于在线上开缺口
        self._rows_layout.setSpacing(0)
        self._layout.addWidget(self._rows_host)
        self.toggle = QPushButton("", self)
        self.toggle.setObjectName("assistant-steps-toggle")
        self.toggle.setCursor(Qt.CursorShape.PointingHandCursor)
        self.toggle.setAutoDefault(False)
        self.toggle.setFlat(True)
        self.toggle.setAccessibleName("展开或收起工具步骤")
        self.toggle.clicked.connect(self._on_toggle)
        self.toggle.hide()
        self._layout.addWidget(self.toggle)
        self.hide()

    # ---- 数据 ------------------------------------------------------------
    def lines(self) -> list[str]:
        """全部行的**原文**（落盘、断言、"复制详情"都用它，不含自绘装饰）。"""
        return list(self._lines)

    def text(self) -> str:
        return "\n".join(self._lines)

    def add_line(self, line: str) -> None:
        text = str(line or "").strip()
        if not text:
            return
        self._lines.append(text)
        del self._lines[:-MAX_STEP_LINES]
        if self._collapsed:
            self.expand()
        self._rebuild()
        self.show()

    # ---- 折叠 ------------------------------------------------------------
    def collapsed(self) -> bool:
        return self._collapsed

    def _kind_of(self, line: str) -> str:
        """一行现在算什么（终态折叠后，"正在…"不再显示成进行中）。"""
        kind = step_kind(line)
        if self._finalized and kind == STEP_RUNNING:
            return STEP_NOTE
        return kind

    def summary_text(self) -> str:
        total = len(self._lines)
        kinds = {self._kind_of(line) for line in self._lines}
        if STEP_FAILED in kinds:
            state = "有失败"
        elif STEP_RUNNING in kinds:
            state = "进行中"
        elif total:
            state = "全部完成"
        else:
            state = ""
        head = f"{total} 步"
        return f"{head} · {state} ›" if state else f"{head} ›"

    def collapse(self, *, final: bool = True) -> None:
        """整轮结束：收成一行摘要（节点与正文仍然在，点一下就展开）。"""
        if not self._lines or self._collapsed:
            return
        self._finalized = bool(final)
        if self._finalized:
            self._rebuild()
        self._collapsed = True
        for row in self._rows:
            row.hide()
        self._rows_host.hide()
        self.toggle.setText(self.summary_text())
        self.toggle.setAccessibleDescription(self.summary_text())
        self.toggle.show()
        self.show()

    def expand(self) -> None:
        if not self._collapsed:
            return
        self._collapsed = False
        self._rows_host.show()
        for row in self._rows:
            row.show()
        self.toggle.hide()

    def _on_toggle(self, *_args) -> None:
        if self._collapsed:
            self.expand()
        else:
            self.collapse()

    # ---- 呈现 ------------------------------------------------------------
    def _rebuild(self) -> None:
        for row in self._rows:
            row.setParent(None)
            row.deleteLater()
        self._rows = []
        total = len(self._lines)
        for index, line in enumerate(self._lines):
            kind = self._kind_of(line)
            row = QWidget(self._rows_host)
            row.setObjectName("assistant-step-row")
            row.setProperty("kind", kind)
            row_layout = QHBoxLayout(row)
            row_layout.setContentsMargins(0, 0, 0, 0)
            row_layout.setSpacing(7)
            row_layout.addWidget(
                _StepNode(kind, row, first=index == 0, last=index == total - 1), 0)
            text = QLabel(step_display_text(line), row)
            text.setObjectName("assistant-step-text")
            text.setProperty("kind", kind)
            text.setWordWrap(True)
            text.setTextFormat(Qt.TextFormat.PlainText)
            text.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            row_layout.addWidget(text, 1)
            self._rows_layout.addWidget(row)
            self._rows.append(row)
        self.update()


class AssistantBubble(QWidget):
    """助手面板里的一格消息：用户是蓝底右对齐，助手是白卡+桌宠头像左对齐。

    用户：`PRIMARY_DEEP` 块面 + 白字、无重边、上限 500。
    助手：白卡（边 `CARD_BORDER`、radius 14）+ 28px 桌宠头像；卡内依次是：
    结论/细节（仅失败/停下）→ 复制详情 → 思考折叠 → 步骤时间线 → 正文 → 执行卡。
    """

    def __init__(self, role: str, text: str = "", parent=None, *, pet_window=None,
                 config=None) -> None:
        super().__init__(parent)
        self.role = str(role)
        self._state = STATE_DONE
        self._raw = ""
        self._conclusion = ""
        self._detail = ""
        self.setObjectName("assistant-row")
        self.setProperty("role", self.role)

        self._row = QHBoxLayout(self)
        self._row.setContentsMargins(0, 0, 0, 0)
        self._row.setSpacing(10)

        self.surface = QFrame(self)
        self.surface.setObjectName("assistant-bubble")
        self.surface.setProperty("role", self.role)
        self.surface.setProperty("state", self._state)
        self._max_width = (
            USER_MAX_WIDTH if self.role == ROLE_USER else ASSISTANT_MAX_WIDTH)
        self._available_width = 0
        self._natural = 0
        self.surface.setMaximumWidth(self._max_width)

        self.avatar = None
        if self.role == ROLE_USER:
            self._row.addStretch(1)
            self._row.addWidget(self.surface, 0, Qt.AlignmentFlag.AlignTop)
        else:
            self.avatar = PetAvatar(
                AVATAR_MESSAGE, self, pet_window=pet_window, config=config)
            self._row.addWidget(self.avatar, 0, Qt.AlignmentFlag.AlignTop)
            self._row.addWidget(self.surface, 0, Qt.AlignmentFlag.AlignTop)
            self._row.addStretch(1)

        self._layout = QVBoxLayout(self.surface)
        if self.role == ROLE_USER:
            self._layout.setContentsMargins(14, 10, 14, 10)
        else:
            self._layout.setContentsMargins(14, 11, 14, 11)
        self._layout.setSpacing(7)

        self.role_label = None
        self.state_tag = None
        self.thinking = None
        self.steps = None
        self.conclusion_label = None
        self.detail_label = None
        self.copy_button = None
        if self.role == ROLE_ASSISTANT:
            head = QHBoxLayout()
            head.setContentsMargins(0, 0, 0, 0)
            head.setSpacing(8)
            self.role_label = QLabel(ROLE_LABEL, self.surface)
            self.role_label.setObjectName("assistant-role")
            self.state_tag = QLabel("", self.surface)
            self.state_tag.setObjectName("assistant-bubble-state")
            self.state_tag.setProperty("state", self._state)
            self.state_tag.hide()
            head.addWidget(self.role_label, 0)
            head.addWidget(self.state_tag, 0)
            head.addStretch(1)
            self._layout.addLayout(head)

            # 失败/停下：先给一句人话结论，再给降级的技术细节与复制入口。
            self.conclusion_label = QLabel("", self.surface)
            self.conclusion_label.setObjectName("assistant-conclusion")
            self.conclusion_label.setWordWrap(True)
            self.conclusion_label.setTextFormat(Qt.TextFormat.PlainText)
            self.conclusion_label.setTextInteractionFlags(
                Qt.TextInteractionFlag.TextSelectableByMouse)
            self.conclusion_label.hide()
            self._layout.addWidget(self.conclusion_label)

            self.detail_label = QLabel("", self.surface)
            self.detail_label.setObjectName("assistant-detail")
            self.detail_label.setProperty("tier", "detail")
            self.detail_label.setWordWrap(True)
            self.detail_label.setTextFormat(Qt.TextFormat.PlainText)
            self.detail_label.setTextInteractionFlags(
                Qt.TextInteractionFlag.TextSelectableByMouse)
            self.detail_label.hide()
            self._layout.addWidget(self.detail_label)

            copy_row = QHBoxLayout()
            copy_row.setContentsMargins(0, 0, 0, 0)
            self.copy_button = QPushButton("复制详情", self.surface)
            self.copy_button.setObjectName("assistant-copy-detail")
            self.copy_button.setProperty("variant", "ghost")
            self.copy_button.setCursor(Qt.CursorShape.PointingHandCursor)
            self.copy_button.setAutoDefault(False)
            self.copy_button.setAccessibleName("复制这一轮的失败详情")
            self.copy_button.clicked.connect(self.copy_details)
            self.copy_button.hide()
            copy_row.addWidget(self.copy_button, 0)
            copy_row.addStretch(1)
            self._layout.addLayout(copy_row)

            # 助手这格不用表情前缀：标题保持中性的「思考中… / 思考过程」。
            self.thinking = ThinkingPanel(self.surface, self._layout, self, icons=False)
            # 共享 ThinkingPanel 自带一条**内联**样式表（聊天窗的灰调），内联样式优先级
            # 高于祖先 QSS，从 `assistant_styles.qss` 改不动它，所以在落点上覆盖一次。
            self.thinking.toggle.setStyleSheet(
                "QToolButton#thinking-toggle { border: none; background: transparent;"
                " padding: 1px 0; font-size: %dpx; text-align: left; color: %s; }"
                "QToolButton#thinking-toggle:hover { color: %s; }"
                % (theme.AUX_PX, theme.INK_MUTED, theme.PRIMARY))
            self.thinking.body.setStyleSheet(
                "QLabel#thinking-body { font-size: %dpx; padding: 1px 0 1px 10px;"
                " margin: 1px 0 4px 0; color: %s; border-left: 2px solid %s; }"
                % (theme.AUX_PX, theme.INK_MUTED, theme.LINE))

            # 步骤时间线排在正文**前面**：先看它做了什么，再看结论。
            self.steps = StepBar(self.surface)
            self._layout.addWidget(self.steps)

        self.body = QLabel(self.surface)
        self.body.setObjectName("assistant-bubble-body")
        self.body.setWordWrap(True)
        self.body.setTextFormat(Qt.TextFormat.RichText)
        self.body.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
            | Qt.TextInteractionFlag.TextSelectableByKeyboard)
        self._layout.addWidget(self.body)

        self.exec_host = QFrame(self.surface)
        self.exec_host.setObjectName("assistant-exec-host")
        self._exec_layout = QVBoxLayout(self.exec_host)
        self._exec_layout.setContentsMargins(0, 0, 0, 0)
        self._exec_layout.setSpacing(6)
        self.exec_host.hide()
        self._layout.addWidget(self.exec_host)

        self.set_content(text)

    # ---- 正文 ------------------------------------------------------------
    def text(self) -> str:
        return self._raw

    def set_content(self, text: str) -> None:
        self._raw = str(text or "")
        self.body.setText(self._render(self._raw))
        self._refresh_width_floor()

    def append_text(self, text: str) -> None:
        self._raw += str(text or "")
        self.body.setText(self._render(self._raw))
        self._refresh_width_floor()

    # ---- 结论 / 详情 -----------------------------------------------------
    def conclusion(self) -> str:
        return self._conclusion

    def detail_text(self) -> str:
        return self._detail

    def details_text(self) -> str:
        """「复制详情」复制的那份文本：结论 + 技术细节（原文）。"""
        parts = [part for part in (self._conclusion, self._detail) if part.strip()]
        return "\n\n".join(parts)

    def set_conclusion(self, conclusion: str, detail: str = "") -> None:
        if self.conclusion_label is None:
            return
        self._conclusion = str(conclusion or "").strip()
        self._detail = str(detail or "").strip()
        self.conclusion_label.setText(self._conclusion)
        self.conclusion_label.setVisible(bool(self._conclusion))
        self.detail_label.setText(self._detail)
        self.detail_label.setVisible(bool(self._detail))
        self.copy_button.setVisible(bool(self._conclusion or self._detail))
        self._refresh_width_floor()

    def copy_details(self) -> str:
        """把这一轮的结论 + 详情复制到剪贴板（只复制，不重试网络）。"""
        text = self.details_text()
        if text:
            clipboard = QGuiApplication.clipboard()
            if clipboard is not None:
                clipboard.setText(text)
        return text

    # ---- 宽度 ------------------------------------------------------------
    def natural_width(self) -> int:
        """按当前字体量一遍「不换行时最宽那一行」的像素宽度（含内边距）。"""
        metrics = QFontMetrics(self.body.font())
        lines = [line for line in self._raw.splitlines() if line.strip()]
        if self.conclusion_label is not None:
            lines += [line for line in self._conclusion.splitlines() if line.strip()]
        if self.detail_label is not None:
            lines += [line for line in self._detail.splitlines() if line.strip()]
        step_extra = 0
        if self.steps is not None and self.steps.lines():
            # 步骤行前面还有节点列 + 间距，量宽度时要一起算进去
            lines += [step_display_text(line) for line in self.steps.lines()
                      if line.strip()]
            step_extra = _StepNode.WIDTH + 7 + 6
        lines = lines or [""]
        widest = max(metrics.horizontalAdvance(line) for line in lines)
        return max(BUBBLE_MIN_WIDTH, int(widest) + BUBBLE_PADDING_X + step_extra)

    def _refresh_width_floor(self) -> None:
        available = getattr(self, "_available_width", 0)
        self.apply_available_width(available or self.natural_width())

    def apply_available_width(self, available: int) -> None:
        """按消息区的可用宽度夹一遍：上限取 `min(角色上限, 可用宽度)`。

        **内容宽度在这里重算**：`QLabel` 的字体来自 QSS，构造那一刻还没 polish，
        `QFontMetrics` 拿到的是应用默认字号——用那份量出来的宽度偏小，一句短消息会
        被折成两行。
        """
        self._available_width = max(int(available), 0)
        self._natural = self.natural_width()
        cap = self._max_width
        if self._available_width:
            reserve = (AVATAR_MESSAGE + 10) if self.avatar is not None else 0
            cap = min(cap, max(BUBBLE_MIN_WIDTH, self._available_width - reserve))
        self.surface.setMaximumWidth(cap)
        floor = max(BUBBLE_MIN_WIDTH, min(self._natural, cap))
        self.surface.setMinimumWidth(floor)

    def _render(self, text: str) -> str:
        if not text:
            return ""
        if self.role == ROLE_USER:
            # 用户输入按纯文本显示：不让用户贴的 HTML/Markdown 被解释成结构
            plain = escape(text).replace("\n", "<br>")
            return f"<div>{plain}</div>"
        return _workbench_html(text)

    # ---- 状态行 ----------------------------------------------------------
    def add_step(self, line: str) -> None:
        if self.steps is None:
            return
        self.steps.add_line(line)
        self._refresh_width_floor()

    def steps_text(self) -> str:
        return self.steps.text() if self.steps is not None else ""

    # ---- 执行卡片 --------------------------------------------------------
    def add_exec_card(self, widget) -> None:
        """`ExecCardPresenter` 的回调落点（它有归属过滤与 100ms 节流）。"""
        self._exec_layout.addWidget(widget)
        self.exec_host.show()

    # ---- 终态 ------------------------------------------------------------
    def set_state(self, state: str) -> None:
        self._state = str(state)
        for target in (self, self.surface):
            target.setProperty("state", self._state)
            style = target.style()
            if style is not None:
                style.unpolish(target)
                style.polish(target)
        if self.state_tag is not None:
            tag = STATE_TAGS.get(self._state, "")
            self.state_tag.setText(tag)
            self.state_tag.setProperty("state", self._state)
            self.state_tag.setVisible(bool(tag))
            style = self.state_tag.style()
            if style is not None:
                style.unpolish(self.state_tag)
                style.polish(self.state_tag)

    def state(self) -> str:
        return self._state

    def alignment(self) -> str:
        """这一行的对齐侧（``"left"`` / ``"right"``）：给行为测试与视觉自审读。"""
        return "right" if self.role == ROLE_USER else "left"

    def width_cap(self) -> int:
        """这一格的角色宽度上限（用户 500 / 助手 600）；实际宽度还会被可用宽度夹低。"""
        return self._max_width

    def finish(self, text: str = "") -> None:
        if text:
            self.set_content(text)
        if self.thinking is not None:
            self.thinking.finish()
        if self.steps is not None:
            self.steps.collapse()
        self.set_state(STATE_DONE)

    def fail(self, reason: str) -> None:
        """失败/被拒：结论在前、原因原文在后（不美化、不省略、不截断）。"""
        if self.thinking is not None:
            self.thinking.finish()
        self.set_state(STATE_FAILED)
        line = str(reason or "未提供原因").strip()
        # 先记下"失败之前"的步骤：这一行本身不该算进"调没调用过工具"的判断里
        prior = self.steps.lines() if self.steps is not None else []
        self.add_step(f"失败：{line}")
        self.set_conclusion(failure_conclusion(line, prior), line)
        if self.steps is not None:
            self.steps.collapse()
        self._refresh_width_floor()

    def stopped(self) -> None:
        if self.thinking is not None:
            self.thinking.finish()
        self.set_state(STATE_STOPPED)
        self.add_step("已按用户要求停下（未完成）")
        self.set_conclusion("已按你的要求停下，这一轮没有做完。", "")
        if self.steps is not None:
            self.steps.collapse()
        self._refresh_width_floor()


#: 播报 glyph 的读写分类：只读的一类才敢说"没改过文件"。`⏰`（定时任务）有列表也有
#: 新建，归到"看不出"，不确定就不说。
_READ_ONLY_GLYPHS = frozenset({"📁", "🔍", "📄", "👀"})
_WRITE_GLYPHS = frozenset({"✍", "✍️", "✂", "✂️", "📦", "🖥", "🖥️", "🧠", "↩", "↩️"})


def _file_fact(step_lines) -> str:
    """失败时关于"文件动没动"的那半句——**只看这一步之前真的发生过什么**。"""
    glyphs = []
    for line in step_lines or ():
        glyph, _body = split_step_glyph(line)
        if glyph:
            glyphs.append(glyph)
    if not glyphs:
        return "还没有调用任何工具，文件没有被改动。"
    if any(glyph in _WRITE_GLYPHS for glyph in glyphs):
        return ""
    if all(glyph in _READ_ONLY_GLYPHS for glyph in glyphs):
        return "只做了查看和读取，文件没有被改动。"
    return ""


def failure_conclusion(reason: str, step_lines=()) -> str:
    """把技术原因翻成一句人话结论（细节原文另起一行留着，不丢）。

    只做**有把握**的归类：命中已知的服务端/凭据/网络关键词才说清是哪一类，
    其它一律"这一轮没做成"。工作是否被动过也是**从步骤行看出来的**——这一轮没有
    任何工具步骤时才说"没有动过任何文件"，不凭空断言。
    """
    text = str(reason or "")
    lowered = text.lower()
    if "429" in text or "额度" in text or "rate limit" in lowered or "quota" in lowered:
        head = "模型服务说额度不够，这一轮没做成。"
    elif "401" in text or "403" in text or "unauthorized" in lowered or "invalid_api_key" in lowered:
        head = "模型服务拒了这次请求（凭据或权限问题），这一轮没做成。"
    elif "timeout" in lowered or "timed out" in lowered or "超时" in text:
        head = "连不上模型服务（超时），这一轮没做成。"
    elif "connect" in lowered or "网络" in text or "dns" in lowered:
        head = "网络不通，这一轮没做成。"
    elif "被拦下" in text or "denied" in lowered:
        head = "这一步被拦下了，这一轮没做完。"
    else:
        head = "这一轮没做成。"
    fact = _file_fact(step_lines)
    return f"{head}{fact}" if fact else head


#: `markdown_to_html` 给「场景动作段」加的内联样式（斜体 + 半透明灰）。助手是干活
#: 的面板，没有扮演场景：把这段样式去掉，避免 `(安装包/)` 这类括号内容显示成异色斜体。
_ACTION_STYLE = "font-style:italic; color:rgba(128,128,128,0.88);"


def _workbench_html(text: str) -> str:
    html = markdown_to_html(text, link_color=theme.PRIMARY)
    return html.replace(_ACTION_STYLE, "")


class IntentCard(QPushButton):
    """空态的**意图卡**：图标色块 + 标题 + 一句说明 + 右箭头。

    白底、浅蓝边、圆角 14；hover 时描边转主蓝、底色微蓝（不堆阴影）。点下去仍然
    **只填输入框、不替用户发送**。窄窗口由外层改成竖排。
    """

    def __init__(self, title: str, detail: str, icon: str, parent=None) -> None:
        super().__init__(parent)
        self.setObjectName("assistant-intent-card")
        # 悬停态自己记一个属性（QSS 的 `:hover` 在本仓库这套自绘/透明表面上不可靠，
        # 而这张卡的描边转蓝是"可以点"的主要暗示，不能靠运气）。
        self._hovered = False
        self.setProperty("hovered", False)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAutoDefault(False)
        self.setDefault(False)
        self.setFlat(True)
        self.setAccessibleName(str(title))
        self.setAccessibleDescription(str(detail))
        self._title = str(title)
        self._detail = str(detail)

        layout = QHBoxLayout(self)
        layout.setContentsMargins(14, 14, 12, 14)
        layout.setSpacing(11)
        self.icon_block = QLabel(self)
        self.icon_block.setObjectName("assistant-intent-icon")
        self.icon_block.setFixedSize(34, 34)
        self.icon_block.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.icon_block.setPixmap(
            tinted_icon(self.icon_block, icon, theme.PRIMARY, 18).pixmap(QSize(18, 18)))
        copy = QVBoxLayout()
        copy.setContentsMargins(0, 0, 0, 0)
        copy.setSpacing(4)
        self.title_label = QLabel(self._title, self)
        self.title_label.setObjectName("assistant-intent-title")
        self.detail_label = QLabel(self._detail, self)
        self.detail_label.setObjectName("assistant-intent-detail")
        self.detail_label.setWordWrap(True)
        copy.addWidget(self.title_label)
        copy.addWidget(self.detail_label)
        copy.addStretch(1)
        self.chevron = Chevron(16, self, color=theme.PRIMARY)
        layout.addWidget(self.icon_block, 0, Qt.AlignmentFlag.AlignTop)
        layout.addLayout(copy, 1)
        layout.addWidget(self.chevron, 0, Qt.AlignmentFlag.AlignTop)
        # 子控件不接鼠标：按在文字上也落在这一张卡上
        for child in (self.icon_block, self.title_label, self.detail_label, self.chevron):
            child.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)

    def title(self) -> str:
        return self._title

    def detail(self) -> str:
        return self._detail

    # ---- 悬停态（自持属性，样式按属性走） ---------------------------------
    def enterEvent(self, event) -> None:  # noqa: N802 - Qt API
        super().enterEvent(event)
        self._set_hovered(True)

    def leaveEvent(self, event) -> None:  # noqa: N802 - Qt API
        super().leaveEvent(event)
        self._set_hovered(False)

    def _set_hovered(self, hovered: bool) -> None:
        hovered = bool(hovered)
        if hovered == self._hovered:
            return
        self._hovered = hovered
        self.setProperty("hovered", hovered)
        style = self.style()
        if style is not None:
            style.unpolish(self)
            style.polish(self)
        self.update()

    def is_hovered(self) -> bool:
        return self._hovered

    # `QPushButton` 自己的 sizeHint 是按文字与图标算的，**不看子布局**——里面装了一个
    # 两行的排版时它会报出很小的尺寸，卡片被压扁、子控件高度变 0。
    def sizeHint(self) -> QSize:  # noqa: N802 - Qt API
        layout = self.layout()
        if layout is None:
            return super().sizeHint()
        return layout.totalSizeHint().expandedTo(QSize(190, 84))

    def minimumSizeHint(self) -> QSize:  # noqa: N802 - Qt API
        layout = self.layout()
        if layout is None:
            return super().minimumSizeHint()
        return QSize(168, 72)


#: 意图卡横排所需的最小宽度。940（主区 720）与 860（主区 660）都够横排；更窄
#: （窗口被别的入口塞到最小宽度以下、或将来支持更小窗口）时才改竖排，避免三张卡把
#: 文字挤成两行。抽屉是覆盖层、不改主区宽度，所以触发点只能是窗口宽度本身。
_CARDS_ROW_MIN_WIDTH = 620


class AssistantEmptyState(QWidget):
    """空态（桌宠友好首页）：88px 桌宠大图 + 标题 + 说明 + 三张横向意图卡。

    点任意一张卡**只填输入框，不自动发送**（`suggestion_picked` 交给面板处理）。
    窄窗口（可用宽度 < 620）时卡片改竖排，避免三张卡把主区挤成一条窄柱。
    """

    suggestion_picked = Signal(str)

    def __init__(self, parent=None, *, intents=EMPTY_INTENTS, pet_window=None,
                 config=None) -> None:
        super().__init__(parent)
        self.setObjectName("assistant-empty")
        outer = QVBoxLayout(self)
        outer.setContentsMargins(40, 24, 40, 24)
        outer.setSpacing(0)
        outer.addStretch(1)

        column = QVBoxLayout()
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(0)

        self.avatar = PetAvatar(
            theme.AVATAR_HERO, self, pet_window=pet_window, config=config, halo=True)
        column.addWidget(self.avatar, 0, Qt.AlignmentFlag.AlignLeft)
        column.addSpacing(18)

        self.title = QLabel(EMPTY_TITLE, self)
        self.title.setObjectName("assistant-empty-title")
        self.title.setFont(theme.sans_font(theme.H1_PX, QFont.Weight.DemiBold))
        column.addWidget(self.title)
        column.addSpacing(8)

        self.hint = QLabel(EMPTY_HINT, self)
        self.hint.setObjectName("assistant-empty-hint")
        self.hint.setWordWrap(True)
        column.addWidget(self.hint)
        column.addSpacing(22)

        self.cards: list[IntentCard] = []
        self._cards_layout = QBoxLayout(QBoxLayout.Direction.LeftToRight)
        self._cards_layout.setContentsMargins(0, 0, 0, 0)
        self._cards_layout.setSpacing(12)
        for title, detail, icon in intents:
            card = IntentCard(title, detail, icon, self)
            card.clicked.connect(
                lambda _checked=False, value=title: self.suggestion_picked.emit(value))
            self._cards_layout.addWidget(card, 1)
            self.cards.append(card)
        self._cards_stacked = False
        column.addLayout(self._cards_layout)

        column.addStretch(1)
        holder = QWidget(self)
        holder.setObjectName("assistant-empty-column")
        holder.setLayout(column)
        holder.setMaximumWidth(760)
        outer.addWidget(holder, 0, Qt.AlignmentFlag.AlignLeft)
        outer.addStretch(2)
        self._holder = holder

    # ---- 自适应：窄了改竖排 ----------------------------------------------
    def minimumSizeHint(self) -> QSize:  # noqa: N802 - Qt API
        """空态的最小宽度只有一张意图卡的下界（`QStackedWidget` 取所有页的最大值）。"""
        return QSize(240, 220)

    def _relayout_cards(self, stacked: bool) -> None:
        stacked = bool(stacked)
        if stacked == self._cards_stacked:
            return
        self._cards_stacked = stacked
        self._cards_layout.setDirection(
            QBoxLayout.Direction.TopToBottom if stacked
            else QBoxLayout.Direction.LeftToRight)
        for index in range(self._cards_layout.count()):
            self._cards_layout.setStretch(index, 1 if not stacked else 0)
        self.updateGeometry()

    def resizeEvent(self, event) -> None:  # noqa: N802 - Qt API
        super().resizeEvent(event)
        self._relayout_cards(self.width() < _CARDS_ROW_MIN_WIDTH)

    def cards_stacked(self) -> bool:
        """意图卡现在是竖排吗（视觉自审与测试读它）。"""
        return self._cards_stacked

    def suggestion_texts(self) -> list[str]:
        return [card.title() for card in self.cards]
