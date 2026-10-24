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

import re
from html import escape

from PySide6.QtCore import QPointF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import (
    QColor,
    QFont,
    QFontMetrics,
    QGuiApplication,
    QPainter,
    QPen,
    QTextBlockFormat,
    QTextCursor,
)
from PySide6.QtWidgets import (
    QBoxLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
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

#: 代码块最多显示多少行（超出后块内纵向滚动，气泡不跟着长）
CODE_MAX_ROWS = 16

#: 围栏代码块的开头/结尾（``` 或 ~~~，可带语言标记）
_FENCE = re.compile(r"^\s{0,3}(?:```|~~~)([\w+.#-]*)\s*$")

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
        #: 进行中节点的脉冲相位（0..1）：StepBar 的定时器推进，节点自己重绘
        self._pulse = 0.0
        self._colors = {
            STEP_OK: QColor(theme.PRIMARY),
            STEP_RUNNING: QColor(theme.PRIMARY_DEEP),
            STEP_NOTE: QColor(theme.INK_MUTED),
            STEP_FAILED: QColor(theme.FAIL),
            STEP_STOPPED: QColor(theme.INK_MUTED),
        }

    def set_pulse(self, value: float) -> None:
        value = max(0.0, min(1.0, float(value)))
        if abs(value - self._pulse) < 1e-3:
            return
        self._pulse = value
        self.update()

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
            # 进行中：实心小点 + 一圈随脉冲缩放/淡出的环（和"未开始"的空心点区分）
            ring = QColor(color)
            ring.setAlpha(int(40 + 120 * (1.0 - self._pulse)))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(QPen(ring, 1.2))
            painter.drawEllipse(
                QPointF(center_x, center_y), 3.6 + 1.4 * self._pulse, 3.6 + 1.4 * self._pulse)
            painter.setBrush(color)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.drawEllipse(QPointF(center_x, center_y), 2.4, 2.4)
        else:
            painter.drawEllipse(QPointF(center_x, center_y), 2.2, 2.2)
        painter.end()


class StepBar(QWidget):
    """步骤**时间线**：一条竖线 + 逐行节点，整轮结束后可以折叠成一行摘要。

    三条纪律（复审 P0-1 之后重写）：

    1. **一步只占一行**。播报层对同一个动作会先发"正在查看目录：x"（PHASE_START）
       再发"看完目录 x"（PHASE_OK），这里按 glyph 把它们**合并成一行**、状态原地推进
       （进行中 → ✓完成 / ×失败），不再并排两行；
    2. **同一时刻最多一行进行中**：新的"正在…"到达时，上一条还挂着的进行中降级为普通
       记录（它的结果没来，不假装完成）；
    3. **数据与显示分离**：`lines()` 保留播报原文（含 glyph，落盘与「复制详情」都读它），
       折叠与合并只发生在显示层。
    """

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setObjectName("assistant-steps")
        self._lines: list[str] = []
        self._steps: list[dict] = []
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
        # 进行中节点的脉冲：只在真的有"进行中"时走（600ms 一跳，代价可忽略）
        self._pulse = 0.0
        self._pulse_dir = 1.0
        self._pulse_timer = QTimer(self)
        self._pulse_timer.setInterval(600)
        self._pulse_timer.timeout.connect(self._on_pulse)
        self.hide()

    # ---- 数据 ------------------------------------------------------------
    def lines(self) -> list[str]:
        """全部行的**原文**（落盘、断言、"复制详情"都用它，不含自绘装饰）。"""
        return list(self._lines)

    def text(self) -> str:
        return "\n".join(self._lines)

    def steps(self) -> list[dict]:
        """合并后的**逻辑步骤**（一步一条，供测试与自审读）。"""
        return [dict(step) for step in self._steps]

    def add_line(self, line: str) -> None:
        text = str(line or "").strip()
        if not text:
            return
        self._lines.append(text)
        del self._lines[:-MAX_STEP_LINES]
        self._fold()
        if self._collapsed:
            self.expand()
        self._rebuild()
        self._sync_pulse()
        self.show()

    def _fold(self) -> None:
        """把播报原文折成"一步一行"：进行中的行被它的结果原地替换。"""
        steps: list[dict] = []
        for line in self._lines:
            kind = step_kind(line)
            glyph, body = split_step_glyph(line)
            if kind in (STEP_OK, STEP_FAILED, STEP_STOPPED):
                target = _running_match(steps, glyph, body)
                if target is not None:
                    target["kind"] = kind
                    if body:
                        target["text"] = body
                    continue
                steps.append({"kind": kind, "glyph": glyph, "text": body or line})
                continue
            if kind == STEP_RUNNING:
                # 上一条"正在…"还挂着：它的结果没来，降级成普通记录，不假装完成
                for step in steps:
                    if step["kind"] == STEP_RUNNING:
                        step["kind"] = STEP_NOTE
                steps.append({"kind": kind, "glyph": glyph, "text": body or line})
                continue
            steps.append({"kind": kind, "glyph": glyph, "text": body or line})
        self._steps = steps

    def _display_kind(self, step: dict) -> str:
        """终态后不再把残留的"正在…"显示成进行中。"""
        if self._finalized and step["kind"] == STEP_RUNNING:
            return STEP_NOTE
        return step["kind"]

    # ---- 脉冲 ------------------------------------------------------------
    def _sync_pulse(self) -> None:
        active = (not self._collapsed) and any(
            step["kind"] == STEP_RUNNING for step in self._steps)
        if active and not self._pulse_timer.isActive():
            self._pulse_timer.start()
        elif not active and self._pulse_timer.isActive():
            self._pulse_timer.stop()
            self._pulse = 0.0

    def _on_pulse(self) -> None:
        self._pulse += 0.25 * self._pulse_dir
        if self._pulse >= 1.0:
            self._pulse, self._pulse_dir = 1.0, -1.0
        elif self._pulse <= 0.0:
            self._pulse, self._pulse_dir = 0.0, 1.0
        for row in self._rows:
            if row.property("kind") != STEP_RUNNING:
                continue
            node = row.findChild(QWidget, "assistant-step-mark")
            if node is not None and hasattr(node, "set_pulse"):
                node.set_pulse(self._pulse)

    def pulse_active(self) -> bool:
        """进行中节点的脉冲定时器在跑吗（自审/测试读）。"""
        return self._pulse_timer.isActive()

    # ---- 折叠 ------------------------------------------------------------
    def collapsed(self) -> bool:
        return self._collapsed

    def summary_text(self) -> str:
        total = len(self._steps)
        kinds = {self._display_kind(step) for step in self._steps}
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
        self._sync_pulse()
        self.show()

    def expand(self) -> None:
        if not self._collapsed:
            return
        self._collapsed = False
        self._rows_host.show()
        for row in self._rows:
            row.show()
        self.toggle.hide()
        self._sync_pulse()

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
        total = len(self._steps)
        for index, step in enumerate(self._steps):
            kind = self._display_kind(step)
            row = QWidget(self._rows_host)
            row.setObjectName("assistant-step-row")
            row.setProperty("kind", kind)
            row_layout = QHBoxLayout(row)
            row_layout.setContentsMargins(0, 0, 0, 0)
            row_layout.setSpacing(7)
            node = _StepNode(kind, row, first=index == 0, last=index == total - 1)
            row_layout.addWidget(node, 0)
            text = QLabel(step["text"], row)
            text.setObjectName("assistant-step-text")
            text.setProperty("kind", kind)
            text.setWordWrap(True)
            text.setTextFormat(Qt.TextFormat.PlainText)
            text.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            row_layout.addWidget(text, 1)
            self._rows_layout.addWidget(row)
            self._rows.append(row)
        self.update()


class CodeBlock(QFrame):
    """围栏代码块：**整块**底色 + 边框 + 圆角，超宽行在块内横向滚动。

    复审 P0-3：之前逐行渲染成参差的灰条（每一行各有一段底色）。这里把整段代码交给一个
    只读 `QPlainTextEdit`：底色/描边/圆角由 QSS 画在**块**上，行高 1.5，超宽行只让块内
    横向滚动条出现，气泡宽度不动。
    """

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setObjectName("assistant-code-block")
        self.setFrameShape(QFrame.Shape.NoFrame)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        self.view = QPlainTextEdit(self)
        self.view.setObjectName("assistant-code-text")
        self.view.setReadOnly(True)
        self.view.setFrameShape(QFrame.Shape.NoFrame)
        self.view.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self.view.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.view.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.view.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
            | Qt.TextInteractionFlag.TextSelectableByKeyboard)
        self._font = QFont(theme.mono_family())
        self._font.setPixelSize(theme.CODE_PX)
        self.view.setFont(self._font)
        layout.addWidget(self.view)
        self._code = ""

    def code(self) -> str:
        return self._code

    def set_code(self, text: str) -> None:
        self._code = str(text or "").rstrip("\n")
        if self.view.toPlainText() != self._code:
            self.view.setPlainText(self._code)
        self._apply_line_height()
        self._fit()

    def _apply_line_height(self) -> None:
        """行高 1.5（QPlainTextEdit 没有 QSS 行高，只能写进块格式）。"""
        document = self.view.document()
        fmt = QTextBlockFormat()
        fmt.setLineHeight(theme.CODE_LINE_HEIGHT, QTextBlockFormat.LineHeightTypes.ProportionalHeight.value)
        cursor = QTextCursor(document)
        cursor.select(QTextCursor.SelectionType.Document)
        cursor.mergeBlockFormat(fmt)

    def _fit(self) -> None:
        """高度跟着内容走：最多 `CODE_MAX_ROWS` 行，再多就块内滚动。"""
        rows = max(1, min(CODE_MAX_ROWS, len(self._code.splitlines()) or 1))
        metrics = QFontMetrics(self._font)
        line = int(round(metrics.lineSpacing() * theme.CODE_LINE_HEIGHT))
        height = theme.CODE_PAD_Y * 2 + line * rows + 2
        self.view.setFixedHeight(height)
        self.setFixedHeight(height)

    def widest_line_px(self) -> int:
        metrics = QFontMetrics(self._font)
        widest = 0
        for line in self._code.splitlines() or [""]:
            widest = max(widest, metrics.horizontalAdvance(line))
        return int(widest) + theme.CODE_PAD_X * 2 + 8


