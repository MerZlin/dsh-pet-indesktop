# -*- coding: utf-8 -*-
"""助手的消息格、步骤时间线与空态（4.5.0 视觉第二版：Deep-Sea Workbench）。

为什么自建而不是复制 `pet/chat/widgets.py` 的 `MessageBubble`：那个气泡绑着会话
多选、头像主题色、背景图、历史分页与字符级宽度刷新，助手要的是"任务型"的一格
（结论 + 步骤 + 思考折叠 + 执行卡片）。**能复用的叶子照样复用**：

- Markdown 渲染：`pet/chat/markdown_view.markdown_to_html`（三面统一那一个）；
- 思考折叠：`pet/chat/activity_view.ThinkingPanel`（自带 `safe_reasoning` 凭据闸与
  中性标题「思考中… / 思考过程」）——助手这边把标题里的表情前缀关掉
  （`icons=False`）；
- 执行卡片：`pet/chat/exec_card.ExecTaskCard`（由 `activity_view.ExecCardPresenter`
  挂进来，本类只提供 `add_exec_card` 这个落点）；
- 确认卡：**不在这里**——授权面只有 `pet/chat/exec_confirm` 一个。

三条显示纪律不变：

1. **失败照实显示**：错误码/原因原样上屏，不用可爱词遮盖；
2. **状态行可见**：工具进度不折叠（折叠的是思考）；
3. **不预演**：没发生的结果不显示成已完成。

排版纪律（视觉第二版，不是"卡片换色"）：消息是**左右两列的编辑式排版**——用户
右对齐、强调色块面、白字、无重边、上限 500；助手左对齐、**没有整块白卡**，改成
「小字印 + 左侧 2px 发丝线 + 正文」，上限 620。步骤是竖线 + 圆点/勾的时间线，
不铺灰底。
"""

from __future__ import annotations

from html import escape