def _running_match(steps: list[dict], glyph: str, body: str) -> dict | None:
    """找到这一条结果行"接管"的进行中步骤（同 glyph 优先，其次按动作名）。

    播报层成功行沿用工具 glyph（可以按 glyph 精确配对），失败/被拦下行换了 `❗`/`🚫`
    （配对只能靠文案）：结果文本以那条"正在…"去掉"正在"后的动作名开头，就认作同一步。
    """
    for step in reversed(steps):
        if step["kind"] == STEP_RUNNING and step["glyph"] == glyph:
            return step
    text = str(body or "").strip()
    if not text:
        return None
    for step in reversed(steps):
        if step["kind"] != STEP_RUNNING:
            continue
        core = step["text"].lstrip("正在").strip()
        label = core.split("：", 1)[0].strip()
        if label and text.startswith(label):
            return step
    return None


def _split_fences(text: str) -> list[tuple[str, str]]:
    """把正文切成「文本段 / 围栏代码段」两类，保持原始顺序。

    流式过程中围栏可能还没闭合：未闭合的部分先按代码段显示（闭合后结构再变一次）。
    """
    segments: list[tuple[str, list[str]]] = []
    buffer: list[str] = []
    code: list[str] = []
    in_code = False
    for line in str(text or "").splitlines():
        if _FENCE.match(line):
            if in_code:
                segments.append(("code", code))
                code = []
                in_code = False
            else:
                if buffer:
                    segments.append(("text", buffer))
                    buffer = []
                in_code = True
            continue
        (code if in_code else buffer).append(line)
    if in_code:
        segments.append(("code", code))
    elif buffer:
        segments.append(("text", buffer))
    out: list[tuple[str, str]] = []
    for kind, lines in segments:
        body = "\n".join(lines)
        if not body.strip():
            continue
        out.append((kind, body.rstrip() if kind == "code" else body))
    return out