from PySide6.QtCore import QPointF, QSize, Qt, Signal
from PySide6.QtGui import QColor, QFont, QFontMetrics, QPainter, QPen
from PySide6.QtWidgets import (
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
from .chrome import Chevron

#: 状态行最多留几条（越早的工具进度越没用，留最近的）。
MAX_STEP_LINES = 8

#: 消息**角色**常量（聊天协议的 role，与存储命名空间 `ASSISTANT_NAMESPACE` 是两回事）。
#: 助手包内需要这两个字面量的地方只在这里定义，其它模块引用常量
#: （AST 守卫见 `tests/test_assistant_guards.py`）。
ROLE_USER = "user"
ROLE_ASSISTANT = "assistant"

#: 消息格的状态（决定发丝线颜色与状态小字，**不**决定正文文案）。
STATE_STREAMING = "streaming"
STATE_DONE = "done"
STATE_FAILED = "failed"
STATE_STOPPED = "stopped"

#: 宽度上限（与 QSS/主题令牌同值；消息区可用宽度还会再夹一层）。
USER_MAX_WIDTH = theme.USER_MAX_WIDTH
ASSISTANT_MAX_WIDTH = theme.ASSISTANT_MAX_WIDTH
#: 气泡的最小宽度与内边距（算首选宽度用）。
BUBBLE_MIN_WIDTH = 132
BUBBLE_PADDING_X = 32

#: 助手这格左上角的小字印（同一个字体印记，缩小版）。
STAMP_SIZE = 20
STAMP_GLYPH = "鱼"
ROLE_LABEL = "肥鱼助手"

#: 状态的**文字**说明（不单靠颜色区分终态）。
STATE_TAGS = {
    STATE_STREAMING: "进行中",
    STATE_FAILED: "未完成",
    STATE_STOPPED: "已停下",
}

#: 空态：kicker → 大字导语 → 一行说明 → 三条编号意图（点击只**填入**输入框）。
EMPTY_KICKER = "桌面工作台 · 01"
EMPTY_TITLE = "把琐事交给我。"
EMPTY_HINT = "说一句就行——整理文件、读资料、跑命令、定提醒，做完都留在这一格里。"
EMPTY_INTENTS = (
    ("整理下载文件夹", "按类型归档，把这三个月的截图收进一处"),
    ("读一份资料", "丢一段链接或一句话，提炼要点与结论"),
    ("定个提醒", "到点提醒你，结果留在这条会话里"),
)


class _StepMark(QWidget):
    """步骤时间线的标记列：一条竖线 + 一个语义标记（圆点/勾/叉/短横）。

    竖线属于**这一行**而不是背景：每行自己画上下两截，首行不画上截、末行不画下截，
    行高变了也不会出现断线或溢出（一整块背景画不出这种"最后一行收口"）。
    """

    WIDTH = 12

    def __init__(self, kind: str, *, first: bool, last: bool, parent=None) -> None:
        super().__init__(parent)
        self.setObjectName("assistant-step-mark")
        self.setFixedWidth(self.WIDTH)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self._kind = str(kind)
        self._first = bool(first)
        self._last = bool(last)
        self._colors = {
            "ok": QColor(theme.INK_MUTED),
            "note": QColor(theme.INK_FAINT),
            "failed": QColor(theme.FAIL),
            "stopped": QColor(theme.STOP),
        }

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt API
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        color = self._colors.get(self._kind, QColor(theme.INK_FAINT))
        center_x = self.WIDTH / 2.0
        center_y = 8.0
        line = QColor(theme.INK_FAINT)
        line.setAlpha(90)
        line = QPen(line, 1.0)
        painter.setPen(line)
        if not self._first:
            painter.drawLine(QPointF(center_x, 0.0), QPointF(center_x, center_y - 4.0))
        if not self._last:
            painter.drawLine(QPointF(center_x, center_y + 4.0),
                             QPointF(center_x, float(self.height())))
        painter.setPen(QPen(color, 1.2))
        painter.setBrush(color)
        if self._kind == "ok":
            painter.drawLine(QPointF(center_x - 3.2, center_y), QPointF(center_x - 0.8, center_y + 2.6))
            painter.drawLine(QPointF(center_x - 0.8, center_y + 2.6), QPointF(center_x + 3.4, center_y - 2.8))
        elif self._kind == "failed":
            painter.drawLine(QPointF(center_x - 2.8, center_y - 2.8), QPointF(center_x + 2.8, center_y + 2.8))
            painter.drawLine(QPointF(center_x + 2.8, center_y - 2.8), QPointF(center_x - 2.8, center_y + 2.8))
        elif self._kind == "stopped":
            painter.drawLine(QPointF(center_x - 3.0, center_y), QPointF(center_x + 3.0, center_y))
        else:
            painter.drawEllipse(QPointF(center_x, center_y), 2.4, 2.4)
        painter.end()


class StepBar(QWidget):
    """轻量步骤时间线：竖线 + 小圆点/勾 + 一行文字，最多 ``MAX_STEP_LINES`` 行。

    刻意不做成"一整块灰文"：每一行是独立的一行控件（标记 + 可换行标签），失败行
    换成叉并上语义色——原因原文一个字都不改（`step_kind` 只决定标记与颜色）。
    """

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setObjectName("assistant-steps")
        self._lines: list[str] = []
        self._rows: list[QWidget] = []
        self._layout = QVBoxLayout(self)
        self._layout.setContentsMargins(0, 0, 0, 0)
        self._layout.setSpacing(5)
        self.hide()

    # ---- 数据 ------------------------------------------------------------
    def lines(self) -> list[str]:
        return list(self._lines)

    def text(self) -> str:
        """全部行的纯文本（落盘与断言都用它，不含竖线与圆点等装饰）。"""
        return "\n".join(self._lines)

    def add_line(self, line: str) -> None:
        text = str(line or "").strip()
        if not text:
            return
        self._lines.append(text)
        del self._lines[:-MAX_STEP_LINES]
        self._rebuild()
        self.show()

    # ---- 呈现 ------------------------------------------------------------
    def _rebuild(self) -> None:
        for row in self._rows:
            row.setParent(None)
            row.deleteLater()
        self._rows = []
        total = len(self._lines)
        for index, line in enumerate(self._lines):
            kind = step_kind(line)
            row = QWidget(self)
            row.setObjectName("assistant-step-row")
            row.setProperty("kind", kind)
            row_layout = QHBoxLayout(row)
            row_layout.setContentsMargins(0, 0, 0, 0)
            row_layout.setSpacing(7)
            row_layout.addWidget(
                _StepMark(kind, first=index == 0, last=index == total - 1, parent=row), 0)
            text = QLabel(line, row)
            text.setObjectName("assistant-step-text")
            text.setProperty("kind", kind)
            text.setWordWrap(True)
            text.setTextFormat(Qt.TextFormat.PlainText)
            text.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            row_layout.addWidget(text, 1)
            self._layout.addWidget(row)
            self._rows.append(row)


#: 步骤行的语义标记：失败/停止的行走语义色，正常进度走中性灰。
STEP_OK = "ok"
STEP_NOTE = "note"
STEP_FAILED = "failed"
STEP_STOPPED = "stopped"


def step_kind(line: str) -> str:
    """一行步骤的语义（只影响标记与颜色，**不改文字**）。"""
    text = str(line or "").strip()
    if text.startswith(("失败", "⚠", "被拒")):
        return STEP_FAILED
    if text.startswith("✓"):
        return STEP_OK
    if "未完成" in text and ("停下" in text or "按用户要求" in text):
        return STEP_STOPPED
    return STEP_NOTE


class AssistantBubble(QWidget):
    """助手面板里的一格消息（用户或助手）——是一**行**编辑式排版，不是一张白卡。

    用户：右对齐、强调色块面 + 白字、无重边、上限 500。
    助手：左对齐、左发丝线 + 小字印（「鱼」+ 肥鱼助手 + 状态小字）+ 正文、上限 620；
    surface 里依次是思考折叠 → 步骤时间线 → 正文 → 执行卡片宿主。

    思考面板刻意不是容器控件（见 `activity_view.ThinkingPanel`），它按构造次序把
    折叠按钮与正文挂进给定布局，所以这里先摆小字印再构造它。
    """

    def __init__(self, role: str, text: str = "", parent=None) -> None:
        super().__init__(parent)
        self.role = str(role)
        self._state = STATE_DONE
        self._raw = ""
        self.setObjectName("assistant-row")
        self.setProperty("role", self.role)

        self._row = QHBoxLayout(self)
        self._row.setContentsMargins(0, 0, 0, 0)
        self._row.setSpacing(8)

        self.surface = QFrame(self)
        self.surface.setObjectName("assistant-bubble")
        self.surface.setProperty("role", self.role)
        self.surface.setProperty("state", self._state)
        self._max_width = (
            USER_MAX_WIDTH if self.role == ROLE_USER else ASSISTANT_MAX_WIDTH)
        self._available_width = 0
        self._natural = 0
        self.surface.setMaximumWidth(self._max_width)
        if self.role == ROLE_USER:
            self._row.addStretch(1)
            self._row.addWidget(self.surface, 0, Qt.AlignmentFlag.AlignTop)
        else:
            self._row.addWidget(self.surface, 0, Qt.AlignmentFlag.AlignTop)
            self._row.addStretch(1)

        self._layout = QVBoxLayout(self.surface)
        if self.role == ROLE_USER:
            self._layout.setContentsMargins(14, 10, 14, 10)
        else:
            self._layout.setContentsMargins(14, 2, 4, 2)
        self._layout.setSpacing(7)

        self.stamp = None
        self.role_label = None
        self.state_tag = None
        self.thinking = None
        self.steps = None
        if self.role == ROLE_ASSISTANT:
            head = QHBoxLayout()
            head.setContentsMargins(0, 0, 0, 0)
            head.setSpacing(8)
            self.stamp = QLabel(STAMP_GLYPH, self.surface)
            self.stamp.setObjectName("assistant-stamp")
            self.stamp.setFixedSize(STAMP_SIZE, STAMP_SIZE)
            self.stamp.setAlignment(Qt.AlignmentFlag.AlignCenter)
            self.stamp.setFont(theme.serif_font(round(STAMP_SIZE * 0.6), QFont.Weight.Medium))
            self.role_label = QLabel(ROLE_LABEL, self.surface)
            self.role_label.setObjectName("assistant-role")
            self.state_tag = QLabel("", self.surface)
            self.state_tag.setObjectName("assistant-bubble-state")
            self.state_tag.setProperty("state", self._state)
            self.state_tag.hide()
            head.addWidget(self.stamp, 0)
            head.addWidget(self.role_label, 0)
            head.addWidget(self.state_tag, 0)
            head.addStretch(1)
            self._layout.addLayout(head)

            # 助手这格不用表情前缀：标题保持中性的「思考中… / 思考过程」。
            self.thinking = ThinkingPanel(self.surface, self._layout, self, icons=False)
            # 共享 ThinkingPanel 自带一条**内联**样式表（聊天窗的灰调）。内联样式优先级
            # 高于祖先 QSS，改不动它，所以在落点上覆盖一次：只影响助手这一格。
            self.thinking.toggle.setStyleSheet(
                "QToolButton#thinking-toggle { border: none; background: transparent;"
                " padding: 1px 0; font-size: 11px; text-align: left; color: %s; }"
                "QToolButton#thinking-toggle:hover { color: %s; }"
                % (theme.INK_FAINT, theme.INK_MUTED))
            self.thinking.body.setStyleSheet(
                "QLabel#thinking-body { font-size: 12px; padding: 1px 0 1px 10px;"
                " margin: 1px 0 4px 0; color: %s; border-left: 2px solid %s; }"
                % (theme.INK_MUTED, theme.HAIRLINE))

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

    # ---- 宽度 ------------------------------------------------------------
    def natural_width(self) -> int:
        """按当前字体量一遍「不换行时最宽那一行」的像素宽度（含内边距）。

        为什么需要它：`QLabel` 开富文本 + 自动换行之后 `sizeHint()` 会退化成一个很
        小的值，布局于是把气泡挤成一条窄柱（真机截图里就是这样）。这里用字体度量算
        一个可信的首选宽度，真正能占多宽由 :meth:`apply_available_width` 按可用宽度
        夹住——既有内容宽度，又不会撑出横向滚动条。
        """
        metrics = QFontMetrics(self.body.font())
        lines = [line for line in self._raw.splitlines() if line.strip()]
        if self.steps is not None:
            lines += [line for line in self.steps.lines() if line.strip()]
        lines = lines or [""]
        widest = max(metrics.horizontalAdvance(line) for line in lines)
        return max(BUBBLE_MIN_WIDTH, int(widest) + BUBBLE_PADDING_X)

    def _refresh_width_floor(self) -> None:
        available = getattr(self, "_available_width", 0)
        self.apply_available_width(available or self.natural_width())

    def apply_available_width(self, available: int) -> None:
        """按消息区的可用宽度夹一遍：上限取 `min(角色上限, 可用宽度)`。

        助手这一版不再有头像列（改成竖排的文字印记），所以不必再扣头像位——扣了
        反而会让右边缘空出一条无主的留白。

        **内容宽度在这里重算**（而不是只在构造/追加正文时算）：`QLabel` 的字体来自
        QSS，构造那一刻还没 polish，`QFontMetrics` 拿到的是应用默认字号——用那份量
        出来的宽度偏小，一句 14 字的用户消息会被折成两行（第二轮真机截图里正是这样）。
        """
        self._available_width = max(int(available), 0)
        self._natural = self.natural_width()
        cap = self._max_width
        if self._available_width:
            cap = min(cap, max(BUBBLE_MIN_WIDTH, self._available_width))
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
        return markdown_to_html(text)

    # ---- 状态行 ----------------------------------------------------------
    def add_step(self, line: str) -> None:
        if self.steps is None:
            return
        self.steps.add_line(line)
        # 新的一行可能比正文更宽（失败原因就是这种）：宽度地板跟着重算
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
        """这一格的角色宽度上限（用户 500 / 助手 620）；实际宽度还会被可用宽度夹低。"""
        return self._max_width

    def finish(self, text: str = "") -> None:
        if text:
            self.set_content(text)
        if self.thinking is not None:
            self.thinking.finish()
        self.set_state(STATE_DONE)

    def fail(self, reason: str) -> None:
        """失败/被拒：**原样**把原因写在步骤行里，不美化、不省略。"""
        if self.thinking is not None:
            self.thinking.finish()
        self.set_state(STATE_FAILED)
        line = str(reason or "未提供原因").strip()
        self.add_step(f"失败：{line}")

    def stopped(self) -> None:
        if self.thinking is not None:
            self.thinking.finish()
        self.set_state(STATE_STOPPED)
        self.add_step("已按用户要求停下（未完成）")


class IntentRow(QPushButton):
    """空态的**编号意图行**：编号 + 标题 + 一句说明 + 右箭头，细线分隔。

    它不是胶囊 chip，也不是一张卡片：整行是一条可以点的清单项，hover 时只亮出
    左侧 2px 强调竖线（QSS），点下去仍然**只填输入框、不替用户发送**。

    用 QPushButton 而不是自绘 QWidget：键盘可达、可聚焦、`click()` 与
    `suggestion_picked` 一条链就够，不必自己转发鼠标事件。
    """

    def __init__(self, index: int, title: str, detail: str, parent=None) -> None:
        super().__init__(parent)
        self.setObjectName("assistant-intent")
        self.setProperty("index", int(index))
        # 悬停态自己记一个属性（QSS 的 `:hover` 在本仓库这套自绘/透明表面上不可靠，
        # 而这枚左竖条是意图行唯一的"可以点"的暗示，不能靠运气）：
        # enter/leave 写属性 + repolish，样式用 `[hovered="true"]` 选择器。
        self._hovered = False
        self.setProperty("hovered", False)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAutoDefault(False)
        self.setDefault(False)
        self.setFlat(True)
        self.setAccessibleName(f"{index:02d} {title}")
        self.setAccessibleDescription(detail)
        self._title = str(title)
        self._detail = str(detail)

        layout = QHBoxLayout(self)
        layout.setContentsMargins(4, 13, 10, 13)
        layout.setSpacing(14)
        self.index_label = QLabel(f"{index:02d}", self)
        self.index_label.setObjectName("assistant-intent-index")
        self.index_label.setFont(theme.serif_font(12, QFont.Weight.Medium))
        self.index_label.setFixedWidth(22)
        self.index_label.setAlignment(
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
        copy = QVBoxLayout()
        copy.setContentsMargins(0, 0, 0, 0)
        copy.setSpacing(3)
        self.title_label = QLabel(self._title, self)
        self.title_label.setObjectName("assistant-intent-title")
        self.detail_label = QLabel(self._detail, self)
        self.detail_label.setObjectName("assistant-intent-detail")
        self.detail_label.setWordWrap(True)
        copy.addWidget(self.title_label)
        copy.addWidget(self.detail_label)
        self.chevron = Chevron(16, self, color=theme.INK_FAINT)
        layout.addWidget(self.index_label, 0, Qt.AlignmentFlag.AlignTop)
        layout.addLayout(copy, 1)
        layout.addWidget(self.chevron, 0, Qt.AlignmentFlag.AlignVCenter)
        # 子控件不接鼠标：按在文字上也落在这一行上（否则 hover/点击只对空白处生效）
        for child in (self.index_label, self.title_label, self.detail_label, self.chevron):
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

    # `QPushButton` 自己的 sizeHint 是按文字与图标算的，**不看子布局**——里面装了
    # 一个两行的排版时，它会报出 34×16，按钮被压成一条线、子控件高度变 0（首轮
    # 真机截图就是这样）。这里把下界交回给布局本身。
    def sizeHint(self) -> QSize:  # noqa: N802 - Qt API
        layout = self.layout()
        if layout is None:
            return super().sizeHint()
        return layout.totalSizeHint().expandedTo(QSize(260, 52))

    def minimumSizeHint(self) -> QSize:  # noqa: N802 - Qt API
        layout = self.layout()
        if layout is None:
            return super().minimumSizeHint()
        return QSize(200, layout.minimumSize().height())


class AssistantEmptyState(QWidget):
    """空态：**视觉主角**——左侧对齐的大字导语 + 三条编号意图。

    为什么不再是一组居中卡片/胶囊：空态是用户第一次看到这个面板时唯一有内容的
    地方，居中堆三枚 chip 会把它读成"模板"；改成左对齐的编辑式导语（kicker → 大字
    → 一行说明 → 编号清单），右侧只留一块低对比装饰（抽象弧线 + 极淡字印）。

    意图行**只填输入框，不自动发送**（`suggestion_picked` 交给面板处理）——
    "点一下就替你发出去"是把用户的意图替用户决定了。
    """

    suggestion_picked = Signal(str)

    def __init__(self, parent=None, *, intents=EMPTY_INTENTS, accent: str | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("assistant-empty")
        self._columns = 0
        outer = QVBoxLayout(self)
        outer.setContentsMargins(34, 0, 24, 0)
        outer.setSpacing(0)
        outer.addStretch(1)

        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(24)
        column = QVBoxLayout()
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(0)

        self.kicker = QLabel(EMPTY_KICKER, self)
        self.kicker.setObjectName("assistant-empty-kicker")
        self.kicker.setFont(theme.letter_spaced_font(9, 1.8, QFont.Weight.Medium))
        column.addWidget(self.kicker)
        column.addSpacing(14)

        self.title = QLabel(EMPTY_TITLE, self)
        self.title.setObjectName("assistant-empty-title")
        self.title.setFont(theme.serif_font(31, QFont.Weight.Medium))
        column.addWidget(self.title)
        column.addSpacing(10)

        self.hint = QLabel(EMPTY_HINT, self)
        self.hint.setObjectName("assistant-empty-hint")
        self.hint.setWordWrap(True)
        self.hint.setMaximumWidth(420)
        column.addWidget(self.hint)
        column.addSpacing(26)

        self.chips: list[IntentRow] = []
        for index, (title, detail) in enumerate(intents, start=1):
            row_widget = IntentRow(index, title, detail, self)
            row_widget.clicked.connect(
                lambda _checked=False, value=title: self.suggestion_picked.emit(value))
            column.addWidget(row_widget)
            self.chips.append(row_widget)

        column.addStretch(1)
        holder = QWidget(self)
        holder.setObjectName("assistant-empty-column")
        holder.setLayout(column)
        holder.setMinimumWidth(360)
        holder.setMaximumWidth(520)
        row.addWidget(holder, 0)
        row.addStretch(1)

        from .chrome import DecorationField

        self.decoration = DecorationField(220, self, accent=accent)
        row.addWidget(self.decoration, 0, Qt.AlignmentFlag.AlignBottom)
        outer.addLayout(row)
        outer.addStretch(2)

    # ---- 自适应：窄的时候把右侧装饰收小/收起，别把主区挤成一条窄柱 -----------
    def minimumSizeHint(self) -> QSize:  # noqa: N802 - Qt API
        """空态的最小宽度只有一条意图行的下界。

        `QStackedWidget` 的最小宽取所有页（含隐藏页）的最大值：不这样收口，抽屉
        一打开就会把主区顶出窗口。右侧装饰按可用宽度自己收，所以下界给得宽松。
        """
        return QSize(240, 220)

    def _decoration_size(self) -> int:
        """可用宽度决定装饰尺寸：宽窗 220、中窗 160、再窄就整块收起。"""
        width = self.width()
        if width >= 700:
            return 220
        if width >= 560:
            return 160
        return 0

    def resizeEvent(self, event) -> None:  # noqa: N802 - Qt API
        super().resizeEvent(event)
        size = self._decoration_size()
        if size:
            self.decoration.setFixedSize(size, size)
        self.decoration.setVisible(bool(size))

    def chips_stacked(self) -> bool:
        """意图行现在是竖排的吗（视觉自审与测试读它）：新排版恒为竖排清单。"""
        return True

    def suggestion_texts(self) -> list[str]:
        return [chip.title() for chip in self.chips]