class AssistantBubble(QWidget):
    """助手面板里的一格消息：用户是蓝底右对齐，助手是白卡+桌宠头像左对齐。

    用户：`PRIMARY_DEEP` 块面 + 白字、无重边、上限 500。
    助手：白卡（边 `CARD_BORDER`、radius 14）+ 28px 桌宠头像；卡内依次是：
    结论/细节（仅失败/停下）→ 复制详情 → 思考折叠 → 步骤时间线 → 正文 → 执行卡。
    """

    #: 用户点了「重试」：面板据此把上一条用户消息重发一遍（不新增网络层）
    retry_requested = Signal()

    def __init__(self, role: str, text: str = "", parent=None, *, pet_window=None,
                 config=None) -> None:
        super().__init__(parent)
        self.role = str(role)
        self._state = STATE_DONE
        self._raw = ""
        self._conclusion = ""
        self._detail = ""
        self._file_fact = ""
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
            # 卡片上下内边距统一 14（复审 P0-2）
            self._layout.setContentsMargins(14, 14, 14, 14)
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

            # "没有改动任何文件…"独立成第二行正文色（不埋在灰色技术细节里）
            self.file_fact_label = QLabel("", self.surface)
            self.file_fact_label.setObjectName("assistant-file-fact")
            self.file_fact_label.setWordWrap(True)
            self.file_fact_label.setTextFormat(Qt.TextFormat.PlainText)
            self.file_fact_label.setTextInteractionFlags(
                Qt.TextInteractionFlag.TextSelectableByMouse)
            self.file_fact_label.hide()
            self._layout.addWidget(self.file_fact_label)

            # 技术细节默认折叠：点「技术详情 ›」才展开
            self.detail_toggle = QPushButton("技术详情 ›", self.surface)
            self.detail_toggle.setObjectName("assistant-detail-toggle")
            self.detail_toggle.setFlat(True)
            self.detail_toggle.setCursor(Qt.CursorShape.PointingHandCursor)
            self.detail_toggle.setAutoDefault(False)
            self.detail_toggle.setAccessibleName("展开技术详情")
            self.detail_toggle.clicked.connect(self._on_detail_toggle)
            self.detail_toggle.hide()
            detail_row = QHBoxLayout()
            detail_row.setContentsMargins(0, 0, 0, 0)
            detail_row.addWidget(self.detail_toggle, 0)
            detail_row.addStretch(1)
            self._layout.addLayout(detail_row)

            self.detail_label = QLabel("", self.surface)
            self.detail_label.setObjectName("assistant-detail")
            self.detail_label.setProperty("tier", "detail")
            self.detail_label.setWordWrap(True)
            self.detail_label.setTextFormat(Qt.TextFormat.PlainText)
            self.detail_label.setTextInteractionFlags(
                Qt.TextInteractionFlag.TextSelectableByMouse)
            self.detail_label.hide()
            self._layout.addWidget(self.detail_label)

            action_row = QHBoxLayout()
            action_row.setContentsMargins(0, 0, 0, 0)
            action_row.setSpacing(8)
            self.retry_button = QPushButton("重试", self.surface)
            self.retry_button.setObjectName("assistant-retry")
            self.retry_button.setProperty("variant", "primary-small")
            self.retry_button.setCursor(Qt.CursorShape.PointingHandCursor)
            self.retry_button.setAutoDefault(False)
            self.retry_button.setAccessibleName("重试这一轮")
            self.retry_button.clicked.connect(self.retry_requested.emit)
            self.retry_button.hide()
            self.copy_button = QPushButton("复制详情", self.surface)
            self.copy_button.setObjectName("assistant-copy-detail")
            self.copy_button.setProperty("variant", "ghost")
            self.copy_button.setCursor(Qt.CursorShape.PointingHandCursor)
            self.copy_button.setAutoDefault(False)
            self.copy_button.setAccessibleName("复制这一轮的失败详情")
            self.copy_button.clicked.connect(self.copy_details)
            self.copy_button.hide()
            action_row.addWidget(self.retry_button, 0)
            action_row.addWidget(self.copy_button, 0)
            action_row.addStretch(1)
            self._layout.addLayout(action_row)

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

        # 正文按「文本段 / 代码块」交替排：代码块是独立控件（整块底色、块内横向滚动），
        # 不再让 QLabel 逐行画参差的灰条（复审 P0-3）。`self.body` 仍是第一个文本段，
        # 字号/度量都读它（旧读法保持可用）。
        self._body_box = QVBoxLayout()
        self._body_box.setContentsMargins(0, 0, 0, 0)
        self._body_box.setSpacing(8)
        self.body = self._make_text_label()
        self._body_box.addWidget(self.body)
        self._layout.addLayout(self._body_box)
        self._body_widgets: list[QWidget] = [self.body]
        self._segment_kinds: list[str] = ["text"]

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

    def _make_text_label(self) -> QLabel:
        label = QLabel(self.surface)
        label.setObjectName("assistant-bubble-body")
        label.setWordWrap(True)
        label.setTextFormat(Qt.TextFormat.RichText)
        label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
            | Qt.TextInteractionFlag.TextSelectableByKeyboard)
        return label

    def set_content(self, text: str) -> None:
        self._raw = str(text or "")
        self._render_body()
        self._refresh_width_floor()

    def append_text(self, text: str) -> None:
        self._raw += str(text or "")
        self._render_body()
        self._refresh_width_floor()

    def _segments(self) -> list[tuple[str, str]]:
        if self.role == ROLE_USER:
            return [("text", self._raw)]
        segments = _split_fences(self._raw)
        return segments or [("text", "")]

    def code_blocks(self) -> list["CodeBlock"]:
        """正文里的代码块（自审/测试读）。"""
        return [widget for widget in self._body_widgets if isinstance(widget, CodeBlock)]

    def _render_body(self) -> None:
        segments = self._segments()
        kinds = [kind for kind, _ in segments]
        if kinds != self._segment_kinds or not self._body_paired_with(segments):
            self._rebuild_body(segments)
            return
        # 结构没变（绝大多数流式增量走这里）：只更新各自的内容
        for widget, (kind, body) in zip(self._body_widgets, segments):
            if isinstance(widget, CodeBlock):
                widget.set_code(body)
            else:
                widget.setText(self._render(body))

    def _body_paired_with(self, segments: list[tuple[str, str]]) -> bool:
        """`_body_widgets` 是否仍与 `segments` 逐格对应（长度 + 每格段类型）。

        按位置更新内容的前提就是这个对应关系：一旦错位一格，代码会被写进文本 label、
        真正可见的 `CodeBlock` 停在旧内容。对不上就整段重建，不按位置硬写。
        """
        if len(self._body_widgets) != len(segments):
            return False
        return all(
            isinstance(widget, CodeBlock) == (kind == "code")
            for widget, (kind, _body) in zip(self._body_widgets, segments))

    def _rebuild_body(self, segments: list[tuple[str, str]]) -> None:
        self._body_box.removeWidget(self.body)
        for widget in self._body_widgets:
            if widget is self.body:
                continue
            self._body_box.removeWidget(widget)
            widget.setParent(None)
            widget.deleteLater()
        self._body_widgets = []
        text_used = False
        for index, (kind, body) in enumerate(segments):
            if kind == "code":
                widget: QWidget = CodeBlock(self.surface)
                widget.set_code(body)
            elif not text_used:
                widget = self.body
                text_used = True
                widget.setText(self._render(body))
            else:
                widget = self._make_text_label()
                widget.setText(self._render(body))
            self._body_box.insertWidget(index, widget)
            self._body_widgets.append(widget)
        # `self.body` 在没配上文本段时只是**隐藏占位**（字号/度量还读它）：它没有对应的
        # segment，所以只能留在配对表外面，否则整条正文会错位一格（纯代码开头的流式回答
        # 就是从这里开始的）。配上第一段文本时才由上面的循环把它放进配对表。
        if not text_used:
            self.body.setText("")
            self._body_box.insertWidget(0, self.body)
            self.body.hide()
        else:
            self.body.show()
        self._segment_kinds = [kind for kind, _ in segments]

    # ---- 结论 / 详情 -----------------------------------------------------
    def conclusion(self) -> str:
        return self._conclusion

    def detail_text(self) -> str:
        return self._detail

    def file_fact(self) -> str:
        """「这一轮动没动过文件」那半句（没有可靠依据时是空串）。"""
        return self._file_fact

    def details_text(self) -> str:
        """「复制详情」复制的那份文本：结论 + 未改动说明 + 技术细节（原文）。"""
        parts = [part for part in (self._conclusion, self._file_fact, self._detail)
                 if part.strip()]
        return "\n\n".join(parts)

    def details_expanded(self) -> bool:
        return self.detail_label is not None and not self.detail_label.isHidden()

    def _on_detail_toggle(self) -> None:
        if self.detail_label is None:
            return
        expanded = self.details_expanded()
        self.detail_label.setVisible(not expanded)
        self.detail_toggle.setText("收起技术详情 ‹" if not expanded else "技术详情 ›")
        self.detail_toggle.setAccessibleName(
            "收起技术详情" if not expanded else "展开技术详情")
        self._refresh_width_floor()

    def set_conclusion(self, conclusion: str, detail: str = "", file_fact: str = "") -> None:
        if self.conclusion_label is None:
            return
        self._conclusion = str(conclusion or "").strip()
        self._detail = str(detail or "").strip()
        self._file_fact = str(file_fact or "").strip()
        self.conclusion_label.setText(self._conclusion)
        self.conclusion_label.setVisible(bool(self._conclusion))
        self.file_fact_label.setText(self._file_fact)
        self.file_fact_label.setVisible(bool(self._file_fact))
        self.detail_label.setText(self._detail)
        self.detail_label.hide()
        self.detail_toggle.setText("技术详情 ›")
        self.detail_toggle.setAccessibleName("展开技术详情")
        self.detail_toggle.setVisible(bool(self._detail))
        self.copy_button.setVisible(
            bool(self._conclusion or self._detail or self._file_fact))
        self.retry_button.setVisible(self._state == STATE_FAILED)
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
        # 代码块按等宽字体量：块自己横向滚动，但气泡至少要让常用一行放得下
        for kind, body in self._segments():
            if kind != "code":
                continue
            mono = QFontMetrics(theme.mono_font())
            widest = max(widest, min(
                self._max_width,
                max((mono.horizontalAdvance(line) for line in body.splitlines()),
                    default=0) + theme.CODE_PAD_X * 2 + 8))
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
        """失败/被拒：结论 + 未改动说明 + 折叠的技术细节（原文不美化、不截断）。"""
        if self.thinking is not None:
            self.thinking.finish()
        self.set_state(STATE_FAILED)
        line = str(reason or "未提供原因").strip()
        # 先记下"失败之前"的步骤：这一行本身不该算进"调没调用过工具"的判断里
        prior = self.steps.lines() if self.steps is not None else []
        self.add_step(f"失败：{line}")
        self.set_conclusion(failure_headline(line), line, file_fact(prior))
        if self.steps is not None:
            self.steps.collapse()
            # 复审 P1-4：成功态步骤本来就在正文之上；失败态之前把摘要留在按钮下面，
            # 顺序反过来且没信息量。这里把它移到结论行之上；
            # 本轮**一步都没有**时整块不显示（"1 步 · 有失败"里的那一步就是这句失败
            # 标记本身，对用户没有任何信息量）。
            if prior:
                self._move_steps_above_conclusion()
            else:
                self.steps.hide()
        self._refresh_width_floor()

    def _move_steps_above_conclusion(self) -> None:
        """把步骤条排到"角色行"之后、"结论行"之前（只在失败态调用）。"""
        if self.steps is None:
            return
        if self._layout.indexOf(self.steps) < 0:
            return
        self._layout.removeWidget(self.steps)
        self._layout.insertWidget(1, self.steps)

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


def file_fact(step_lines) -> str:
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


def failure_headline(reason: str) -> str:
    """把技术原因翻成**一句人话结论**（技术细节另行折叠，不做改写）。

    只做**有把握**的归类：命中已知的服务端/凭据/网络关键词才说清是哪一类，
    其它一律"这一轮没做成"。"文件有没有被动过"不在这句里——它由 :func:`file_fact`
    单独判断、单独成行。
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
    return head


def failure_conclusion(reason: str, step_lines=()) -> str:
    """结论 + 未改动说明的合体（保留旧接口：结论行不再吞掉那半句）。"""
    head = failure_headline(reason)
    fact = file_fact(step_lines)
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
        # 860 档三张卡只有 ~185px：内边距与间距收紧，把宽度留给标题（复审 P0-4）
        layout.setContentsMargins(12, 12, 10, 12)
        layout.setSpacing(9)
        self.icon_block = QLabel(self)
        self.icon_block.setObjectName("assistant-intent-icon")
        self.icon_block.setFixedSize(30, 30)
        self.icon_block.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.icon_block.setPixmap(
            tinted_icon(self.icon_block, icon, theme.PRIMARY, 18).pixmap(QSize(18, 18)))
        copy = QVBoxLayout()
        copy.setContentsMargins(0, 0, 0, 0)
        copy.setSpacing(4)
        self.title_label = QLabel(self._title, self)
        self.title_label.setObjectName("assistant-intent-title")
        self.title_label.setWordWrap(False)
        self.title_label.setToolTip(self._title)
        self.detail_label = QLabel(self._detail, self)
        self.detail_label.setObjectName("assistant-intent-detail")
        self.detail_label.setWordWrap(True)
        copy.addWidget(self.title_label)
        copy.addWidget(self.detail_label)
        copy.addStretch(1)
        self.chevron = Chevron(14, self, color=theme.PRIMARY)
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

    # ---- 标题省略：可用宽度 = 卡片宽 − 图标 − 箭头 − 间距 − 左右内边距 ----------
    def title_available_width(self) -> int:
        margins = self.layout().contentsMargins()
        spacing = self.layout().spacing()
        used = (margins.left() + margins.right()
                + self.icon_block.width() + self.chevron.width() + spacing * 2)
        return max(40, self.width() - used)

    def _elide_title(self) -> None:
        metrics = QFontMetrics(self.title_label.font())
        width = self.title_available_width()
        text = metrics.elidedText(self._title, Qt.TextElideMode.ElideRight, width)
        if text != self.title_label.text():
            self.title_label.setText(text)

    def resizeEvent(self, event) -> None:  # noqa: N802 - Qt API
        super().resizeEvent(event)
        self._elide_title()

    def showEvent(self, event) -> None:  # noqa: N802 - Qt API
        super().showEvent(event)
        self._elide_title()

    # `QPushButton` 自己的 sizeHint 是按文字与图标算的，**不看子布局**——里面装了一个
    # 两行的排版时它会报出很小的尺寸，卡片被压扁、子控件高度变 0。
    def sizeHint(self) -> QSize:  # noqa: N802 - Qt API
        layout = self.layout()
        if layout is None:
            return super().sizeHint()
        return layout.totalSizeHint().expandedTo(QSize(180, 78))

    def minimumSizeHint(self) -> QSize:  # noqa: N802 - Qt API
        layout = self.layout()
        if layout is None:
            return super().minimumSizeHint()
        return QSize(150, 66)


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
